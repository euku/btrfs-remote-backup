"""Read the root-owned configuration from the GUI.

``/etc/btrfs-remote-backup/config.toml`` is ``0640 root:root``, so a GUI
running as the desktop user usually cannot open it.  Falling back to default
values in that case is dangerous: the next "Save" would overwrite the real
configuration with them.  This module therefore tries a direct read first
(root, or a deliberately readable file) and then asks the daemon, which reads
the file as root.  When neither works it raises instead of guessing.
"""

from __future__ import annotations

import logging
import tomllib
from pathlib import Path
from typing import Any

from ..config import DEFAULT_CONFIG_PATH, Config, parse_config
from ..errors import ConfigError
from ..i18n import Translatable, localized

log = logging.getLogger(__name__)


class ConfigUnavailable(Exception):
    """The configuration exists (or may exist) but could not be read."""


async def read_config_text(client: Any | None, path: Path | None = None) -> str:
    """Return the TOML text of ``path``.

    Raises :class:`FileNotFoundError` when the file does not exist and
    :class:`ConfigUnavailable` when it could not be read by any means.
    """
    path = Path(path or DEFAULT_CONFIG_PATH)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except PermissionError as exc:
        direct_error: Exception = exc
    except OSError as exc:
        direct_error = exc

    # The daemon only knows its own configuration file.
    if client is not None and path == DEFAULT_CONFIG_PATH:
        try:
            if not client.connected:
                await client.connect()
            text = await client.get_config_file()
        except Exception as exc:  # noqa: BLE001 - reported below
            log.warning("could not read %s through the backup service: %s", path, exc)
            raise ConfigUnavailable(
                Translatable(
                    "Cannot read {path}: {error}.\n"
                    "The backup service could not provide it either: {service_error}",
                    path=path,
                    error=direct_error,
                    service_error=exc,
                )
            ) from exc
        if text:
            return text
        raise FileNotFoundError(str(path))
    raise ConfigUnavailable(
        Translatable("Cannot read {path}: {error}", path=path, error=direct_error)
    )


def parse_config_text(text: str, path: Path | None = None) -> Config:
    """Parse TOML text into a validated :class:`Config`."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            Translatable(
                "{path}: invalid TOML: {error}", path=path or DEFAULT_CONFIG_PATH, error=exc
            )
        ) from exc
    return parse_config(data)


async def load_current_config(client: Any | None, path: Path | None = None) -> Config:
    """Read and validate the configuration (see :func:`read_config_text`)."""
    return parse_config_text(await read_config_text(client, path), path)


async def load_config_for_update(
    client: Any | None, path: Path | None = None
) -> tuple[Config | None, str]:
    """``(config, problem)`` for code that rewrites part of the configuration.

    ``problem`` is "" when the file was read (or does not exist yet, which
    loses nothing).  Otherwise it explains why the current values are
    unknown, so the caller can ask before replacing the whole file.
    """
    try:
        return await load_current_config(client, path), ""
    except FileNotFoundError:
        return None, ""
    except Exception as exc:  # noqa: BLE001 - unreadable or invalid
        return None, localized(exc)
