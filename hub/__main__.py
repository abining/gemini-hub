"""Module entrypoint (`python -m hub`)."""

import os

import uvicorn

from .config import HubSettings

_settings = HubSettings()
os.environ.setdefault("CONFIG_STORAGE__MEDIA_PATH", str(_settings.resolved_media_path))
os.environ.setdefault("CONFIG_STORAGE__PATH", str(_settings.resolved_lmdb_path))

from .main import create_hub_app  # noqa: E402


def main() -> None:
    app = create_hub_app(settings=_settings, configure_logs=True)
    uvicorn.run(
        app,
        host=_settings.host,
        port=_settings.port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
