from os import environ
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
SECRET_KEY = environ.get("DJANGO_SECRET_KEY", "local-tender-workspace-demo-only")
DEBUG = environ.get("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", "testserver"]
ROOT_URLCONF = "procurement.urls"
INSTALLED_APPS = ["django.contrib.staticfiles", "procurement"]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]
CSRF_FAILURE_VIEW = "procurement.views.csrf_failure"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
}]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": environ.get("POSTGRES_DB", "tender"),
    "USER": environ.get("POSTGRES_USER", "tender"),
    "PASSWORD": environ.get("POSTGRES_PASSWORD", ""),
    "HOST": environ.get("POSTGRES_HOST", "127.0.0.1"),
    "PORT": environ.get("POSTGRES_PORT", "5432"),
}}
LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/London"
USE_TZ = True
STATIC_URL = "/static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
