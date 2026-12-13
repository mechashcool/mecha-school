"""Focused endpoint tests. Run only against a fresh disposable test cluster."""
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import jwt
import pytest
from sqlalchemy import MetaData, UniqueConstraint, event, text
from sqlalchemy.engine import make_url

from app import create_app
from app.models import InvestorSchoolAccess, MobileAuthSession, MobileDeviceToken, Role, School, User, db
from app.services import mobile_auth_sessions as sessions
from config.settings import TestingConfig


API = '/api/mobile/v1'
CAPABILITY = {'X-Mobile-Session-Protocol': '1'}
MIGRATION = Path(__file__).resolve().parents[1] / 'migrations/versions/ms1a9c24f365_add_mobile_auth_sessions.py'


def operation_key():
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip('=')


def bearer(token, operation=None):
    headers = {'Authorization': 'Bearer ' + token, **CAPABILITY}
    if operation is not None:
        headers['Idempotency-Key'] = operation
    return headers


def isolated_url():
    raw = os.environ.get('CORE_MOBILE_AUTH_TEST_DSN')
    if not raw:
        pytest.skip('Set CORE_MOBILE_AUTH_TEST_DSN for a disposable local PostgreSQL cluster')
    url = make_url(raw)
    assert url.get_backend_name() == 'postgresql'
    assert url.host == '127.0.0.1' and url.port is not None and url.port != 5432
    assert url.database == 'core_mobile_auth_test' and url.username == 'mobile_auth_test'
    return raw


def create_isolated_schema():
    # Called once on an empty database. Build the pre-change shape, then run
    # the real additive revision against it inside an Alembic operation context.
    with db.engine.begin() as connection:
        assert 'core-mobile-auth-' in connection.scalar(text('SHOW data_directory')).lower()
        assert connection.scalar(text("SELECT to_regclass('public.users')")) is None
        metadata = MetaData()
        for table in db.metadata.sorted_tables:
            table.to_metadata(metadata)
        # The historical institute migration adds these composite keys;
        # the corresponding model declarations only describe the PK.
        for table in ('subjects', 'employees', 'students'):
            metadata.tables[table].append_constraint(UniqueConstraint('id', 'school_id'))
        metadata.create_all(connection)
        connection.execute(text('DROP TABLE mobile_auth_sessions'))
        connection.execute(text('ALTER TABLE users DROP COLUMN mobile_auth_invalidated_at'))
        connection.execute(text('ALTER TABLE mobile_device_tokens DROP COLUMN owner_session_id, '
                                'DROP COLUMN owner_session_created_at'))
        connection.execute(text(
            "INSERT INTO roles (name, label) SELECT name, name FROM unnest(ARRAY["
            "'parent', 'teacher', 'driver', 'investor_viewer', 'super_admin', 'school_admin']) AS name"
        ))
        connection.execute(text(
            "INSERT INTO users (username, full_name, password_hash, role_id, is_active) "
            "SELECT 'pre-existing-synthetic', 'Synthetic', '!', id, true FROM roles WHERE name='parent'"
        ))
        spec = importlib.util.spec_from_file_location('mobile_session_migration', MIGRATION)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
        assert connection.execute(text(
            "SELECT mobile_auth_invalidated_at FROM users WHERE username='pre-existing-synthetic'"
        )).one()[0] is None


