"""
Mobile API — Authentication
===========================
POST /api/mobile/v1/auth/login    issue access + refresh tokens
POST /api/mobile/v1/auth/refresh  refresh legacy or managed credentials
POST /api/mobile/v1/auth/logout   revoke a managed session and optionally unregister FCM
"""
import datetime

from flask import current_app, g, jsonify, request
from flask_login import login_user
from sqlalchemy.exc import SQLAlchemyError

from app.models import db, User, Employee
from app.services import mobile_auth_sessions as sessions
from app.services import mobile_device_ownership as devices
from app.utils.login_throttle import check_lockout, record_failed_attempt, reset_attempts, format_wait_ar
from app.utils.ratelimit import limiter, LOGIN_RATE_LIMIT
from app.utils.scoping import set_mobile_request_scope
from .utils import (bearer_credential, institution_identity, jwt_required, ok, err,
                    photo_url, submitted_fcm_token)
from app.utils.student_display_photo import student_display_value
from app.utils.employee_display_photo import employee_display_value

# Circular import guard — routes are registered by __init__.py after the bp is created
from . import mobile_api_bp


@mobile_api_bp.errorhandler(sessions.AuthFailure)
def mobile_auth_failure(exc):
    db.session.rollback()
    body = {'ok': False, 'error': exc.error}
    if exc.code is not None:
        body['code'] = exc.code
    return jsonify(body), exc.status


@mobile_api_bp.errorhandler(SQLAlchemyError)
def mobile_database_failure(exc):
    db.session.rollback()
    current_app.logger.warning('Mobile database operation failed (%s)', type(exc).__name__)
    return err('temporarily_unavailable', 503)


def _credential_response(**fields):
    response = ok(**fields)
    response.headers['Cache-Control'] = 'no-store'
    return response


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _lockout_response(wait_seconds: int):
    """Build the standard LOGIN_LOCKED 429 response."""
    retry_minutes = (wait_seconds + 59) // 60
    locked_until = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(seconds=wait_seconds)
    ).isoformat()
    return jsonify({
        'ok':                  False,
        'error':               'LOGIN_LOCKED',
        'message':             (
            f'تجاوزت الحد المسموح لمحاولات تسجيل الدخول. '
            f'يرجى المحاولة {format_wait_ar(wait_seconds)}.'
        ),
        'remaining_seconds':   wait_seconds,
        'retry_after_seconds': wait_seconds,
        'retry_after_minutes': retry_minutes,
        'locked_until':        locked_until,
        'wait_seconds':        wait_seconds,
    }), 429


def _school_payload(school) -> dict | None:
    if not school:
        return None
    return {
        'id':            school.id,
        'name':          school.school_name,
        'name_ar':       school.school_name_ar,
        'logo':          photo_url(school.logo_path),
        'primary_color': school.primary_color,
        'currency':      school.currency_symbol,
        'currency_code': school.currency_code,
        'phone':         school.phone,
        'email':         school.email,
        'address':       school.address,
        **institution_identity(school),
    }


def _user_payload(user: User) -> dict:
    return {
        'id':        user.id,
        'name':      user.full_name,
        'username':  user.username,
        'email':     user.email,
        'phone':     user.phone,
        'avatar':    user.avatar,
        'role':      user.role.name if user.role else None,
        'locale':    user.locale,
        'school_id': user.school_id,
    }


# ─── Login ────────────────────────────────────────────────────────────────────

