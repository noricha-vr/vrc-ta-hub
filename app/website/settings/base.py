"""Django コア設定.

INSTALLED_APPS / MIDDLEWARE / TEMPLATES / DATABASES / CACHES / I18N /
STATIC など、Django プロジェクトの骨格を定義する。BASE_DIR / SECRET_KEY / DEBUG /
TESTING もここで定義し、他の設定モジュールは `from .base import ...` で参照する。
LOGGING は logging_config に分離した。
"""
import logging
import os
import sys
from pathlib import Path

from website.constants import SITE_NAME

_settings_logger = logging.getLogger('django.settings')


def _mask(value: str | None, visible: int = 5) -> str:
    """設定値の先頭数文字のみ表示し、残りをマスクする"""
    if value is None:
        return '(unset)'
    if len(value) <= visible:
        return value
    return value[:visible] + '***'


def _split_csv_env(env_name: str) -> list[str]:
    """カンマ区切り環境変数を空要素なしで展開する"""
    value = os.environ.get(env_name, '')
    return [item.strip() for item in value.split(',') if item.strip()]


# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get('SECRET_KEY')

# Fernet 暗号化用の対称鍵 (community.encrypted_fields.EncryptedTextField で使用)。
# SECRET_KEY とは別管理にすることで鍵ローテーション容易性と二重防御を確保する。
# 生成: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
FERNET_KEY = os.environ.get('FERNET_KEY', '')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get('DEBUG') == 'True'

# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',
    'ta_hub',
    'community',
    'event',
    'analytics',
    'sitemap',
    'user_account',
    'event_calendar',
    'twitter',
    'news',
    'guide',
    'vket',
    'announcement',
    'django_bootstrap5',
    'api_v1',
    'django_filters',
    'rest_framework',
    'corsheaders',
    'drf_spectacular',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.discord',
]

SITE_ID = 1

REST_FRAMEWORK = {
    # Cloud RunがXFF末尾へ付与するclient/proxyの2要素だけを信頼する。
    # 左側にユーザーが追加した値をanon throttleの識別子へ使わせない。
    'NUM_PROXIES': 2,
    # DRF 既定の Basic 認証は使わない。メールアドレスとパスワードを照合する経路になり、ログイン画面の
    # ボット対策（Turnstile）とログイン失敗の回数制限（#594）を通らないため（#611）。
    # API キーは必要なビューで authentication_classes に明示する。
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle'
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '100/minute',
        'user': '100/minute'
    },
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    # エラーレスポンスに機械可読な code を必ず載せる（既存フィールドは維持し追加のみ）
    'EXCEPTION_HANDLER': 'api_v1.exception_handler.api_exception_handler',
}

SPECTACULAR_SETTINGS = {
    'TITLE': f'{SITE_NAME} API',
    'DESCRIPTION': (
        'VRChat の技術・学術系イベントの公開情報取得と、管理中の集会の発表登録・編集用 API です。\n\n'
        '[開発者ガイド](/api/guide/) · [API管理](/account/api-keys/) · '
        '[Swagger UI](/api/docs/) · [ReDoc](/api/redoc/) · [サイトへ戻る](/)\n\n'
        'レート制限: 100 リクエスト / 分。公開読み取り API に認証は不要です。\n\n'
        'Swagger UI の Authorize には API キーのみ入力します。認証情報は保存しません。'
        'ログイン中のブラウザでは Authorize 未設定でもセッション認証と自動付与される CSRF トークンで GET や書き込みが実データに対して通ります。'
        '誤操作に注意し、API キー単体の疎通確認はログアウト状態または curl で行ってください。'
        'Discord 未連携でログイン中の Try-it-out はリダイレクトされます。'
        'Discord を連携するか、ログアウト状態または curl で試してください。'
    ),
    'PREPROCESSING_HOOKS': [
        'drf_spectacular.hooks.preprocess_exclude_path_format',
        'api_v1.schemas.filter_public_api_endpoints',
    ],
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
    # 浮動 @latest は上流の ESM 化等でブラウザ描画が壊れるため安定版を固定する
    'SWAGGER_UI_DIST': 'https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2',
    'SWAGGER_UI_FAVICON_HREF': 'https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.18.2/favicon-32x32.png',
    'REDOC_DIST': 'https://cdn.jsdelivr.net/npm/redoc@2.5.1',
    'SWAGGER_UI_SETTINGS': {
        'deepLinking': True,
        'persistAuthorization': False,
        'displayOperationId': True,
    },
    'COMPONENT_SPLIT_REQUEST': True,
    'AUTHENTICATION_WHITELIST': [
        'api_v1.authentication.APIKeyAuthentication',
    ],
}

