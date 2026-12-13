"""
Mobile API — JWT utilities and shared helpers.

Legacy and managed auth set current_user and the server-derived ORM scope only
after validating the Bearer credential. Managed auth does not log into the web
session.
"""
from functools import wraps

from flask import current_app, g, jsonify, request, url_for
from flask_login import login_user

from app.services.mobile_auth_sessions import AuthFailure, authenticate, credential
from app.services.mobile_auth_sessions import decode_token as decode_token, encode_token as encode_token


# ─── Token helpers ────────────────────────────────────────────────────────────

def bearer_credential(*token_types):
    header = request.headers.get('Authorization', '')
    if not header.startswith('Bearer '):
        raise AuthFailure('missing_token')
    raw = header[7:].strip()
    return raw, *credential(raw, token_types)


# ─── Decorators ───────────────────────────────────────────────────────────────

def jwt_required(token_type: str = 'access'):
    """
    Validate the Bearer token in the Authorization header.
    On success:
      - Sets g.mobile_user  (the User ORM object)
      - Populates current_user without a reusable cookie for managed JWTs
      - Calls set_mobile_request_scope(user) so ORM school/year filtering
        is applied for the rest of the request (school_id is taken from the
        server-side User row, never from client-supplied token claims)
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            _, payload, user_id, sid = bearer_credential(token_type)
            user = authenticate(user_id, sid, payload)
            if sid is None:
                login_user(user, remember=False)
            else:
                # Flask-Login 0.6.3 caches current_user here for this request.
                # login_user would also set a reusable Flask session cookie.
                g._login_user = user

            # Set school/year scope from the authenticated User so all subsequent
            # ORM queries in this request receive the correct tenant filters.
            # _set_request_scope() (before_request) skips mobile paths and caches
            # nothing; we set it here after auth so the scope is non-None.
            from app.utils.scoping import set_mobile_request_scope
            set_mobile_request_scope(user)

            g.mobile_user    = user
            g.mobile_payload = payload
            g.mobile_session_id = sid
            return f(*args, **kwargs)
        return wrapper
    return decorator


def role_required(*roles: str):
    """
    Check that g.mobile_user.role.name is in the allowed roles list.
    Must be stacked AFTER @jwt_required().
    """
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            user = g.get('mobile_user')
            if not user or not user.role or user.role.name not in roles:
                return jsonify({'ok': False, 'error': 'forbidden'}), 403
            return f(*args, **kwargs)
        return wrapper
    return decorator


# ─── Photo URL helper ─────────────────────────────────────────────────────────

def photo_url(photo: str | None, *, want_video: bool = False) -> str | None:
    """
    Return an absolute URL for a stored photo / media value, safe for JSON.

    - Supabase / CDN URLs (http/https) → returned as-is (external pass-through).
    - Locally-stored uploads ('uploads/...') → absolute URL served by the Flask
      `media` blueprint (/media/uploads/...), only when the file exists on disk.
      The media route is reachable through the reverse proxy regardless of how
      the proxy maps the /static/ location, so newly uploaded files load even
      when nginx's /static/ alias does not point at app/static/uploads/.
    - None / empty / missing file → None (mobile client shows local placeholder).

    ``want_video``: when the value is a private Supabase upload, mint a
    Supabase-native signed CDN URL (which supports HTTP Range/seeking) instead of
    the Flask /media-proxy URL (which streams the whole file with no Range). Set
    it for video media so mobile players can seek; leave it False for images and
    thumbnails. Has no effect on external or public-branding URLs.

    The scheme is taken from PREFERRED_URL_SCHEME (config) — 'https' in
    production, 'http' in local dev — so the URL is HTTPS behind the VPS proxy
    even though Flask itself receives plain HTTP from nginx.
    """
    if not photo:
        return None
    # Stage 2: when private uploads are on, resolve any mappable upload (full
    # Supabase URL OR relative uploads/… path) to a signed URL the app can open
    # without an auth header; public branding stays a public URL. Non-mappable
    # values fall through to the legacy local logic unchanged.
    if current_app.config.get('PRIVATE_UPLOADS_ENABLED'):
        from app.utils.upload_access import supabase_media_url
        signed = supabase_media_url(photo, want_video=want_video)
        if signed is not None:
            return signed
    if photo.startswith(('http://', 'https://')):
        return photo
    import os
    try:
        # Normalize: drop any leading slash and an optional 'static/' prefix so
        # `rel` is always a path relative to the Flask static folder.
        rel = photo.lstrip('/')
        if rel.startswith('static/'):
            rel = rel[len('static/'):]

        full_path = os.path.join(current_app.root_path, 'static', rel)
        if not os.path.isfile(full_path):
            return None

        scheme = current_app.config.get('PREFERRED_URL_SCHEME', 'https')

        # Uploaded media → served by the media blueprint (proxy-independent).
        if rel.startswith('uploads/'):
            return url_for('media.serve', stored=rel, _external=True, _scheme=scheme)
        # Any other static asset (rare in mobile payloads) keeps the /static URL.
        return url_for('static', filename=rel, _external=True, _scheme=scheme)
    except Exception:
        return None


# ─── Institution identity ─────────────────────────────────────────────────────

def institution_identity(school) -> dict:
    """Normalized institution type of a server-side School row, for the mobile
    ``school`` block (login and /me).

    Derived ONLY from School.is_institute, the single authoritative rule:
    'institute' is returned exclusively for an explicit institute; NULL, empty,
    'school' and any unrecognised legacy value are 'school'. Never read from the
    request or the JWT, and deliberately not a token claim — the Super Admin
    can change it while tokens remain valid.
    """
    from app.models import School

    is_institute = bool(getattr(school, 'is_institute', False))
    return {
        'institution_type': (School.INSTITUTION_INSTITUTE if is_institute
                             else School.INSTITUTION_SCHOOL),
        'is_institute': is_institute,
    }


# ─── Pagination helper (P3) ───────────────────────────────────────────────────

def page_args(default_limit: int = 50, max_limit: int = 100):
    """Parse ?limit= and ?offset= safely: bounded and crash-proof.

    Replaces the raw ``int(request.args.get(...))`` pattern, which returned a
    500 on non-numeric input and let a negative limit reach Postgres (SQL
    error → 500). Behaviour for well-formed input is unchanged:
      * valid 0 ≤ limit ≤ max_limit → used as-is (limit=0 still means "empty
        page", preserving the existing contract),
      * limit > max_limit → clamped to max_limit (as before),
      * non-numeric / negative limit → default_limit,
      * non-numeric / negative offset → 0.
    """
    try:
        limit = int(request.args.get('limit', default_limit))
    except (TypeError, ValueError):
        limit = default_limit
    if limit < 0:
        limit = default_limit
    try:
        offset = int(request.args.get('offset', 0))
    except (TypeError, ValueError):
        offset = 0
    return min(limit, max_limit), max(offset, 0)


# ─── FCM device-token ownership ──────────────────────────────────────────────

# Matches MobileDeviceToken.fcm_token / User.device_token (String(512)). A
# longer value can never match a stored token, so it is not looked up at all.
_FCM_TOKEN_MAX_LEN = 512


def submitted_fcm_token(payload) -> str:
    """The FCM token from a JSON body: 'fcm_token' or Flutter's 'device_token'.
    Returns '' when absent, not a string, or longer than any stored token."""
    if not isinstance(payload, dict):
        return ''
    token = payload.get('fcm_token') or payload.get('device_token') or ''
    if not isinstance(token, str):
        return ''
    token = token.strip()
    return token if len(token) <= _FCM_TOKEN_MAX_LEN else ''


# Response helpers

def ok(**kwargs):
    """Return a standard success JSON response."""
    return jsonify({'ok': True, **kwargs})


def ok_etag(**kwargs):
    """Standard success JSON response with HTTP validation (P2).

    Computes a strong ETag over the exact response bytes and answers 304 (no
    body) when the client's If-None-Match matches. Because the payload is
    built AFTER authentication/authorization and the ETag is derived from that
    per-user payload, a 304 can never disclose anything the 200 would not.
    Cache-Control is ``private, no-cache``: shared caches must not store it,
    and clients must revalidate every time — clients that never send
    If-None-Match (the current app) get a normal 200, byte-identical to ok().
    """
    import hashlib

    resp = jsonify({'ok': True, **kwargs})
    etag = hashlib.sha256(resp.get_data()).hexdigest()[:32]
    resp.set_etag(etag)
    resp.headers['Cache-Control'] = 'private, no-cache'
    resp = resp.make_conditional(request)
    if resp.status_code == 304:
        # Werkzeug strips the entity only at WSGI send time; drop it here too
        # so the saved retransmission is guaranteed at every layer.
        resp.set_data(b'')
    return resp


def err(message: str, status: int = 400):
    """Return a standard error JSON response."""
    return jsonify({'ok': False, 'error': message}), status
