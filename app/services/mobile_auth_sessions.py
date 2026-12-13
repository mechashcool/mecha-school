"""Mobile JWTs, account validation, and transactional session operations."""
import base64
import datetime as dt
import hashlib
import hmac
import json
import math
import os
import re
from uuid import UUID, uuid4

import jwt
from flask import current_app
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.models import MobileAuthSession, User, db


ACCESS_TTL = dt.timedelta(hours=24)
IDLE_TTL = dt.timedelta(days=90)
ABSOLUTE_TTL = dt.timedelta(days=365)
LEGACY_REFRESH_TTL = dt.timedelta(days=30)
MOBILE_ROLES = ('parent', 'teacher', 'investor_viewer', 'driver')
MANAGED_CLAIMS = {'sid', 'msp', 'gen', 'jti'}


class AuthFailure(Exception):
    def __init__(self, error, status=401, code=None):
        super().__init__(error)
        self.error, self.status, self.code = error, status, code


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def _secret():
    return current_app.config.get('JWT_SECRET_KEY') or current_app.config['SECRET_KEY']


def _claims(user, token_type, now, deadline):
    return {
        'sub': str(user.id), 'school_id': user.school_id,
        'role': user.role.name if user.role else None, 'type': token_type,
        'iat': math.floor(now.timestamp()), 'exp': math.floor(deadline.timestamp()),
    }


def _stamp(value):
    return value.astimezone(dt.timezone.utc).isoformat(timespec='microseconds') if value is not None else None


def encode_token(user, token_type='access', *, now=None):
    """Issue the legacy JWT with its existing lifetime and identity contract."""
    now = now or now_utc()
    ttl = LEGACY_REFRESH_TTL if token_type == 'refresh' else ACCESS_TTL
    payload = _claims(user, token_type, now, now + ttl)
    if user.mobile_auth_invalidated_at is not None:
        payload['ast'] = _stamp(user.mobile_auth_invalidated_at)
    return jwt.encode(payload, _secret(), algorithm='HS256')


def decode_token(raw):
    return jwt.decode(raw, _secret(), algorithms=['HS256'],
                      options={'require': ['sub', 'iat', 'exp', 'type']})


def credential(raw, allowed_types):
    """Return signed claims and identity, or a stable mobile API failure."""
    try:
        payload = decode_token(raw)
    except jwt.ExpiredSignatureError:
        code = {'access': 'access_expired', 'refresh': 'refresh_expired'}.get(
            allowed_types[0]) if len(allowed_types) == 1 else None
        raise AuthFailure('token_expired', code=code) from None
    except (jwt.InvalidTokenError, ValueError, OverflowError, TypeError):
        raise AuthFailure('invalid_token') from None

    subject = payload['sub']
    if not isinstance(subject, str) or not re.fullmatch(r'[1-9][0-9]{0,9}', subject):
        raise AuthFailure('invalid_token')
    uid = int(subject)
    if uid > 2147483647 or any(type(payload[key]) is not int for key in ('iat', 'exp')):
        raise AuthFailure('invalid_token')
    if not 0 <= payload['iat'] < payload['exp'] <= 253402300799:
        raise AuthFailure('invalid_token')
    sid = None
    if MANAGED_CLAIMS.intersection(payload):
        try:
            if type(payload.get('msp')) is not int or payload['msp'] != 1:
                raise ValueError
            sid = UUID(payload['sid'])
            if payload['type'] == 'refresh':
                if type(payload.get('gen')) is not int or payload['gen'] < 1:
                    raise ValueError
                UUID(payload['jti'])
            elif 'gen' in payload or 'jti' in payload:
                raise ValueError
        except (KeyError, ValueError, AttributeError, TypeError):
            raise AuthFailure('invalid_token') from None
    if payload['type'] not in allowed_types:
        raise AuthFailure('wrong_token_type')
    return payload, uid, sid


def account_query(user_id):
    return (select(User).options(joinedload(User.role)).where(User.id == user_id)
            .execution_options(bypass_tenant_scope=True, populate_existing=True))


def active_account(user):
    if not user or not user.is_active:
        raise AuthFailure('user_inactive')
    return user


def lock_account(user_id):
    return active_account(db.session.execute(
        account_query(user_id).with_for_update(of=User)).scalar_one_or_none())


def validate_legacy(user, payload, *, enforce=False):
    if not (enforce or current_app.config['MOBILE_LEGACY_INVALIDATION_ENABLED']):
        return
    stamp = user.mobile_auth_invalidated_at
    if 'ast' in payload:
        valid = payload['ast'] == _stamp(stamp)
    else:
        valid = stamp is None or payload['iat'] > math.floor(stamp.timestamp())
    if not valid:
        raise AuthFailure('invalid_token', code='credentials_changed')


