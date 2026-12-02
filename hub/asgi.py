"""ASGI entrypoint for production servers (`uvicorn hub.asgi:app`)."""

import os

from .config import HubSettings

_settings = HubSettings()
os.environ.setdefault("CONFIG_STORAGE__MEDIA_PATH", str(_settings.resolved_media_path))
os.environ.setdefault("CONFIG_STORAGE__PATH", str(_settings.resolved_lmdb_path))

from .main import create_hub_app  # noqa: E402

app = create_hub_app(settings=_settings, configure_logs=True)
