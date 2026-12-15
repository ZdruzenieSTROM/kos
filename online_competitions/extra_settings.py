"""Load optional YAML overrides for a production deployment."""

from os import environ
from pathlib import Path

import yaml
from django.core.exceptions import ImproperlyConfigured


def load_extra_settings():
    """Return the settings to apply after the defaults."""
    config_path = environ.get("DJANGO_EXTRA_CONFIG_FILE")
    if config_path is None:
        return {}

    try:
        with Path(config_path).open(encoding="utf-8") as config_file:
            return yaml.safe_load(config_file)
    except Exception as error:
        raise ImproperlyConfigured(
            f"Cannot load production config at {config_path}."
        ) from error