def validate_session(user, session, now):
    if session is None or session.revoked_at is not None:
        raise AuthFailure('invalid_token', code='session_revoked')
    if session.account_stamp != user.mobile_auth_invalidated_at:
        raise AuthFailure('invalid_token', code='credentials_changed')
    if now >= session.absolute_expires_at:
        raise AuthFailure('token_expired', code='session_absolute_expired')
    if now >= session.idle_expires_at:
        raise AuthFailure('token_expired', code='session_idle_expired')


def authenticate(user_id, sid, payload):
    query = account_query(user_id)
    if sid is None:
        user = active_account(db.session.execute(query).scalar_one_or_none())
        validate_legacy(user, payload)
        return user
    row = db.session.execute(query.add_columns(MobileAuthSession).outerjoin(
        MobileAuthSession,
        (MobileAuthSession.user_id == User.id) & (MobileAuthSession.id == sid),
    )).one_or_none()
    user = active_account(row[0] if row else None)
    validate_session(user, row[1], now_utc())
    return user


def locked_identity(user_id, sid, payload):
    """Take locks in account -> session order and revalidate at lock time."""
    user = lock_account(user_id)
    session = None
    if sid is not None:
        session = db.session.execute(select(MobileAuthSession).where(
            MobileAuthSession.id == sid, MobileAuthSession.user_id == user.id,
        ).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    now = now_utc()
    if now.timestamp() >= payload['exp']:
        code = 'refresh_expired' if payload['type'] == 'refresh' else 'access_expired'
        raise AuthFailure('token_expired', code=code)
    if sid is None:
        validate_legacy(user, payload)
    else:
        validate_session(user, session, now)
    return user, session, now


def eligible(user, flag, protocol):
    return (protocol == '1' and current_app.config[flag]
            and str(user.id) in current_app.config['MOBILE_SESSION_ELIGIBLE_USER_IDS']
            and user.role is not None and user.role.name in MOBILE_ROLES)


def _digest(value):
    return hashlib.sha256(value.encode('ascii')).digest()


def _matches(expected, actual):
    return expected is not None and hmac.compare_digest(expected, actual)


def _operation(value):
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', value or ''):
        raise AuthFailure('invalid_operation_id', 400)
    decoded = base64.urlsafe_b64decode(value + '=')
    if base64.urlsafe_b64encode(decoded).decode().rstrip('=') != value:
        raise AuthFailure('invalid_operation_id', 400)
    return _digest(value)


def _recovery_cipher(key_id):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', key_id or ''):
            raise ValueError
        keys = current_app.config['MOBILE_SESSION_RECOVERY_KEYS']
        if isinstance(keys, str):
            keys = json.loads(keys)
        key = base64.b64decode(keys[key_id], altchars=b'-_', validate=True)
        if len(key) != 32:
            raise ValueError
        return AESGCM(key)
    except (KeyError, TypeError, ValueError):
        raise AuthFailure('temporarily_unavailable', 503) from None


def _recovery_settings():
    key_id = current_app.config['MOBILE_SESSION_RECOVERY_KEY_ID']
    cipher = _recovery_cipher(key_id)
    try:
        seconds = int(current_app.config['MOBILE_SESSION_RECOVERY_SECONDS'])
        if not 1 <= seconds <= 86400:
            raise ValueError
    except (TypeError, ValueError):
        raise AuthFailure('temporarily_unavailable', 503) from None
    return key_id, cipher, seconds


def _aad(session):
    return (f'mobile-session-v1:{session.user_id}:{session.id}:{session.generation}:'
            f'{session.recovery_source_digest.hex()}:'
            f'{session.recovery_operation_digest.hex()}').encode('ascii')


def _pair(user, session, now):
    access = _claims(user, 'access', now, min(now + ACCESS_TTL, session.absolute_expires_at))
    refresh = _claims(user, 'refresh', now, session.idle_expires_at)
    for claims in (access, refresh):
        if claims['exp'] <= now.timestamp():
            raise AuthFailure('token_expired', code='session_absolute_expired')
        claims.update(msp=1, sid=str(session.id))
    refresh.update(gen=session.generation, jti=str(uuid4()))
    access_token = jwt.encode(access, _secret(), algorithm='HS256')
    refresh_token = jwt.encode(refresh, _secret(), algorithm='HS256')
    session.refresh_digest = _digest(refresh_token)
    return {'access_token': access_token, 'refresh_token': refresh_token,
            'access_exp': access['exp'], 'session_id': str(session.id)}


def new_session(user, now, *, created_at=None):
    created_at = created_at or now
    absolute = created_at + ABSOLUTE_TTL
    session = MobileAuthSession(
        id=uuid4(), user_id=user.id, account_stamp=user.mobile_auth_invalidated_at,
        generation=1, created_at=created_at, absolute_expires_at=absolute,
        idle_expires_at=min(now + IDLE_TTL, absolute),
    )
    pair = _pair(user, session, now)
    db.session.add(session)
    return session, pair


def start_session(user, now):
    _recovery_settings()  # Never issue a session that cannot subsequently rotate.
    return new_session(user, now)[1]


def pair_fields(pair):
    remaining = max(0, math.floor(pair['access_exp'] - now_utc().timestamp()))
    return {'access_token': pair['access_token'], 'refresh_token': pair['refresh_token'],
            'token_type': 'Bearer', 'expires_in': remaining,
            'session_protocol': 1, 'session_id': pair['session_id']}


def _save_recovery(session, pair, source, operation, payload, now, settings):
    key_id, cipher, seconds = settings
    session.recovery_source_digest = source
    session.recovery_operation_digest = operation
    session.recovery_expires_at = min(
        now + dt.timedelta(seconds=seconds), session.idle_expires_at,
        session.absolute_expires_at, dt.datetime.fromtimestamp(payload['exp'], dt.timezone.utc),
        dt.datetime.fromtimestamp(pair['access_exp'], dt.timezone.utc),
    )
    session.recovery_key_id = key_id
    nonce = os.urandom(12)
    session.recovery_ciphertext = nonce + cipher.encrypt(nonce, json.dumps(pair).encode(), _aad(session))


def _recover(session, source, operation, now):
    from cryptography.exceptions import InvalidTag

    if not (session.recovery_expires_at and now < session.recovery_expires_at
            and _matches(session.recovery_source_digest, source)
            and _matches(session.recovery_operation_digest, operation)):
        raise AuthFailure('invalid_token', code='refresh_rejected')
    encrypted = session.recovery_ciphertext
    try:
        return json.loads(_recovery_cipher(session.recovery_key_id).decrypt(
            encrypted[:12], encrypted[12:], _aad(session)))
    except (InvalidTag, TypeError, ValueError):
        raise AuthFailure('temporarily_unavailable', 503) from None


def rotate(user, session, raw, payload, operation_id, now):
    source, operation = _digest(raw), _operation(operation_id)
    if payload['gen'] != session.generation or not _matches(session.refresh_digest, source):
        if payload['gen'] != session.generation - 1:
            raise AuthFailure('invalid_token', code='refresh_rejected')
        return _recover(session, source, operation, now)
    if _matches(session.recovery_operation_digest, operation):
        raise AuthFailure('refresh_retry', 409, 'operation_conflict')
    settings = _recovery_settings()
    session.generation += 1
    session.last_refresh_at = now
    session.idle_expires_at = min(now + IDLE_TTL, session.absolute_expires_at)
    pair = _pair(user, session, now)
    _save_recovery(session, pair, source, operation, payload, now, settings)
    return pair


def convert_or_refresh(user, raw, payload, operation_id, protocol):
    source = _digest(raw)
    # Always enforce consumption, even after switching conversion off.
    existing = db.session.execute(select(MobileAuthSession).where(
        MobileAuthSession.legacy_digest == source, MobileAuthSession.user_id == user.id,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()
    now = now_utc()
    if now.timestamp() >= payload['exp']:
        raise AuthFailure('token_expired', code='refresh_expired')
    if existing is not None:
        validate_legacy(user, payload, enforce=True)
        validate_session(user, existing, now)
        if protocol != '1' or existing.generation != 1:
            raise AuthFailure('invalid_token', code='refresh_rejected')
        return _recover(existing, source, _operation(operation_id), now)
    if not eligible(user, 'MOBILE_SESSION_CONVERSION_ENABLED', protocol):
        return {'access_token': encode_token(user, now=now),
                'token_type': 'Bearer', 'expires_in': int(ACCESS_TTL.total_seconds())}

    validate_legacy(user, payload, enforce=True)
    operation = _operation(operation_id)
    settings = _recovery_settings()
    session, pair = new_session(user, now, created_at=dt.datetime.fromtimestamp(
        payload['iat'], dt.timezone.utc))
    session.last_refresh_at = now
    session.legacy_digest = source
    session.legacy_expires_at = dt.datetime.fromtimestamp(payload['exp'], dt.timezone.utc)
    _save_recovery(session, pair, source, operation, payload, now, settings)
    return pair


def revoke(session, payload, raw, now):
    if payload['type'] == 'refresh' and (
        payload['gen'] != session.generation or not _matches(session.refresh_digest, _digest(raw))
    ):
        raise AuthFailure('invalid_token', code='refresh_rejected')
    session.revoked_at = now
    session.recovery_ciphertext = None