@pytest.fixture(scope='module')
def app():
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(TestingConfig, 'SQLALCHEMY_DATABASE_URI', isolated_url())
        mp.setattr(TestingConfig, 'SECRET_KEY', os.urandom(32).hex())
        mp.setattr(TestingConfig, 'JWT_SECRET_KEY', None)
        mp.setattr(TestingConfig, 'REDIS_URL', '')
        mp.setattr(TestingConfig, 'PRIVATE_UPLOADS_ENABLED', False)
        mp.setattr(TestingConfig, 'MOBILE_SESSION_ISSUANCE_ENABLED', False)
        mp.setattr(TestingConfig, 'MOBILE_SESSION_CONVERSION_ENABLED', False)
        mp.setattr(TestingConfig, 'MOBILE_LEGACY_INVALIDATION_ENABLED', False)
        mp.setitem(os.environ, 'PYTHON_DOTENV_DISABLED', '1')
        application = create_app('testing')
        application.config.update(RATELIMIT_ENABLED=False, MOBILE_SESSION_RECOVERY_KEY_ID='test',
                                  MOBILE_SESSION_RECOVERY_KEYS={
                                      'test': base64.urlsafe_b64encode(os.urandom(32)).decode()
                                  })
        with application.app_context():
            create_isolated_schema()
        yield application


@pytest.fixture
def accounts(app, monkeypatch):
    password = uuid4().hex
    result = []
    with app.app_context():
        parent = Role.query.filter_by(name='parent').one()
        for _ in range(2):
            name = uuid4().hex[:16]
            school = School(school_name='Synthetic ' + name, code=name, capacity=0, is_active=True)
            db.session.add(school)
            db.session.flush()
            user = User(username=name, full_name='Synthetic', school_id=school.id,
                        role_id=parent.id, is_active=True)
            user.set_password(password)
            db.session.add(user)
            db.session.flush()
            result.append((user.id, name, password))
        db.session.commit()
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ELIGIBLE_USER_IDS',
                        frozenset(str(account[0]) for account in result))
    return result


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        value = datetime.now(timezone.utc).replace(microsecond=0)

        @classmethod
        def now(cls, tz=None):
            return cls.value.astimezone(tz) if tz else cls.value.replace(tzinfo=None)

    monkeypatch.setattr(jwt.api_jwt, 'datetime', Clock)
    monkeypatch.setattr(sessions, 'now_utc', lambda: Clock.value)
    return Clock


def login(client, account, *, managed=True, password=None):
    _, username, original = account
    response = client.post(API + '/auth/login', json={
        'username': username, 'password': password or original,
    }, headers=CAPABILITY if managed else {})
    assert response.status_code == 200
    assert response.cache_control.no_store
    return response.json


def refresh(client, token, operation=None):
    return client.post(API + '/auth/refresh', headers=bearer(token, operation))


def access(client, token):
    return client.get(API + '/me', headers=bearer(token))


def test_lifetime_rotation_and_bounded_recovery(app, accounts, clock, monkeypatch):
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ISSUANCE_ENABLED', True)
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_RECOVERY_SECONDS', 86400)
    client = app.test_client()
    start = clock.value
    pair = login(client, accounts[0])
    idle = login(client, accounts[0])
    assert pair['expires_in'] == 86400
    with app.app_context():
        claims = sessions.decode_token(idle['refresh_token'])
        assert claims['exp'] == int((start + timedelta(days=90)).timestamp())
    clock.value += timedelta(hours=24)
    assert access(client, pair['access_token']).json['code'] == 'access_expired'
    source = pair['refresh_token']
    op = operation_key()
    pair = refresh(client, source, op).json
    clock.value += timedelta(minutes=30)
    again = refresh(client, source, op).json
    assert again['refresh_token'] == pair['refresh_token']
    assert again['expires_in'] == 86400 - 1800
    assert refresh(client, source, operation_key()).json['code'] == 'refresh_rejected'
    clock.value = start + timedelta(days=2)
    assert refresh(client, source, op).json['code'] == 'refresh_rejected'
    for day in (31, 91, 160, 230, 300, 364):
        clock.value = start + timedelta(days=day)
        resp = refresh(client, pair['refresh_token'], operation_key())
        assert resp.status_code == 200
        pair = resp.json
        assert access(client, pair['access_token']).status_code == 200
        if day == 31:
            clock.value = start + timedelta(days=90)
            assert refresh(client, idle['refresh_token'], operation_key()).status_code == 401
    clock.value = start + timedelta(days=364, hours=23)
    limited = refresh(client, pair['refresh_token'], operation_key()).json
    assert limited['expires_in'] == 3600
    with app.app_context():
        for name in ('access_token', 'refresh_token'):
            assert sessions.decode_token(limited[name])['exp'] == int((start + timedelta(days=365)).timestamp())
    clock.value = start + timedelta(days=365)
    assert refresh(client, limited['refresh_token'], operation_key()).status_code == 401
    assert access(client, limited['access_token']).status_code == 401