MIDDLEWARE = [
    # Cloud Run preview host は raw Host のまま下流へ流さない。
    'website.middleware.CanonicalCloudRunHostMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'user_account.middleware.DebugLoginSkipMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'allauth.account.middleware.AccountMiddleware',
    'user_account.middleware.DiscordAuthRequiredMiddleware',
    'api_v1.middleware.APIRequestLogMiddleware',
]

ROOT_URLCONF = 'website.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'ta_hub' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'builtins': ['website.templatetags.site_name'],
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'community.context_processors.active_community',
            ],
        },
    },
]

WSGI_APPLICATION = 'website.wsgi.application'

# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.mysql',
        'NAME': os.environ.get('DB_NAME'),
        'USER': os.environ.get('DB_USER'),
        'PASSWORD': os.environ.get('DB_PASSWORD'),
        'HOST': os.environ.get('DB_HOST'),
        # ログイン中のページは毎回 DB を引くので、接続をリクエストごとに張り直さず使い回す。
        # 接続は uwsgi のスレッドごとに 1 本で、ワーカーの作り直し（uwsgi.ini の max-requests 等）で閉じる。
        # DB_CONN_MAX_AGE=0 で従来どおり毎回閉じる動きに戻せる。
        # wait_timeout は短くしない（外部 API を長く待つバッチが同じ接続を使い続けるため）
        # 接続を張り直すコストが大きいので長めに使い回す。ただし外向き接続のアイドル切断より短くしておく。
        'CONN_MAX_AGE': int(os.environ.get('DB_CONN_MAX_AGE', '540')),
        'CONN_HEALTH_CHECKS': True,
        'OPTIONS': {
            'charset': 'utf8mb4',
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
        },
    },
}

TESTING = os.environ.get('TESTING', '').strip().lower() in {'1', 'true', 'yes', 'on'}

if 'test' in sys.argv or TESTING:
    DATABASES['default'] = {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
    # PBKDF2 デフォルトは 600k iterations あり、create_user / client.login が多いテストで支配的になる
    PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

    # テスト環境で FERNET_KEY が未設定の場合は起動時に動的生成する。
    # CI (.github/workflows/ci.yml) や新規開発者の `manage.py test` でも
    # community.encrypted_fields を呼ぶテストが落ちないようにする防御層。
    # 本番では環境変数 FERNET_KEY が必須で、TESTING=1 にはならないため安全。
    # 固定鍵を埋め込むと secret スキャナの誤検知になるため都度生成する
    # (テスト間で値が変わるが、暗号化テストは override_settings で明示鍵を使う)。
    if not FERNET_KEY:
        from cryptography.fernet import Fernet as _Fernet
        FERNET_KEY = _Fernet.generate_key().decode()

    # ローカルの `manage.py test` も既定で外向き通信を遮断する。
    # モック漏れがあると .env.local の実 DISCORD_WEBHOOK_URL などへ本物のリクエストが飛び、
    # 管理者に偽の通知が届く事故が起きるため（Issue #547）。
    # live_smoke タグのテストを実サービス相手に流す時だけ ALLOW_EXTERNAL_TEST_NETWORK=1 で解除する。
    if os.environ.get('ALLOW_EXTERNAL_TEST_NETWORK', '').strip().lower() not in {'1', 'true', 'yes', 'on'}:
        TEST_RUNNER = 'website.tests.offline_runner.OfflineNetworkDiscoverRunner'

_settings_logger.info('DB_NAME: %s', _mask(DATABASES['default']['NAME']))

# Cache settings
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'unique-snowflake',
    }
}

# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

FILE_UPLOAD_MAX_MEMORY_SIZE = 30 * 1024 * 1024  # 30MB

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
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = 'ja-jp'

TIME_ZONE = 'Asia/Tokyo'

USE_I18N = True

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/

STATIC_URL = 'static/'

# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
STATIC_ROOT = os.path.join(BASE_DIR, 'static')  # ローカルに静的ファイルを収集するディレクトリ

