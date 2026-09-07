"""Internationalisation (i18n) helper for btrfs-remote-backup."""

from __future__ import annotations

import gettext
from pathlib import Path

DEFAULT_LOCALEDIR = Path("/usr/share/locale")

_translation: gettext.NullTranslations | gettext.GNUTranslations = (
    gettext.NullTranslations()
)


def setup_i18n(
    domain: str = "btrfs-remote-backup", localedir: Path | str | None = None
) -> None:
    global _translation
    localedir = str(localedir or DEFAULT_LOCALEDIR)
    try:
        _translation = gettext.translation(domain, localedir=localedir, fallback=True)
    except Exception:  # noqa: BLE001
        _translation = gettext.NullTranslations()


def _(message: str) -> str:
    return _translation.gettext(message)