def test_concurrent_rotation_and_commit_failure(app, accounts, monkeypatch):
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ISSUANCE_ENABLED', True)
    pair = login(app.test_client(), accounts[0])
    barrier = Barrier(2, timeout=10)
    op = operation_key()

    def submit():
        barrier.wait()
        return refresh(app.test_client(), pair['refresh_token'], op)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = [future.result(timeout=12) for future in (pool.submit(submit), pool.submit(submit))]
    assert left.status_code == right.status_code == 200
    assert left.json['refresh_token'] == right.json['refresh_token']
    with app.app_context():
        row = db.session.get(MobileAuthSession, left.json['session_id'])
        assert row.generation == 2
        assert left.json['refresh_token'].encode() not in row.recovery_ciphertext

    from sqlalchemy.exc import OperationalError
    with monkeypatch.context() as isolated:
        def fail_commit():
            raise OperationalError(None, None, RuntimeError('synthetic failure'))
        isolated.setattr(db.session, 'commit', fail_commit)
        failed = refresh(app.test_client(), left.json['refresh_token'], operation_key())
        assert failed.status_code == 503 and 'refresh_token' not in failed.json
    second = refresh(app.test_client(), left.json['refresh_token'], operation_key())
    assert second.status_code == 200
    assert refresh(app.test_client(), pair['refresh_token'], op).json['code'] == 'refresh_rejected'


def test_revocation_trigger_legacy_stamp_and_racing_refresh(app, accounts, monkeypatch):
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ISSUANCE_ENABLED', True)
    monkeypatch.setitem(app.config, 'MOBILE_LEGACY_INVALIDATION_ENABLED', True)
    client = app.test_client()
    legacy = login(client, accounts[0], managed=False)
    first = login(client, accounts[0])
    other = login(client, accounts[0])
    password = uuid4().hex
    entered = Event()
    lock_account = sessions.lock_account

    def signal_lock(user_id):
        entered.set()
        return lock_account(user_id)

    with app.app_context(), ThreadPoolExecutor(max_workers=1) as pool:
        user = db.session.get(User, accounts[0][0])
        user.set_password(password)
        db.session.flush()
        monkeypatch.setattr(sessions, 'lock_account', signal_lock)
        racing = pool.submit(lambda: refresh(app.test_client(), first['refresh_token'], operation_key()))
        assert entered.wait(5)
        db.session.commit()
        assert racing.result(timeout=10).json['code'] == 'credentials_changed'
        stamp = db.session.get(User, accounts[0][0]).mobile_auth_invalidated_at
    assert access(client, other['access_token']).json['code'] == 'credentials_changed'
    assert refresh(client, legacy['refresh_token']).json['code'] == 'credentials_changed'
    # Freeze issuance within the exact database stamp second. A new legacy
    # credential must verify via its signed stamp rather than second-level iat.
    monkeypatch.setattr(sessions, 'now_utc', lambda: stamp)
    new_legacy = login(client, accounts[0], managed=False, password=password)
    assert access(client, new_legacy['access_token']).status_code == 200
    monkeypatch.setattr(sessions, 'now_utc', lambda: datetime.now(timezone.utc))
    managed = login(client, accounts[0], password=password)
    with app.app_context():
        user = db.session.get(User, accounts[0][0])
        user.is_active = False
        db.session.commit()
    assert access(client, managed['access_token']).json['error'] == 'user_inactive'
    with app.app_context():
        user = db.session.get(User, accounts[0][0])
        user.is_active = True
        db.session.commit()
    assert access(client, managed['access_token']).json['code'] == 'credentials_changed'
    with app.app_context():
        db.session.delete(db.session.get(User, accounts[0][0]))
        db.session.commit()
        assert db.session.get(MobileAuthSession, managed['session_id']) is None
    assert refresh(client, managed['refresh_token'], operation_key()).json['error'] == 'user_inactive'


