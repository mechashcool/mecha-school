"""
Mobile API — Common endpoints (available to all authenticated roles)
=====================================================================
GET  /api/mobile/v1/me               current user profile + school
POST   /api/mobile/v1/me/device-token  save/update the FCM push token
DELETE /api/mobile/v1/me/device-token  unregister THIS device's FCM token
"""
from flask import g, request

from app.models import db
from app.services import mobile_auth_sessions as sessions
from app.services import mobile_device_ownership as devices
from .utils import jwt_required, role_required, ok, err, photo_url, submitted_fcm_token
from app.utils.student_display_photo import student_display_value
from . import mobile_api_bp


@mobile_api_bp.route('/me', methods=['GET'])
@jwt_required()
@role_required('parent', 'teacher')
def me():
    """Return the authenticated user's full profile and school details."""
    user      = g.mobile_user
    role_name = user.role.name if user.role else None
    # P2: the school block is served from the per-school branding cache
    # (identical field-for-field payload, built by context_cache from the
    # user's OWN server-side school_id; invalidated on school-settings save,
    # 300 s TTL). Cache off/miss → same School query as before.
    from app.utils.context_cache import get_school_branding
    school_data = get_school_branding(user.school_id)

    children = None
    if role_name == 'parent':
        children = [
            {
                'id':         c.id,
                'student_id': c.student_id,
                'name':       c.full_name,
                'photo':      photo_url(student_display_value(c)),
                'section':    c.section.name if c.section else None,
                'grade':      c.section.grade.name if c.section and c.section.grade else None,
                'status':     c.status,
            }
            for c in user.children
        ]

    return ok(
        user={
            'id':         user.id,
            'name':       user.full_name,
            'username':   user.username,
            'email':      user.email,
            'phone':      user.phone,
            'avatar':     user.avatar,
            'role':       role_name,
            'locale':     user.locale,
            'school_id':  user.school_id,
            'last_login': user.last_login.isoformat() if user.last_login else None,
        },
        school=school_data,
        children=children,
    )


@mobile_api_bp.route('/me/device-token', methods=['POST'])
@jwt_required()
@role_required('parent', 'teacher')
def update_device_token():
    """
    Save or update the FCM push notification token for this device.

    Request body (JSON):
      { "device_token": "<FCM registration token>", "locale": "ar",
        "platform": "android"|"ios"|"web", "device_name": "..." }

    Accepts 'device_token' (Flutter field name) or 'fcm_token' interchangeably.
    """
    payload = request.get_json(silent=True) or {}
    token = submitted_fcm_token(payload)
    if not token:
        return err('device_token is required')

    user, session, _ = sessions.locked_identity(g.mobile_user.id, g.mobile_session_id, g.mobile_payload)
    platform = (payload.get('platform') or 'android').strip()[:20]
    device_name = (payload.get('device_name') or '').strip()[:200] or None
    devices.register(user, session, token, platform=platform, device_name=device_name)
    if payload.get('locale'):
        user.locale = payload['locale'][:10]
    db.session.commit()
    return ok(message='device_token_saved')


@mobile_api_bp.route('/me/device-token', methods=['DELETE'])
@jwt_required()
def delete_device_token():
    """
    Unregister the FCM token of the device that is logging out.

    Request body (JSON): { "fcm_token": "..." }  ('device_token' also accepted)

    Open to every authenticated mobile role: it can only deactivate the
    caller's own row for exactly this token. Any supplied token gets the same
    200 body — whether it existed, was already inactive or belongs to someone
    else is never revealed. The user's other devices keep their registrations.
    """
    token = submitted_fcm_token(request.get_json(silent=True))
    if not token:
        return err('fcm_token is required')
    user, session, _ = sessions.locked_identity(g.mobile_user.id, g.mobile_session_id, g.mobile_payload)
    devices.unregister(user, session, token)
    db.session.commit()
    return ok()
