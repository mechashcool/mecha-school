import os
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()

# Known-insecure placeholder. If the running process ever uses this value in
# production the app must refuse to start (see ProductionConfig.init_app),
# because anyone reading the source can forge sessions and JWT tokens.
INSECURE_SECRET_PLACEHOLDER = 'dev-only-insecure-secret-change-me'


class Config:
    """Base configuration."""
    SECRET_KEY = os.environ.get('SECRET_KEY') or INSECURE_SECRET_PLACEHOLDER
    # Dedicated signing key for mobile JWTs. Falls back to SECRET_KEY when unset
    # so existing deployments keep working, but a distinct key is recommended.
    JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY') or None
    MOBILE_SESSION_ISSUANCE_ENABLED = os.environ.get('MOBILE_SESSION_ISSUANCE_ENABLED') == '1'
    MOBILE_SESSION_CONVERSION_ENABLED = os.environ.get('MOBILE_SESSION_CONVERSION_ENABLED') == '1'
    MOBILE_LEGACY_INVALIDATION_ENABLED = os.environ.get('MOBILE_LEGACY_INVALIDATION_ENABLED') == '1'
    MOBILE_SESSION_ELIGIBLE_USER_IDS = frozenset(
        value.strip() for value in os.environ.get('MOBILE_SESSION_ELIGIBLE_USER_IDS', '').split(',')
        if value.strip()
    )
    MOBILE_SESSION_RECOVERY_KEY_ID = os.environ.get('MOBILE_SESSION_RECOVERY_KEY_ID')
    MOBILE_SESSION_RECOVERY_KEYS = os.environ.get('MOBILE_SESSION_RECOVERY_KEYS', '{}')
    MOBILE_SESSION_RECOVERY_SECONDS = os.environ.get('MOBILE_SESSION_RECOVERY_SECONDS', '900')
    SQLALCHEMY_ENGINE_OPTIONS = {'hide_parameters': True}
    # Fernet key used to encrypt each school's public registration token at rest
    # so the Super Admin can copy the active link at any time. When unset, a key
    # is derived deterministically from SECRET_KEY (see
    # app/utils/registration_tokens.py). A dedicated, stable key is recommended
    # in production: if SECRET_KEY rotates, existing links stay VALID (the sha256
    # lookup hash is unaffected) but become non-recoverable for copy until
    # regenerated.
    REGISTRATION_TOKEN_KEY = os.environ.get('REGISTRATION_TOKEN_KEY') or None
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', 'app/static/uploads')
    MAX_CONTENT_LENGTH = int(os.environ.get('MAX_CONTENT_LENGTH', 16 * 1024 * 1024))
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'pdf', 'doc', 'docx'}

    # Pagination
    ITEMS_PER_PAGE = 20

    # Session / cookie hardening (applies to all environments).
    PERMANENT_SESSION_LIFETIME = timedelta(hours=1)   # normal session timeout
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = 'Lax'
    # Duration of the Flask-Login "remember me" persistent cookie.
    # The session cookie is separate and still expires on browser close when
    # remember=False; this value controls the long-lived token cookie only.
    REMEMBER_COOKIE_DURATION = timedelta(days=30)
    # CSRF tokens stay valid for the life of the session rather than expiring
    # mid-form (avoids spurious 400s on long-open pages).
    WTF_CSRF_TIME_LIMIT = None

    # Supabase Storage — set these in Render environment variables for production
    SUPABASE_URL         = os.environ.get('SUPABASE_URL', '')
    # Accept the standard Supabase name SUPABASE_SERVICE_ROLE_KEY; fall back to
    # the legacy SUPABASE_SERVICE_KEY so existing deployments keep working.
    SUPABASE_SERVICE_KEY = (os.environ.get('SUPABASE_SERVICE_ROLE_KEY') or
                            os.environ.get('SUPABASE_SERVICE_KEY', ''))
    SUPABASE_BUCKET               = os.environ.get('SUPABASE_BUCKET', 'uploads')
    SUPABASE_STORAGE_BUCKET_MEDIA = os.environ.get('SUPABASE_STORAGE_BUCKET_MEDIA', 'school-media')
    # Public branding/identity bucket (Stage 2). School logos/favicons live here so
    # the 'uploads' and 'school-media' buckets can be flipped private without
    # breaking branding, PDFs, or the favicon. Stays PUBLIC.
    SUPABASE_PUBLIC_BRANDING_BUCKET = os.environ.get('SUPABASE_PUBLIC_BRANDING_BUCKET',
                                                     'public-branding')

    # ── Private-uploads master switch (Stage 2) ───────────────────────────────
    # When FALSE (default) every media URL resolves exactly as before Stage 2:
    # the stored public CDN URL is returned unchanged. When TRUE, private files
    # (student/employee photos & documents, receipts, homework/leave/complaint
    # attachments, and school identity/logo) resolve to short-lived signed URLs
    # — Flask-HMAC proxy for small files, Supabase-native signed URLs for
    # school-media (board media AND school identity/logo). public-branding only
    # ever holds the fixed global login assets (Core-School-logo.jpg,
    # core-school-background.png) and is never used for per-school identity.
    #
    # Flip this to 'true' once the public-branding bucket exists.
    # Unsetting it is an instant, code-level rollback independent of bucket state.
    PRIVATE_UPLOADS_ENABLED = (
        os.environ.get('PRIVATE_UPLOADS_ENABLED', 'false').lower() == 'true'
    )
    # Signed-URL lifetimes (seconds). Short by default — clients cache within TTL.
    SIGNED_FILE_TTL_SECONDS  = int(os.environ.get('SIGNED_FILE_TTL_SECONDS',  900))     # 15 min
    SIGNED_VIDEO_TTL_SECONDS = int(os.environ.get('SIGNED_VIDEO_TTL_SECONDS', 21600))   # 6 h

    # ── /media-proxy direct-delivery redirect (P0) ─────────────────────────────
    # When TRUE (default), /media-proxy verifies the HMAC token and then 302s to
    # a short-lived Supabase-native signed URL so the object streams from the
    # Supabase CDN instead of being buffered whole through a Flask worker thread.
    # Authorization is unchanged: the HMAC token is still required, and it is
    # only ever minted after route-level ownership checks. If native signing is
    # unavailable (no service key, Supabase error, legacy local-only file) the
    # route falls back to the previous authenticated streaming behaviour — never
    # to a raw or public URL. Set to 'false' for an instant rollback to the
    # pre-P0 proxy-streaming behaviour.
    MEDIA_PROXY_REDIRECT_ENABLED = (
        os.environ.get('MEDIA_PROXY_REDIRECT_ENABLED', 'true').lower() == 'true'
    )
    # Lifetime of the Supabase-native signed URL minted for a /media-proxy
    # redirect. Longer than SIGNED_FILE_TTL_SECONDS so the redirect target (and
    # its in-process cache entry) can be reused across many proxy hits.
    MEDIA_REDIRECT_SIGN_TTL_SECONDS = int(
        os.environ.get('MEDIA_REDIRECT_SIGN_TTL_SECONDS', 3600)
    )

    # ── Stable HMAC signed-URL windows (P1) ────────────────────────────────────
    # When TRUE (default), the exp embedded in /media-proxy HMAC URLs is
    # quantised to fixed windows (window = the URL's TTL) so repeated mints for
    # the same object inside one window produce a byte-identical URL. Stable
    # URLs let browser HTTP caches and the Flutter image cache actually hit
    # instead of re-downloading every photo on each request. Remaining validity
    # stays within [TTL, 2×TTL). Authorization is unchanged — the token still
    # grants exactly one (bucket, object) and is only minted after ownership
    # checks. Set to 'false' to restore per-request expiries (instant rollback).
    SIGNED_URL_STABLE_WINDOWS = (
        os.environ.get('SIGNED_URL_STABLE_WINDOWS', 'true').lower() == 'true'
    )

    # ── Backend read-cache layer (P2) ──────────────────────────────────────────
    # Master switch for the in-process TTL caches added in P2 (active academic
    # year id, school branding payload, mobile badge counts). When FALSE every
    # cached code path falls straight through to the previous per-request
    # database queries — an instant, behaviour-identical rollback. All caches
    # are per-process, keyed by their full isolation dimensions, and backed by
    # explicit invalidation hooks at the relevant write sites plus short TTLs
    # as the cross-worker staleness bound.
    BACKEND_CACHE_ENABLED = (
        os.environ.get('BACKEND_CACHE_ENABLED', 'true').lower() == 'true'
    )
    # Active-year id per school. Short: this value participates in tenant/year
    # scoping, so staleness after a rollover must stay tightly bounded even on
    # workers that missed the in-process invalidation hook.
    ACTIVE_YEAR_CACHE_TTL_SECONDS = int(
        os.environ.get('ACTIVE_YEAR_CACHE_TTL_SECONDS', 60)
    )
    # Serialized school branding block returned by /me (name, logo URL, colors,
    # contact). Display-only data; invalidated on school-settings save.
    SCHOOL_BRANDING_CACHE_TTL_SECONDS = int(
        os.environ.get('SCHOOL_BRANDING_CACHE_TTL_SECONDS', 300)
    )
    # Mobile badge-counts response. Matches the approved 30-60 s badge window
    # already used by the web sidebar badge cache; the user's own read/view
    # actions invalidate immediately.
    MOBILE_BADGE_CACHE_TTL_SECONDS = int(
        os.environ.get('MOBILE_BADGE_CACHE_TTL_SECONDS', 45)
    )

    # ── Observability (P3) ─────────────────────────────────────────────────────
    # Master switch for the in-process metrics layer: request timing,
    # slow-request / slow-query logging, and external-service (Supabase/FCM)
    # latency accounting. Aggregates only — no request bodies, no query
    # parameters, no tenant data are ever recorded. Set to 'false' for an
    # instant, behaviour-identical rollback.
    OBSERVABILITY_ENABLED = (
        os.environ.get('OBSERVABILITY_ENABLED', 'true').lower() == 'true'
    )
    # A request slower than this is logged once at WARNING (method, path
    # WITHOUT the query string, status, duration). 0 disables the log line.
    SLOW_REQUEST_MS = int(os.environ.get('SLOW_REQUEST_MS', 1500))
    # A single SQL statement slower than this is logged once at WARNING with
    # the statement truncated and WITHOUT bind parameters (no tenant data).
    # 0 disables the log line.
    SLOW_QUERY_MS = int(os.environ.get('SLOW_QUERY_MS', 500))
    # Shared secret for GET /ops/metrics and /ops/health/deep via the
    # X-Ops-Token header (for external monitoring agents). When unset, those
    # endpoints are reachable only by an authenticated super admin session —
    # fail closed, never open.
    OPS_METRICS_TOKEN = os.environ.get('OPS_METRICS_TOKEN', '')

    # ── Institute attendance notification outbox ──────────────────────────────
    # DEFAULT FALSE. While false, institute attendance behaves exactly as it
    # does today (in-app rows committed separately, Firebase called inline) and
    # nothing reads or writes the notification_outbox table — so this code is
    # safe to deploy before the migration is applied and before any worker
    # exists.
    #
    # While true, the parent in-app rows and the push-delivery jobs are written
    # inside the SAME transaction as the attendance rows, and the request never
    # contacts Firebase. Delivery is handled by the separate worker in
    # app/services/outbox_worker.py. There is no inline fallback: enabling this
    # flag without running the worker queues notifications durably rather than
    # sending them, which is a visible backlog, not silent loss.
    INSTITUTE_ATTENDANCE_OUTBOX_ENABLED = (
        os.environ.get('INSTITUTE_ATTENDANCE_OUTBOX_ENABLED', 'false')
        .strip().lower() == 'true'
    )

    # ── Durable notification outbox for NORMAL SCHOOL / AI Face attendance ────
    # Separate flag, separate rollout. Default FALSE, so deploying this code
    # changes nothing: the AI Face WebSocket path keeps its existing inline
    # notification behaviour exactly.
    #
    # While true, the check-in / check-out push jobs are written inside the SAME
    # transaction as the StudentAttendance change, and the device request never
    # contacts Firebase. The SAME worker that already serves institute
    # attendance (app/services/outbox_worker.py) delivers them. There is no
    # inline fallback: enqueue and inline-send together would double-deliver.
    #
    # This flag has no effect on institute attendance, and
    # INSTITUTE_ATTENDANCE_OUTBOX_ENABLED has no effect on AI Face.
    AIFACE_ATTENDANCE_OUTBOX_ENABLED = (
        os.environ.get('AIFACE_ATTENDANCE_OUTBOX_ENABLED', 'false')
        .strip().lower() == 'true'
    )

    # ── Durable notification outbox for MANUAL school student attendance ──────
    # Third independent flag, default FALSE. Covers ONLY the manual save handler
    # (POST /attendance/take/<section_id>). Automatic absence, the scheduler, AI
    # Face and institute attendance are NOT affected by it.
    #
    # While true, the parent in-app rows (absence only, as today) and the push
    # jobs are written inside the SAME transaction as the StudentAttendance
    # change, and the request never contacts Firebase. The shared worker
    # (app/services/outbox_worker.py) delivers them; it must receive the same
    # value, which it does through the shared .env it loads.
    MANUAL_ATTENDANCE_OUTBOX_ENABLED = (
        os.environ.get('MANUAL_ATTENDANCE_OUTBOX_ENABLED', 'false')
        .strip().lower() == 'true'
    )

    # ── Durable notification outbox for AUTOMATIC school absence ──────────────
    # Fourth independent flag, default FALSE. Covers every automatic-absence
    # producer: _run_auto_absent (GET /attendance/, "mark absent today", the
    # scheduler and its midnight catch-up) and the shift-mode producers in
    # app/services/auto_attendance.py. The absence decision itself is untouched.
    #
    # While true, the absence rows, the parent in-app rows and the push jobs
    # commit in ONE transaction per existing commit unit (school, shift or
    # shiftless fallback) and no Firebase call is made by the triggering
    # request or scheduler thread. The scheduler runs inside the web process,
    # so both read this same value.
    AUTO_ABSENCE_OUTBOX_ENABLED = (
        os.environ.get('AUTO_ABSENCE_OUTBOX_ENABLED', 'false')
        .strip().lower() == 'true'
    )

    # ── Durable push for "أرسل درسي" (institute study request viewed) ─────────
    # Fifth independent flag, default FALSE. Controls ONLY whether push jobs
    # are staged when the administration first marks a study request viewed.
    # The parent's in-app Notification row is written regardless of this flag
    # (the business event happened). While true, the push jobs commit in the
    # SAME transaction as the viewed update and the shared worker
    # (app/services/outbox_worker.py) delivers them — no Firebase call in the
    # admin request, and no inline fallback.
    STUDY_REQUEST_OUTBOX_ENABLED = (
        os.environ.get('STUDY_REQUEST_OUTBOX_ENABLED', 'false')
        .strip().lower() == 'true'
    )

    # ── Delayed homework notifications — both OFF by default ─────────────────
    # DEFER (web/mobile request side): a homework published in the future is
    # saved PENDING (homework.parents_notified_at IS NULL) and nobody is
    # notified until it publishes; one published today is staged at once as
    # in-app rows + outbox push jobs. Off: the original immediate notification
    # path runs unchanged and nothing is ever left pending.
    HOMEWORK_PUBLISH_DEFER_ENABLED = (
        os.environ.get('HOMEWORK_PUBLISH_DEFER_ENABLED', 'false')
        .strip().lower() == 'true'
    )
    # SWEEP (outbox worker side): the worker notifies pending homework once it
    # publishes, from HOMEWORK_PUBLISH_SEND_HOUR school-local time, catching up
    # after a missed run. Enable it BEFORE DEFER; disable it only after the
    # pending count is 0. Independent of FEE_REMINDER_SCHEDULER_DISABLED.
    HOMEWORK_PUBLISH_SWEEP_ENABLED = (
        os.environ.get('HOMEWORK_PUBLISH_SWEEP_ENABLED', 'false')
        .strip().lower() == 'true'
    )
    # Invalid values fall back to the defaults in app/services/homework_publish.py.
    HOMEWORK_PUBLISH_SEND_HOUR = os.environ.get('HOMEWORK_PUBLISH_SEND_HOUR', '7')
    HOMEWORK_PUBLISH_SWEEP_SECONDS = os.environ.get('HOMEWORK_PUBLISH_SWEEP_SECONDS', '60')

    # ── Redis coordination (P3) — OPTIONAL ────────────────────────────────────
    # When REDIS_URL is unset (the default) every Redis-backed feature silently
    # degrades to the existing in-process behaviour: pushes use the P0 thread
    # pool, caches stay per-process with their TTL staleness bound, rate
    # limiting stays per-worker. Core academic/financial/attendance operations
    # never depend on Redis availability.
    REDIS_URL = os.environ.get('REDIS_URL', '')
    # Namespace prefix so several environments (staging/prod) can share one
    # Redis instance without key collisions.
    REDIS_KEY_PREFIX = os.environ.get('REDIS_KEY_PREFIX', 'mecha')

    # ── Durable push queue (P3) ────────────────────────────────────────────────
    # When TRUE *and* REDIS_URL is configured, background push tasks
    # (send_push_batch and the registered notification fan-out tasks) are
    # enqueued as JSON jobs in a Redis list instead of the in-process thread
    # pool, so queued pushes survive Gunicorn worker recycling and restarts.
    # Payloads are primitives only; every consumer-side DB query keeps its
    # explicit ownership filters. Without Redis this flag has no effect.
    DURABLE_PUSH_QUEUE_ENABLED = (
        os.environ.get('DURABLE_PUSH_QUEUE_ENABLED', 'true').lower() == 'true'
    )
    # A job that raises (infra/DB failure — FCM per-item failures never raise)
    # is re-queued up to this many total attempts, then dropped with an ERROR log.
    DURABLE_QUEUE_MAX_ATTEMPTS = int(os.environ.get('DURABLE_QUEUE_MAX_ATTEMPTS', 3))

    @staticmethod
    def init_app(app):
        pass