@pytest.mark.parametrize(('method', 'route'), [
    ('POST', '/auth/logout'),
    ('DELETE', '/me/device-token'),
])
def test_legacy_removal_clears_stale_field_for_foreign_registration(app, accounts, method, route):
    assert not any(app.config[flag] for flag in (
        'MOBILE_SESSION_ISSUANCE_ENABLED',
        'MOBILE_SESSION_CONVERSION_ENABLED',
        'MOBILE_LEGACY_INVALIDATION_ENABLED',
    ))
    client = app.test_client()
    pair = login(client, accounts[0])
    assert 'session_id' not in pair
    other = app.test_client()
    owner_pair = login(other, accounts[1])
    token = uuid4().hex
    payload = {'fcm_token': token}
    assert other.post(API + '/auth/register-device', json=payload,
                      headers=bearer(owner_pair['access_token'])).status_code == 200

    cookie_client = app.test_client()
    with cookie_client.session_transaction() as cookie:
        cookie['_user_id'] = str(accounts[0][0])
    assert cookie_client.post('/api/v1/parent/register-device',
                              json={'device_token': token}).status_code == 200
    with app.app_context():
        assert db.session.get(User, accounts[0][0]).device_token == token

    assert client.open(API + route, method=method, json=payload,
                       headers=bearer(pair['access_token'])).status_code == 200
    with app.app_context():
        row = MobileDeviceToken.query.filter_by(fcm_token=token).one()
        assert row.is_active and row.user_id == accounts[1][0]
        assert db.session.get(User, accounts[1][0]).device_token == token
        assert db.session.get(User, accounts[0][0]).device_token is None


def test_device_logout_and_fcm_ownership_no_web_cookie(app, accounts, monkeypatch):
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ISSUANCE_ENABLED', True)
    client = app.test_client()
    old = login(client, accounts[0])
    current = login(client, accounts[0])
    legacy = login(app.test_client(), accounts[0], managed=False)
    token = uuid4().hex
    payload = {'fcm_token': token}

    def register(pair):
        return client.post(API + '/auth/register-device', json=payload,
                           headers=bearer(pair['access_token']))

    response = access(client, current['access_token'])
    assert response.status_code == 200 and 'Set-Cookie' not in response.headers
    assert client.get('/api/v1/parent/me').status_code in (302, 401)
    assert register(old).status_code == 200
    assert register(current).status_code == 200
    assert register(old).status_code == 409
    assert register(legacy).status_code == 200
    assert client.post(API + '/me/device-token', json=payload,
                       headers=bearer(legacy['access_token'])).status_code == 200
    assert app.test_client().post(API + '/auth/logout', json=payload,
                                  headers=bearer(legacy['access_token'])).status_code == 200
    cookie_client = app.test_client()
    with cookie_client.session_transaction() as cookie:
        cookie['_user_id'] = str(accounts[1][0])
    assert cookie_client.post('/api/v1/parent/register-device', json={
        'device_token': token,
    }).status_code == 200
    with app.app_context():
        assert db.session.get(User, accounts[1][0]).device_token is None
    assert client.post(API + '/auth/logout', json=payload,
                       headers=bearer(old['access_token'])).status_code == 200
    assert access(client, old['access_token']).json['code'] == 'session_revoked'
    assert access(client, current['access_token']).status_code == 200
    with app.app_context():
        row = MobileDeviceToken.query.filter_by(fcm_token=token).one()
        assert row.is_active and str(row.owner_session_id) == current['session_id']
        assert db.session.get(User, accounts[0][0]).device_token == token

    other_account = login(client, accounts[1])
    assert register(other_account).status_code == 200
    assert client.post(API + '/auth/logout', json=payload,
                       headers=bearer(current['refresh_token'])).status_code == 200
    with app.app_context():
        row = MobileDeviceToken.query.filter_by(fcm_token=token).one()
        assert row.is_active and row.user_id == accounts[1][0]
    assert access(client, other_account['access_token']).status_code == 200


