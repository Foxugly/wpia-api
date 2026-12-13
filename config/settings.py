from __future__ import annotations

import os
import secrets
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import corsheaders.defaults
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on"}


def _env_list(name: str, default: str = "") -> list[str]:
    return [item.strip() for item in _env(name, default).split(",") if item.strip()]


def _read_release(base_dir: Path) -> str:
    """Deployed version: the `RELEASE` file CI writes into the bundle, else `dev`."""
    try:
        return (base_dir / "RELEASE").read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"


#: Version shown by `/health/` and the default Sentry release.
RELEASE = _read_release(BASE_DIR)

#: Fleet env selector (OPERATIONS.md §3.14): `PROD` or `DEV`, no default. A
#: prod box whose env failed to load must refuse to start, not boot in DEV
#: with DEBUG on.
STATE = _env("STATE").upper()
if STATE not in {"DEV", "PROD"}:
    raise ImproperlyConfigured("STATE must be set to DEV or PROD")
# DEBUG can only ever be on in DEV: DEBUG=true next to STATE=PROD is ignored.
DEBUG = STATE == "DEV" and _env_bool("DEBUG", True)

SECRET_KEY = _env("SECRET_KEY")
if not SECRET_KEY:
    if STATE == "PROD":
        raise ImproperlyConfigured("SECRET_KEY must be set when STATE=PROD")
    # DEV only: a random key per process, never a constant anyone could read
    # in the repo and use to forge JWTs. Set SECRET_KEY in a dev `.env` to keep
    # sessions and enrolled TOTP secrets across restarts.
    SECRET_KEY = secrets.token_urlsafe(50)

if STATE == "PROD":
    ALLOWED_HOSTS = _env_list("ALLOWED_HOSTS")
    if not ALLOWED_HOSTS:
        raise ImproperlyConfigured("ALLOWED_HOSTS must be set when STATE=PROD")
else:
    ALLOWED_HOSTS = _env_list("ALLOWED_HOSTS", "127.0.0.1,localhost,testserver")
CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.postgres",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "drf_spectacular",
    "rest_framework_simplejwt.token_blacklist",
    "apps.accounts",
    "apps.api_auth",
    "apps.api",
    "apps.ai",
    "apps.rules",
    "apps.search",
    "apps.chat",
]
if DEBUG:
    # Local convenience only: production is administered from the SPA (TOTP).
    INSTALLED_APPS.insert(0, "django.contrib.admin")

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]

# Database: fleet DB_* convention (OPERATIONS.md 3.13). PostgreSQL everywhere, local
# development included: the search needs pgvector, SQLite cannot run it.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _env("DB_NAME", "wpia"),
        "USER": _env("DB_USER", "wpia"),
        "PASSWORD": os.environ.get("DB_PASSWORD", ""),
        "HOST": _env("DB_HOST", "127.0.0.1"),
        "PORT": _env("DB_PORT", "5432"),
        # 0 by default: only the gunicorn unit sets DB_CONN_MAX_AGE.
        "CONN_MAX_AGE": int(_env("DB_CONN_MAX_AGE", "0")),
        "CONN_HEALTH_CHECKS": True,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation."
        "UserAttributeSimilarityValidator"
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "fr"
#: UI languages (fleet standard). Answers are always in French.
LANGUAGES = [
    ("fr", "Français"),
    ("nl", "Nederlands"),
    ("en", "English"),
    ("it", "Italiano"),
    ("es", "Español"),
]
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_URL = "/static/"
STATIC_ROOT = str(BASE_DIR / "staticfiles")

#: Imported rulebooks: private, never served over HTTP.
MEDIA_ROOT = _env("MEDIA_ROOT", str(BASE_DIR / "data" / "sources"))
FILE_UPLOAD_PERMISSIONS = 0o640
FILE_UPLOAD_DIRECTORY_PERMISSIONS = None

#: Base URL of the SPA, used in confirmation and reset links.
FRONTEND_URL = _env("FRONTEND_URL", "http://localhost:4200").rstrip("/")