# Django 6.0 で forms.URLField のデフォルトスキームが 'http' → 'https' になる挙動を先取り
# models.URLField から自動生成される formfield 全てに適用するため transitional setting を使う
FORMS_URLFIELD_ASSUME_HTTPS = True

LOGIN_URL = '/account/login/'
LOGIN_REDIRECT_URL = '/event/my_list/'

# --- Sentry エラートラッキング (本番のみ) -----------------------------------
# SENTRY_DSN が空、TESTING、DEBUG の場合は初期化しない。
# silent exception (logger.exception で吸われる例外) を ERROR イベントとして
# Sentry に転送し、本番での「黙って失敗する」状況を可視化する。
SENTRY_DSN = os.environ.get('SENTRY_DSN', '')


# Sentry の既定の除去対象（password など）に含まれない、ログインフォームの送信値。
# DjangoIntegration が POST 本文を event['request']['data'] に載せるため、送る前に伏せる（#611）。
_SENTRY_SCRUBBED_REQUEST_FIELDS = frozenset({'cf-turnstile-response', 'username'})
_SENTRY_FILTERED_VALUE = '[Filtered]'


def _scrub_sentry_value(value):
    """入れ子の dict / list をたどって対象の項目を伏せる。対象の名前を含む文字列（生の本文）は丸ごと伏せる."""
    if isinstance(value, dict):
        return {
            key: _SENTRY_FILTERED_VALUE if key in _SENTRY_SCRUBBED_REQUEST_FIELDS else _scrub_sentry_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub_sentry_value(item) for item in value]
    if isinstance(value, str) and any(field in value for field in _SENTRY_SCRUBBED_REQUEST_FIELDS):
        return _SENTRY_FILTERED_VALUE
    return value


def _scrub_sentry_request_data(event):
    """event の POST 本文から、ボット対策のトークンとログイン ID を伏せて返す."""
    request = event.get('request')
    if isinstance(request, dict) and 'data' in request:
        request['data'] = _scrub_sentry_value(request['data'])
    return event


def _sentry_before_send(event, hint):  # pragma: no cover - 本番のみ呼ばれる
    """Sentry 送信前フィルタ.

    LoggingIntegration は ERROR 以上のログを全て event 化するため、生成 JSON や
    外部 API レスポンス body 等が混ざる既存 ERROR ログまで Sentry に流入する。
    まず Django の unhandled exception (logger 名 `django.*`) は無条件で通し、
    アプリ層の logger.error/exception は logentry に `is_silent=True` がある場合
    と `silent_failure` イベントのみ通す。それ以外は drop。
    """
    logger_name = event.get('logger') or ''
    if logger_name.startswith('django'):
        return _scrub_sentry_request_data(event)

    logentry = event.get('logentry') or {}
    message = logentry.get('message') or event.get('message') or ''
    if message == 'silent_failure':
        return _scrub_sentry_request_data(event)

    # `extra` 経由でセットした構造化フィールドを参照する。
    # sentry_sdk は LogRecord.is_silent を event['extra'] に伝搬する。
    extra = event.get('extra') or {}
    if extra.get('is_silent') is True:
        return _scrub_sentry_request_data(event)

    # 不明な ERROR ログはドロップ (PII / 生成物リーク防止)
    return None


# Secret Manager に placeholder 値 (例: "placeholder-update-later") を一時的に登録した
# 期間でも起動失敗しないよう、URL scheme (http/https) で始まる値のみ Sentry 初期化対象とする。
# 不正な DSN だと sentry_sdk.init が起動時に BadDsn を投げてアプリ全体が落ちる。
_sentry_dsn_is_valid = SENTRY_DSN.startswith(('http://', 'https://'))
if _sentry_dsn_is_valid and not TESTING and not DEBUG:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            DjangoIntegration(),
            # INFO 以上を breadcrumb として収集し、ERROR 以上をイベント送信する。
            # before_send で silent_failure / Django 例外のみ通すフィルタを掛ける。
            LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
        ],
        send_default_pii=False,  # ユーザー情報 (IP / Cookie 等) は送らない
        traces_sample_rate=0.0,  # APM は無効。エラートラッキングのみ使う
        environment=os.environ.get('SENTRY_ENVIRONMENT', 'production'),
        before_send=_sentry_before_send,
    )
    _settings_logger.info('Sentry initialized')