@mobile_api_bp.route('/auth/login', methods=['POST'])
@limiter.limit(LOGIN_RATE_LIMIT)
def login():
    """
    Request body (JSON):
      { "username": "...", "password": "..." }
      username may be a username or email address.

    Response:
      {
        "ok": true,
        "access_token":  "<JWT — expires in 24 h>",
        "refresh_token": "<JWT — expires in 30 d>",
        "token_type":    "Bearer",
        "expires_in":    86400,
        "user":   { ... },
        "school": { ... },
        "children": [ ... ],   # parent only
        "employee": { ... }    # teacher / driver only
      }
    """
    payload    = request.get_json(silent=True) or {}
    identifier = (payload.get('username') or '').strip()
    password   = (payload.get('password') or '').strip()

    if not identifier or not password:
        return err('username and password are required')

    ip = request.remote_addr or '0.0.0.0'

    # Progressive lockout — evaluated before any DB query so locked-out
    # requests cost nothing and cannot be used to time-attack username existence.
    locked, wait_seconds = check_lockout(ip, identifier)
    if locked:
        return _lockout_response(wait_seconds)

    user = User.query.execution_options(bypass_tenant_scope=True).filter(
        (User.username == identifier) | (User.email == identifier)
    ).first()

    verified_hash = user.password_hash if user else None
    if not user or verified_hash == '!' or not user.check_password(password):
        # Record against (IP, identifier) regardless of whether the username
        # exists — same counter, same error, prevents username enumeration.
        record_failed_attempt(ip, identifier)
        # If this attempt crossed a lockout threshold the lock key was just
        # created; return 429 immediately so the Nth attempt itself triggers
        # the lockout response rather than the (N+1)th request.
        locked, wait_seconds = check_lockout(ip, identifier)
        if locked:
            return _lockout_response(wait_seconds)
        return err('invalid_credentials', 401)

    # Credentials are valid — clear the throttle counter before any further
    # business-logic checks so a disabled or wrong-role user is not re-penalised.
    reset_attempts(ip, identifier)

    if not user.is_active:
        return err('account_disabled', 401)

    user = sessions.lock_account(user.id)
    if user.password_hash != verified_hash:
        return err('invalid_credentials', 401)
    role_name = user.role.name if user.role else None
    if role_name not in sessions.MOBILE_ROLES:
        return err('role_not_supported — mobile API supports parent, teacher, and investor roles only', 403)

    g._login_user = user
    set_mobile_request_scope(user)
    now = sessions.now_utc()
    user.last_login = now.replace(tzinfo=None)
    protocol = request.headers.get('X-Mobile-Session-Protocol')
    if sessions.eligible(user, 'MOBILE_SESSION_ISSUANCE_ENABLED', protocol):
        pair = sessions.start_session(user, now)
        legacy_fields = None
    else:
        pair = None
        legacy_fields = dict(access_token=sessions.encode_token(user, 'access', now=now),
                             refresh_token=sessions.encode_token(user, 'refresh', now=now),
                             token_type='Bearer', expires_in=86400)
    db.session.commit()

    # Role-specific extras
    children = None
    employee = None

    if role_name == 'parent':
        children = [
            {
                'id':         s.id,
                'student_id': s.student_id,
                'name':       s.full_name,
                'photo':      photo_url(student_display_value(s)),
                'section':    s.section.name if s.section else None,
                'grade':      s.section.grade.name if s.section and s.section.grade else None,
            }
            for s in user.children
        ]

    if role_name in ('teacher', 'driver'):
        emp = Employee.query.filter_by(user_id=user.id).first()
        if emp:
            employee = {
                'id':          emp.id,
                'employee_id': emp.employee_id,
                'name':        emp.full_name,
                'job_title':   emp.job_title,
                'photo':       photo_url(employee_display_value(emp)),
            }

    return _credential_response(
        **(sessions.pair_fields(pair) if pair is not None else legacy_fields),
        user=_user_payload(user),
        school=_school_payload(user.school),
        children=children,
        employee=employee,
    )


# ─── Register device token ───────────────────────────────────────────────────

@mobile_api_bp.route('/auth/register-device', methods=['POST'])
@jwt_required()
def register_device():
    payload = request.get_json(silent=True) or {}
    token = submitted_fcm_token(payload)
    if not token:
        return err('fcm_token is required')

    user, session, _ = sessions.locked_identity(g.mobile_user.id, g.mobile_session_id, g.mobile_payload)
    platform = (payload.get('platform') or 'android').strip()[:20]
    device_name = (payload.get('device_name') or '').strip()[:200] or None
    row = devices.register(user, session, token, platform=platform, device_name=device_name)
    device = {'platform': row.platform, 'device_name': row.device_name,
              'last_seen_at': row.last_seen_at.isoformat()} if row is not None else None
    db.session.commit()
    return ok(message='device_registered', device=device)


@mobile_api_bp.route('/auth/refresh', methods=['POST'])
@limiter.limit(LOGIN_RATE_LIMIT)
def refresh():
    raw, payload, user_id, sid = bearer_credential('refresh')
    operation = request.headers.get('Idempotency-Key')
    user, session, now = sessions.locked_identity(user_id, sid, payload)
    if session is not None:
        pair = sessions.rotate(user, session, raw, payload, operation, now)
        db.session.commit()
        return _credential_response(**sessions.pair_fields(pair))

    result = sessions.convert_or_refresh(user, raw, payload, operation,
                                         request.headers.get('X-Mobile-Session-Protocol'))
    if 'session_id' not in result:
        set_mobile_request_scope(user)
    db.session.commit()
    if 'session_id' not in result:
        # Preserve the existing Flask-Login bridge for legacy refresh consumers.
        login_user(user, remember=False)
        return _credential_response(**result)
    return _credential_response(**sessions.pair_fields(result))


@mobile_api_bp.route('/auth/logout', methods=['POST'])
def logout():
    """Revoke one managed session or perform the existing stateless logout."""
    raw, payload, user_id, sid = bearer_credential('access', 'refresh')
    if sid is None and payload['type'] != 'access':
        raise sessions.AuthFailure('wrong_token_type')
    user, session, now = sessions.locked_identity(user_id, sid, payload)
    g._login_user = user
    set_mobile_request_scope(user)
    if session is not None:
        sessions.revoke(session, payload, raw, now)
    token = submitted_fcm_token(request.get_json(silent=True))
    devices.unregister(user, session, token)
    db.session.commit()
    if session is None:
        login_user(user, remember=False)
    return ok(message='logged_out')