# Transactional mail (OPERATIONS.md §3.17): Microsoft Graph in prod.
# Django 6.1 `MAILERS` (EMAIL_BACKEND is deprecated); the env var keeps its name.
_email_backend = _env("EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
MAILERS = {"default": {"BACKEND": _email_backend}}
if STATE == "PROD" and _email_backend.endswith("console.EmailBackend"):
    raise ImproperlyConfigured(
        "EMAIL_BACKEND cannot be the console backend when STATE=PROD"
    )
DEFAULT_FROM_EMAIL = _env("DEFAULT_FROM_EMAIL", "no-reply@foxugly.com")
GRAPH_TENANT_ID = _env("GRAPH_TENANT_ID")
GRAPH_CLIENT_ID = _env("GRAPH_CLIENT_ID")
GRAPH_CLIENT_SECRET = _env("GRAPH_CLIENT_SECRET")
GRAPH_SENDER = _env("GRAPH_SENDER", DEFAULT_FROM_EMAIL)
#: Cloudflare Turnstile secret (password reset). Empty = off.
TURNSTILE_SECRET_KEY = _env("TURNSTILE_SECRET_KEY")
#: Send account mails on a background thread (no timing hint about accounts).
WPIA_MAIL_ASYNC = _env_bool("WPIA_MAIL_ASYNC", True)

#: Embed an imported rulebook on a background thread.
WPIA_JOBS_ASYNC = _env_bool("WPIA_JOBS_ASYNC", True)
#: The superadmin's TOTP second factor. On by default; the owner turned it off
#: in production until the paid launch (SSM `/wpia/prod/SUPERADMIN_TOTP=false`,
#: 2026-12-09).
SUPERADMIN_TOTP = _env_bool("SUPERADMIN_TOTP", True)
#: A conversation unused for this long is deleted (purge_conversations, GDPR).
CONVERSATION_DAYS = int(_env("CONVERSATION_DAYS", "180"))
#: A self-registered account whose mail was never confirmed is deleted after this.
UNCONFIRMED_DAYS = int(_env("UNCONFIRMED_DAYS", "7"))

#: Questions per day: each account's plan sets its own limit (apps.chat.quota).
#: The day ends at midnight in this zone.
QUOTA_TIME_ZONE = _env("QUOTA_TIME_ZONE", "Europe/Brussels")
#: Every account together, superadmins aside; 0 = no global cap. A guard against
#: a wave of free accounts, well before the Anthropic monthly cap cuts everything.
ASK_DAILY_GLOBAL = int(_env("ASK_DAILY_GLOBAL", "500"))

# Claude (answers) and Voyage (embeddings). No key = 503 ai_not_configured.
ANTHROPIC_API_KEY = _env("ANTHROPIC_API_KEY")
ANTHROPIC_MODEL = _env("ANTHROPIC_MODEL", "claude-opus-5-5")
ANTHROPIC_EFFORT = _env("ANTHROPIC_EFFORT", "medium")
ANTHROPIC_TIMEOUT_SECONDS = int(_env("ANTHROPIC_TIMEOUT_SECONDS", "90"))
#: A whole answer, start to end.
ANSWER_MAX_SECONDS = int(_env("ANSWER_MAX_SECONDS", "180"))
VOYAGE_API_KEY = _env("VOYAGE_API_KEY")
VOYAGE_MODEL = _env("VOYAGE_MODEL", "voyage-4-large")
VOYAGE_RERANK_MODEL = _env("VOYAGE_RERANK_MODEL", "rerank-2.5")
#: List prices in USD per million tokens: input, output, cache read, cache write
#: (5-minute). A dated model id takes the price of its name. Check them when the
#: model changes: anthropic.com/pricing, docs.voyageai.com/docs/pricing.
AI_PRICES = {
    "claude-opus-5-5": (4, 20, Decimal("0.2"), 5),
    "voyage-4-large": (Decimal("0.12"), 0, 0, 0),
    "rerank-2.5": (Decimal("0.05"), 0, 0, 0),
}
#: When today's AI cost (UTC day, AI_PRICES) crosses this, the superadmins get
#: one mail that day (apps.ai.alerts); 0 = off.
AI_DAILY_ALERT_USD = Decimal(_env("AI_DAILY_ALERT_USD", "5"))
#: Cosine distance beyond which a passage is off topic (set by run_eval).
SEARCH_MAX_DISTANCE = float(_env("SEARCH_MAX_DISTANCE", "0.75"))
#: Let Voyage's reranker order the fused results (apps.search.rerank). Off until
#: run_eval --rerank shows it finds more of the right articles.
SEARCH_RERANK = _env_bool("SEARCH_RERANK", False)
#: Search each question in the edition of its language when a rulebook has one
#: (apps.search.language), instead of French first. Off until run_eval
#: --reader-language shows it finds more of the right articles.
SEARCH_READER_LANGUAGE = _env_bool("SEARCH_READER_LANGUAGE", False)
#: Carrying an interpretation over (apps.rules.carry): an article of the new
#: edition at least this similar (cosine, 1 - distance) to an old article that
#: is missing or rewritten is proposed; at least CARRY_TICK_SIMILARITY, it is
#: ticked from the start. Same embeddings as the search, no new call.
CARRY_SUGGEST_SIMILARITY = float(_env("CARRY_SUGGEST_SIMILARITY", "0.5"))
CARRY_TICK_SIMILARITY = float(_env("CARRY_TICK_SIMILARITY", "0.8"))

# Redis db 14 is WPIA' (OPERATIONS.md §3.4): cache + throttle counters only.
REDIS_URL = _env("REDIS_URL", "redis://127.0.0.1:6379/14")

# Cache = DRF throttle counters. LocMem is per process and emptied by every
# restart (FABRIC-3): a deploy or a second worker would reset the login/MFA
# limits. With an explicit REDIS_URL they are shared and survive restarts; the
# prefix keeps the keys apart from other apps'. Required in PROD; no REDIS_URL
# (tests, local dev without Redis): LocMem.
if not _env("REDIS_URL") and STATE == "PROD":
    raise ImproperlyConfigured(
        "REDIS_URL must be set when STATE=PROD (shared throttle cache)"
    )
if _env("REDIS_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": REDIS_URL,
            "KEY_PREFIX": "wpia-cache",
        }
    }
else:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
REST_FRAMEWORK = {
    # SimpleJWT only: a short-lived access token kept in the SPA's memory, the
    # refresh token in an HttpOnly cookie (apps/api_auth/refresh_cookie.py). No
    # SessionAuthentication, so CSRF never applies to the API.
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Every error body is `{code, detail}` (ServiceError included).
    "EXCEPTION_HANDLER": "apps.api.exceptions.exception_handler",
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": _env("THROTTLE_ANON", "60/min"),
        "user": _env("THROTTLE_USER", "300/min"),
        "login": _env("THROTTLE_LOGIN", "10/hour"),
        # Per username, only FAILED password steps count (FLEET-7).
        "login_username": _env("THROTTLE_LOGIN_USERNAME", "20/hour"),
        # TOTP: a 6-digit code is guessable, so verify/confirm are bounded per
        # client IP AND per account (the one the mfa_token names).
        "mfa": _env("THROTTLE_MFA", "5/min"),
        "mfa_user": _env("THROTTLE_MFA_USER", "5/min"),
        "email": _env("THROTTLE_EMAIL", "5/hour"),
        "delete_account": _env("THROTTLE_DELETE_ACCOUNT", "5/hour"),
        # Claude calls cost money: per user.
        "ask": _env("THROTTLE_ASK", "120/hour"),
        "search": _env("THROTTLE_SEARCH", "200/hour"),
    },
    # nginx is the single reverse proxy: trust only the last X-Forwarded-For
    # entry, never what the client put there itself.
    "NUM_PROXIES": 1,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "WPIA API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # The schema reveals the API surface: same JWT as everything else.
    "SERVE_PERMISSIONS": ["rest_framework.permissions.IsAuthenticated"],
    "SERVE_AUTHENTICATION": [
        "rest_framework_simplejwt.authentication.JWTAuthentication"
    ],
    # Two models have a `state`: stable names for the generated client.
    "ENUM_NAME_OVERRIDES": {
        "StateEnum": "apps.rules.models.RuleVersion.STATES",
        "EmbeddingStateEnum": "apps.rules.models.EmbeddingJob.STATES",
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=int(_env("JWT_ACCESS_MINUTES", "15"))),
    # Sliding window: every refresh rotates the token and blacklists the old one.
    "REFRESH_TOKEN_LIFETIME": timedelta(days=int(_env("JWT_REFRESH_DAYS", "7"))),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,
    "UPDATE_LAST_LOGIN": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

