"""Serialize registration and removal for one FCM token across mobile APIs."""
from sqlalchemy import func, select, update

from app.models import MobileDeviceToken, User, db
from app.services.mobile_auth_sessions import AuthFailure


def _locked_registration(token):
    # The row may not exist yet. The transaction-scoped lock also serializes
    # first registration with cookie and legacy User.device_token writers.
    db.session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(token, 1172))))
    return db.session.execute(select(MobileDeviceToken).where(
        MobileDeviceToken.fcm_token == token,
    ).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()


def register(user, session, token, *, platform='android', device_name=None, legacy_field_only=False):
    row = _locked_registration(token)
    if row and row.owner_session_id is not None:
        if session is None:
            return None
        if row.owner_session_id != session.id:
            previous = row.owner_session_created_at
            if previous is None or session.created_at <= previous:
                raise AuthFailure('device_registration_stale', 409)

    if not legacy_field_only and user.school_id is not None:
        if row is None:
            row = MobileDeviceToken(fcm_token=token)
            db.session.add(row)
        row.user_id = user.id
        row.school_id = user.school_id
        row.owner_session_id = session.id if session else None
        row.owner_session_created_at = session.created_at if session else None
        row.platform = platform
        row.device_name = device_name
        row.touch()
    elif session is not None:
        raise AuthFailure('device_school_required', 400)

    user.device_token = token
    if not legacy_field_only:
        db.session.execute(update(User).where(
            User.device_token == token, User.id != user.id,
        ).values(device_token=None).execution_options(synchronize_session=False))
    return row


def unregister(user, session, token):
    if not token:
        return
    row = _locked_registration(token)
    sid = session.id if session is not None else None
    if row is not None and row.user_id == user.id:
        if row.owner_session_id != sid:
            return
        row.is_active = False
    elif sid is not None:
        return
    # Legacy callers can clear their own stale field even if the token's
    # registration has moved to another account.
    if user.device_token == token:
        user.device_token = None
