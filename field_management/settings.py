"""
Django settings for field_management project.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load .env file so all environment variables are available
load_dotenv()

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY', 'dev-only-insecure-key-change-in-production')

# ESS e-Utendaji — kitufe cha Fernet kwa password za ESS (hiari; kikosekanapo
# tunatumia key inayotokana na SECRET_KEY). Tengeneza kwa:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
ESS_ENC_KEY = os.environ.get('ESS_ENC_KEY', '')

# SECURITY WARNING: don't run with debug turned on in production
DEBUG = os.environ.get('DJANGO_DEBUG', 'False').lower() == 'true'

# ALLOWED_HOSTS for Railway
ALLOWED_HOSTS = [
    'localhost',
    '127.0.0.1',
    '.railway.app',
    '.up.railway.app',
    'tlm.up.railway.app',
    'home-haji-downloads-fieldmanagementdockerysy-production.up.railway.app',
    'internshipmanagementsystem.online',
    'www.internshipmanagementsystem.online',
    'studentschoolresultsystem.online',
    'www.studentschoolresultsystem.online',
]

CSRF_TRUSTED_ORIGINS = [
    'https://*.railway.app',
    'https://*.up.railway.app',
    'https://tlm.up.railway.app',
    'https://home-haji-downloads-fieldmanagementdockerysy-production.up.railway.app',
    'https://internshipmanagementsystem.online',
    'https://www.internshipmanagementsystem.online',
    'https://studentschoolresultsystem.online',
    'https://www.studentschoolresultsystem.online',
    'http://localhost',
    'http://localhost:8000',
    'http://127.0.0.1',
    'http://127.0.0.1:8000',
]

# SSL/HTTPS settings
# Railway handles SSL termination — tell Django to trust X-Forwarded-Proto header
SECURE_SSL_REDIRECT = False
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_HSTS_SECONDS = 31536000  # 1 year
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True

# Sessions — use db backend (simpler, avoids per-worker cache sync issues on Railway)
SESSION_ENGINE = 'django.contrib.sessions.backends.db'
SESSION_COOKIE_SECURE = not DEBUG
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'
SESSION_COOKIE_AGE = 60 * 60 * 8
SESSION_EXPIRE_AT_BROWSER_CLOSE = True

# CSRF cookie security
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_HTTPONLY = False
CSRF_COOKIE_SAMESITE = 'Lax'

# Click-jacking protection — zuia ukurasa kuwekwa kwenye iframe ya tovuti nyingine
X_FRAME_OPTIONS = 'SAMEORIGIN'

# Browser security headers
SECURE_CONTENT_TYPE_NOSNIFF = True     # Zuia browser kubadilisha aina ya faili
SECURE_BROWSER_XSS_FILTER = True       # XSS filter kwenye browser za zamani

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.gis',
    'field_app',
    'transfer_app',
    'django_celery_results',
    'results',
    'rest_framework',
    'django_filters',
    'import_export',
    'widget_tweaks',
    'elearning',
    'curriculum',
    'ess_tracker',
    'info_forms',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'field_management.middleware.ResultsDomainRedirectMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.middleware.gzip.GZipMiddleware',          # Compress responses - punguza bandwidth 70%
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'field_app.middleware.NoCacheAuthMiddleware',
]

ROOT_URLCONF = 'field_management.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [
            os.path.join(BASE_DIR, 'templates'),
            os.path.join(BASE_DIR, 'field_app/templates/field_app'),
        ],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.template.context_processors.media',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'field_app.context_processors.language',
                'results.context_processors.branding',
                'curriculum.context_processors.branding',
            ],
        },
    },
]

WSGI_APPLICATION = 'field_management.wsgi.application'

# Database - Tumia DATABASE_URL kutoka Railway
import dj_database_url

DATABASES = {
    'default': dj_database_url.config(
        default=os.environ.get('DATABASE_URL', 'sqlite:///db.sqlite3'),
        conn_max_age=600,
        conn_health_checks=True,
    ),
    'transfer': dj_database_url.config(
        env='TRANSFER_DATABASE_URL',
        default='sqlite:///transfer_db.sqlite3',
        conn_max_age=600,
        conn_health_checks=True,
    ),
    'results': dj_database_url.config(
        env='RESULTS_DATABASE_URL',
        default='sqlite:///results_db.sqlite3',
        conn_max_age=600,
        conn_health_checks=True,
    ),
}

DATABASE_ROUTERS = ['transfer_app.router.TransferRouter', 'results.router.ResultsRouter']

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATIC_ROOT = os.path.join(BASE_DIR, 'staticfiles')
STATICFILES_DIRS = [
    os.path.join(BASE_DIR, 'field_app/static'),
]

# WhiteNoise compression + content-hashed filenames (cache-busting).
# NOTE: Django 4.2+ ignores the legacy STATICFILES_STORAGE string unless
# STORAGES is also set — without this dict, static files were served
# under their plain names with no hash, so browsers cached them for a
# year (WhiteNoise/edge immutable caching) and never picked up new JS/CSS
# after a deploy.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage',
    },
}

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom user model
AUTH_USER_MODEL = 'field_app.CustomUser'

# Authentication backends
AUTHENTICATION_BACKENDS = [
    'field_app.backends.EmailBackend',
    'django.contrib.auth.backends.ModelBackend',
    'results.backends.ResultsAuthBackend',
]

# Login URLs
LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'dashboard'
LOGOUT_REDIRECT_URL = 'login'

# Email configuration - Tumia environment variables
EMAIL_HOST_USER = (
    os.environ.get('EMAIL_HOST_USER') or
    os.environ.get('DJANGO_HOST_USER') or
    'huseinhaj09@gmail.com'
)
EMAIL_HOST_PASSWORD = (
    os.environ.get('EMAIL_HOST_PASSWORD') or
    os.environ.get('DJANGO_HOST_PASSWORD') or
    ''
)

if EMAIL_HOST_PASSWORD:
    EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
    EMAIL_HOST = 'smtp.gmail.com'
    EMAIL_PORT = 587
    EMAIL_USE_TLS = True
    EMAIL_USE_SSL = False
else:
    EMAIL_BACKEND = 'django.core.mail.backends.console.EmailBackend'

DEFAULT_FROM_EMAIL = f'IMS System <{EMAIL_HOST_USER}>'
SERVER_EMAIL = EMAIL_HOST_USER
EMAIL_TIMEOUT = 15

# Gmail API (OAuth2) — used instead of SMTP on Railway
GMAIL_CLIENT_ID = os.environ.get('GMAIL_CLIENT_ID', '')
GMAIL_CLIENT_SECRET = os.environ.get('GMAIL_CLIENT_SECRET', '')
GMAIL_REFRESH_TOKEN = os.environ.get('GMAIL_REFRESH_TOKEN', '')

# ClickPesa (results app billing) — set once a merchant account is approved.
# Left blank on purpose: results/services/clickpesa_service.py refuses to
# call the API without these rather than pretending a payment went through.
CLICKPESA_CLIENT_ID = os.environ.get('CLICKPESA_CLIENT_ID', '')
CLICKPESA_API_KEY = os.environ.get('CLICKPESA_API_KEY', '')

# GDAL Configuration for GeoDjango
# NOTE: Debian haiwa na 'libgdal.so' (si 'libgdal.so.36') — hapa tunatafuta
# version inayofaa ikiwa default. Bila hii, kila `manage.py` inayopewa
# `docker compose exec` hufaulu kwa "libgdal.so: cannot open shared object file".
def _detect_native_lib(env_var, fallback_name, search_dirs=(
        '/usr/lib/x86_64-linux-gnu', '/usr/lib', '/usr/local/lib')):
    """Ruta ya native library: env var kama kipaumbele, kisha fallback, kisha glob."""
    import glob as _glob

    def _version_key(path):
        ver = os.path.basename(path)[len(fallback_name) + 1:]
        return [int(p) if p.isdigit() else 0 for p in ver.split('.')]

    env_value = os.environ.get(env_var)
    if env_value and os.path.exists(env_value):
        return env_value
    for d in search_dirs:
        plain = os.path.join(d, fallback_name)
        if os.path.exists(plain):
            return plain
        matches = _glob.glob(os.path.join(d, fallback_name + '.*'))
        if matches:
            return max(matches, key=_version_key)
    return fallback_name


GDAL_LIBRARY_PATH = _detect_native_lib('GDAL_LIBRARY_PATH', 'libgdal.so')
GEOS_LIBRARY_PATH = _detect_native_lib('GEOS_LIBRARY_PATH', 'libgeos_c.so')

# Cache configuration - Redis (Railway/production) au LocMem (development)
_REDIS_URL = os.environ.get('REDIS_URL') or os.environ.get('REDISCLOUD_URL')
if _REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': _REDIS_URL,
            'TIMEOUT': 300,
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'CONNECTION_POOL_KWARGS': {'max_connections': 20},
                'COMPRESSOR': 'django_redis.compressors.zlib.ZlibCompressor',
                'IGNORE_EXCEPTIONS': True,  # Mfumo uendelee hata Redis ikishindwa
            },
            'KEY_PREFIX': 'ims',
        }
    }
    # Session kwenye Redis - haraka zaidi kuliko database
    SESSION_ENGINE = 'django.contrib.sessions.backends.cache'
    SESSION_CACHE_ALIAS = 'default'
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'ims-cache',
            'TIMEOUT': 300,
            'OPTIONS': {'MAX_ENTRIES': 2000},
        }
    }

# Internal IPs for debugging
INTERNAL_IPS = ['127.0.0.1']

# Media files (User uploaded content)
MEDIA_URL = '/media/'
MEDIA_ROOT = os.path.join(BASE_DIR, 'media')

# =========================
# CELERY CONFIGURATION
# =========================
CELERY_BROKER_URL = os.environ.get('REDIS_URL', 'redis://redis:6379/1')
CELERY_RESULT_BACKEND = 'django-db'
CELERY_CACHE_BACKEND = 'django-cache'
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = 'Africa/Dar_es_Salaam'
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 300  # 5 minutes max per task
CELERY_WORKER_PREFETCH_MULTIPLIER = 1  # fair scheduling for long tasks

# ESS (browser/Playwright) tasks kwenye foleni yao ili kusudiwa workers
# maalum (Procfile: worker_fill) — zisizuie emails/default, na ziweze
# kupandishwa wingi kwa hiyo foleni pekee.
CELERY_TASK_ROUTES = {
    'ess_tracker.tasks.run_ess_fill': {'queue': 'essfill'},
    'ess_tracker.tasks.run_ess_sync': {'queue': 'essfill'},
    'ess_tracker.tasks.run_ess_push': {'queue': 'essfill'},
}
# Kiwango cha juu cha kushtua ESS kwa kila worker (epuka kuzidi/ku-ban).
ESS_FILL_RATE_LIMIT = os.environ.get('ESS_FILL_RATE_LIMIT', '30/m')
CELERY_TASK_ANNOTATIONS = {
    'ess_tracker.tasks.run_ess_fill': {'rate_limit': ESS_FILL_RATE_LIMIT},
    'ess_tracker.tasks.run_ess_sync': {'rate_limit': ESS_FILL_RATE_LIMIT},
    'ess_tracker.tasks.run_ess_push': {'rate_limit': ESS_FILL_RATE_LIMIT},
}
# Lock ya mwalimu (sekunde). Lazima iwe > time_limit ya task (600s) ili lock
# isifunguke kabla ya kazi kuisha; pia ikianguka, hujifuta yenyewe.
ESS_PROFILE_LOCK_SECONDS = int(os.environ.get('ESS_PROFILE_LOCK_SECONDS', '900'))

# Run ya ESS ('running') inayozidi sekunde hizi huchukuliwa kama iliyokwama
# (stale) na hufungwa kama 'error' kiotomatiki ili isizuie kujaza mpya.
# Lazima iwe > time_limit ya run_ess_fill (600s).
ESS_RUN_STALE_SECONDS = int(os.environ.get('ESS_RUN_STALE_SECONDS', '1800'))
# ── Web Push (VAPID) kwa arifa za walimu ──
# Tengeneza keys kwa: python manage.py gen_vapid_keys
# Weka VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY kwenye env ya production.
VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '')
VAPID_PRIVATE_KEY = os.environ.get('VAPID_PRIVATE_KEY', '')
VAPID_ADMIN_EMAIL = os.environ.get('VAPID_ADMIN_EMAIL', 'support@example.com')

# Beat schedule: refresh HESLB knowledge every Monday at 06:00 EAT;
# every day 06:30 EAT try auto-fill due ESS profiles (calendar-aware).
#
# MUHIMU — queue: "default": web/worker hupokea `--queues=default,emails`
# (Procfile/docker-compose). Jina la foleni ya kawaida ya Celery ni "celery",
# hivyo task ya beat bila `options={"queue": "default"}` huenda kwenye foleni
# "celery" ambayo HAKUNA worker anayeisikiliza — hukaa brokerni milele.
# (Angalia maelezo kama haya kwenye results/marks_entry.py.)
from celery.schedules import crontab  # noqa: E402

_QUEUE = {"queue": "default"}

CELERY_BEAT_SCHEDULE = {
    "refresh-heslb-knowledge-weekly": {
        "task": "heslb_knowledge.refresh",
        "schedule": 604800,  # 7 days in seconds
        "options": {"expires": 3600, **_QUEUE},
    },
    "ess-auto-fill-daily": {
        # Kila siku 06:30 EAT (kabla ya arifa za 07:00). Crontab — si
        # interval — ili kuendana na beat scheduler isiyo na hifadhi
        # (ephemeral), kwamba kuanzishwa upya hakukanushi saa.
        "task": "ess_tracker.tasks.auto_fill_due",
        "schedule": crontab(hour=6, minute=30),
        "options": {"expires": 1800, **_QUEUE},
    },
    "ess-auto-sync-weekly": {
        # Jumapili 05:45 EAT: sawazisha majina ya ESS kwa walimu ambao
        # hawatumii app (mf. walimu mpya wa ESS-native). Sync ndio
        # inayojipanga mode/target/dirisha (adopt.provision_profile).
        "task": "ess_tracker.tasks.auto_sync_due",
        "schedule": crontab(day_of_week='1', hour=5, minute=45),
        "options": {"expires": 1800, **_QUEUE},
    },
    "ess-approve-daily": {
        # Kila siku 22:00 EAT (saa 10 jioni, baada ya saa za kazi): mkuu/
        # kiongozi aidhinishe (verify) maendeleo SUBMITTED ya walimu. Ndani ya
        # kipindi (`auto_lease_until`) hufanyika KILA SIKU; kipindi kikichisha
        # mfumo husimama hadi mkuu aweke upya. Hulinganisha na
        # "ess-auto-fill-daily".
        "task": "ess_tracker.tasks.approve_due",
        "schedule": crontab(hour=22, minute=0),
        "options": {"expires": 1800, **_QUEUE},
    },
    "ess-notify-due": {
        # Jumatatu–Ijumaa 07:00 EAT: kumbusha walimu kujaza.
        "task": "ess_tracker.tasks.notify_fill_due",
        "schedule": crontab(hour=7, minute=0, day_of_week='1-5'),
        "options": {"expires": 3600, **_QUEUE},
    },
    "ess-notify-calendar": {
        # Kila siku 07:15 EAT: alert kwa walio nyuma ya asilimia ya kalenda.
        "task": "ess_tracker.tasks.notify_calendar_targets",
        "schedule": crontab(hour=7, minute=15),
        "options": {"expires": 3600, **_QUEUE},
    },
}

# =========================
# SCHOOL RESULTS — SPEECH RECOGNITION
# =========================
SPEECH_RECOGNITION_MODEL_SIZE         = os.environ.get("SPEECH_RECOGNITION_MODEL_SIZE", "small")
SPEECH_RECOGNITION_SWAHILI_MODEL_SIZE = os.environ.get("SPEECH_RECOGNITION_SWAHILI_MODEL_SIZE", "small")
SPEECH_RECOGNITION_DEVICE             = os.environ.get("SPEECH_RECOGNITION_DEVICE", "cpu")
SPEECH_RECOGNITION_COMPUTE_TYPE       = os.environ.get("SPEECH_RECOGNITION_COMPUTE_TYPE", "int8")
SPEECH_RECOGNITION_VAD_ENABLED        = os.environ.get("SPEECH_RECOGNITION_VAD_ENABLED", "true")
SPEECH_RECOGNITION_SW_BEAM_SIZE       = os.environ.get("SPEECH_RECOGNITION_SW_BEAM_SIZE", "5")
SPEECH_RECOGNITION_SW_BEST_OF         = os.environ.get("SPEECH_RECOGNITION_SW_BEST_OF", "5")

# =========================
# REST FRAMEWORK
# =========================
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
}

# ── Logging Configuration ──
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
        'simple': {
            'format': '[{levelname}] {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'level': 'DEBUG',
            'class': 'logging.StreamHandler',
            'formatter': 'simple',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'WARNING',
    },
    'loggers': {
        'curriculum': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
        'field_app': {
            'handlers': ['console'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