# Origins allowed to use the cookie mode (checked server-side on `Origin`).
if STATE == "PROD":
    CORS_ALLOWED_ORIGINS = _env_list("CORS_ALLOWED_ORIGINS")
    if not CORS_ALLOWED_ORIGINS:
        raise ImproperlyConfigured("CORS_ALLOWED_ORIGINS must be set when STATE=PROD")
else:
    CORS_ALLOWED_ORIGINS = _env_list(
        "CORS_ALLOWED_ORIGINS", "http://127.0.0.1:4200,http://localhost:4200"
    )
if "*" in CORS_ALLOWED_ORIGINS:
    raise ImproperlyConfigured("CORS_ALLOWED_ORIGINS must list explicit origins")
# The SPA sends the HttpOnly refresh cookie and the cookie-mode opt-in header.
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = (*corsheaders.defaults.default_headers, "x-auth-mode")

# HttpOnly refresh cookie (web SPA only, opt-in via `X-Auth-Mode: cookie`).
AUTH_REFRESH_COOKIE_NAME = _env("AUTH_REFRESH_COOKIE_NAME", "wpia_refresh")
AUTH_REFRESH_COOKIE_PATH = "/api/v1/auth/"
AUTH_REFRESH_COOKIE_SECURE = _env_bool("AUTH_REFRESH_COOKIE_SECURE", True)

# Mandatory TOTP second factor. Secrets are encrypted at rest with Fernet; the
# key is derived (HKDF-SHA256) from WPIA_MFA_ENCRYPTION_KEY when set, else from
# SECRET_KEY. Changing the source key makes enrolled secrets unreadable: run
# `reset_mfa` for the user, who then re-enrolls at the next sign-in.
WPIA_MFA_ENCRYPTION_KEY = _env("WPIA_MFA_ENCRYPTION_KEY")
#: Lifetime of the `mfa_token` handed out by the password step.
WPIA_MFA_TOKEN_TTL_SECONDS = 300
#: Wrong codes are counted on `MfaDevice` (reset by a success): every N-th one
#: spends the `mfa_token`, the threshold locks the factor for
#: WPIA_MFA_LOCKOUT_SECONDS (`manage.py reset_mfa <user>` lifts it at once).
WPIA_MFA_MAX_FAILURES_PER_TOKEN = 3
WPIA_MFA_LOCKOUT_THRESHOLD = 10
WPIA_MFA_LOCKOUT_SECONDS = int(_env("WPIA_MFA_LOCKOUT_SECONDS", str(24 * 3600)))
WPIA_MFA_ISSUER = "WPIA"

if not DEBUG:
    SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    # HSTS is sent by nginx only (OPERATIONS.md §3.25).
    SECURE_HSTS_SECONDS = 0
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"
    X_FRAME_OPTIONS = "DENY"

LOG_LEVEL = _env("LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "wpia": {"format": "%(asctime)s %(levelname)-8s %(name)s: %(message)s"},
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "wpia"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "apps": {"handlers": ["console"], "level": LOG_LEVEL, "propagate": False},
    },
}

# Sentry (OPERATIONS.md §3.8): reports only in PROD, or with SENTRY_ENABLE for a
# deliberate local test, so a DSN in a dev `.env` cannot pollute production.
SENTRY_DSN = _env("SENTRY_DSN")
if SENTRY_DSN and (STATE == "PROD" or _env_bool("SENTRY_ENABLE", False)):
    from config.sentry import init_sentry

    init_sentry(
        dsn=SENTRY_DSN,
        environment=_env("SENTRY_ENVIRONMENT", STATE),
        release=_env("SENTRY_RELEASE") or RELEASE,
        traces_sample_rate=float(_env("SENTRY_TRACES_SAMPLE_RATE", "0")),
    )