class DevelopmentConfig(Config):
    """Development configuration."""
    DEBUG = True
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL') or \
        'postgresql://postgres:password@localhost:5432/almuhandis_db'
    SQLALCHEMY_ECHO = False


class ProductionConfig(Config):
    """Production configuration."""
    DEBUG = False
    # Cookies must only travel over HTTPS in production.
    SESSION_COOKIE_SECURE = True
    REMEMBER_COOKIE_SECURE = True
    PREFERRED_URL_SCHEME = 'https'
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL')
    # Pool math (per Gunicorn worker process):
    #   web threads:       WEB_CONCURRENCY(2) × GUNICORN_THREADS(2) = 4
    #   scheduler threads: fee_reminder + auto_attendance + hikvision = up to 3
    #   headroom:          max_overflow covers transient bursts
    # Supabase free tier: 60 direct connections, so 5 × 2 workers = 10 base is safe.
    SQLALCHEMY_ENGINE_OPTIONS = {
        'hide_parameters': True,
        'pool_pre_ping': True,
        'pool_recycle':  int(os.environ.get('SQLALCHEMY_POOL_RECYCLE',  1800)),
        'pool_size':     int(os.environ.get('SQLALCHEMY_POOL_SIZE',     5)),
        'max_overflow':  int(os.environ.get('SQLALCHEMY_MAX_OVERFLOW',  10)),
        'pool_timeout':  int(os.environ.get('SQLALCHEMY_POOL_TIMEOUT',  30)),
        'connect_args': {
            'connect_timeout': int(os.environ.get('SQLALCHEMY_CONNECT_TIMEOUT', 10)),
            'keepalives':          1,
            'keepalives_idle':    30,
            'keepalives_interval': 10,
            'keepalives_count':    5,
        },
    }

    @classmethod
    def init_app(cls, app):
        Config.init_app(app)
        import logging

        # ── Fail-fast: never run production with a publicly-known secret ──────
        # A missing or placeholder SECRET_KEY lets anyone forge session cookies
        # and mobile JWTs. Refuse to boot rather than serve in that state.
        secret = app.config.get('SECRET_KEY')
        if not secret or secret == INSECURE_SECRET_PLACEHOLDER:
            raise RuntimeError(
                'SECRET_KEY is not set (or uses the insecure default). '
                'Set a strong, random SECRET_KEY environment variable before '
                'starting the application in production.'
            )
        if len(secret) < 32:
            logging.getLogger('mecha').warning(
                '[security] SECRET_KEY is shorter than 32 characters; '
                'use a longer random value for stronger protection.'
            )
        if not app.config.get('DATABASE_URL') and not app.config.get('SQLALCHEMY_DATABASE_URI'):
            logging.getLogger('mecha').warning('[security] DATABASE_URL is not set.')

        opts = cls.SQLALCHEMY_ENGINE_OPTIONS
        logging.getLogger('mecha').warning(
            '[DB] pool_size=%s  max_overflow=%s  pool_timeout=%s  pool_recycle=%s',
            opts.get('pool_size'), opts.get('max_overflow'),
            opts.get('pool_timeout'), opts.get('pool_recycle'),
        )


class TestingConfig(Config):
    """Testing configuration."""
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'postgresql://postgres:password@localhost:5432/almuhandis_test'
    WTF_CSRF_ENABLED = False


config = {
    'development': DevelopmentConfig,
    'production': ProductionConfig,
    'testing': TestingConfig,
    'default': DevelopmentConfig
}
