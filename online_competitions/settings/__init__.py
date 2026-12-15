"""Settings for local development and deployments managed by strom-infra."""

import os
from copy import deepcopy

from django.core.exceptions import ImproperlyConfigured

from ..extra_settings import load_extra_settings
from .test_settings import *  # noqa: F403
from .test_settings import INSTALLED_APPS, LOGGING

INSTALLED_APPS = [*INSTALLED_APPS, "dockerflow.django"]
TIME_ZONE = "Europe/Bratislava"
SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY", "django-insecure-strom-local-development-only"
)

if "DJANGO_EXTRA_CONFIG_FILE" in os.environ:
    if not os.environ.get("DJANGO_SECRET_KEY", "").strip():
        raise ImproperlyConfigured("DJANGO_SECRET_KEY is required for deployment.")

    # Docker captures the deployed game log from the console.
    LOGGING = deepcopy(LOGGING)
    LOGGING["loggers"]["game"]["handlers"] = ["console"]
    del LOGGING["handlers"]["file"]

globals().update(load_extra_settings())