def test_compatibility_conversion_and_switches(app, accounts, clock, monkeypatch):
    client = app.test_client()
    legacy = login(client, accounts[0])
    source = legacy['refresh_token']
    assert 'session_id' not in legacy
    assert set(refresh(client, source).json) == {'ok', 'access_token', 'token_type', 'expires_in'}
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_CONVERSION_ENABLED', True)
    start = clock.value
    clock.value += timedelta(days=20)
    op = operation_key()
    response = refresh(client, source, op)
    assert response.status_code == 200
    pair = response.json
    assert refresh(client, source, operation_key()).json['code'] == 'refresh_rejected'
    with app.app_context():
        row = db.session.get(MobileAuthSession, pair['session_id'])
        assert row.created_at == start
        assert row.absolute_expires_at == start + timedelta(days=365)
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_CONVERSION_ENABLED', False)
    assert refresh(client, source, op).json['refresh_token'] == pair['refresh_token']
    assert refresh(client, pair['refresh_token'], operation_key()).status_code == 200
    assert refresh(client, source, op).json['code'] == 'refresh_rejected'
    with app.app_context():
        claims = sessions.decode_token(pair['access_token'])
        del claims['sid']
        malformed = jwt.encode(claims, app.config['SECRET_KEY'], algorithm='HS256')
    assert access(client, malformed).json['error'] == 'invalid_token'
    clock.value = start + timedelta(days=30)
    assert refresh(client, source, op).json['code'] == 'refresh_expired'


def test_managed_identity_lookup_and_investor_scope(app, accounts, monkeypatch):
    monkeypatch.setitem(app.config, 'MOBILE_SESSION_ISSUANCE_ENABLED', True)
    with app.app_context():
        actor = db.session.get(User, accounts[0][0])
        actor.role = Role.query.filter_by(name='investor_viewer').one()
        first = actor.school_id
        second = db.session.get(User, accounts[1][0]).school_id
        db.session.add_all(InvestorSchoolAccess(investor_user_id=actor.id, school_id=sid)
                           for sid in (first, second))
        db.session.commit()
    client = app.test_client()
    pair = login(client, accounts[0])
    with app.app_context():
        claims, uid, sid = sessions.credential(pair['access_token'], ('access',))
        statements = []

        def record(_conn, _cursor, sql, _params, _ctx, _executemany):
            statements.append(sql)

        engine = db.engine
        event.listen(engine, 'before_cursor_execute', record)
        try:
            user = sessions.authenticate(uid, sid, claims)
            assert user.role.name == 'investor_viewer'
        finally:
            event.remove(engine, 'before_cursor_execute', record)
        assert len(statements) == 1 and statements[0].startswith('SELECT')

    assert access(client, pair['access_token']).status_code == 403
    route = API + '/investor/employees/attendance'
    for selected in (first, second):
        resp = client.get(route, headers={**bearer(pair['access_token']), 'X-School-ID': str(selected)})
        assert resp.status_code == 200
    with app.app_context():
        InvestorSchoolAccess.query.filter_by(school_id=second).delete(synchronize_session=False)
        db.session.commit()
    assert client.get(route, headers={**bearer(pair['access_token']), 'X-School-ID': str(second)}).status_code == 403
