"""Internationalisation (i18n) helper for btrfs-remote-backup.

The user picks the interface language in ``config.toml`` (``language =
"auto" | "en" | "de"``).  ``auto`` follows the process locale: German when the
locale environment asks for German, English otherwise.  Every component calls
:func:`setup_i18n` with that setting before producing output.

Only user-facing output is translated.  Log records and the audit trail stay
English so that journal entries can be searched and compared regardless of who
ran the command; never pass a ``_()`` result to a logger.
"""

from __future__ import annotations

import gettext
import logging
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

log = logging.getLogger(__name__)

DOMAIN = "btrfs-remote-backup"
DEFAULT_LOCALEDIR = Path("/usr/share/locale")

#: Values accepted by the ``language`` configuration key.
LANGUAGE_CHOICES = ("auto", "en", "de")
#: Languages that have a catalogue (English is the source language).
SUPPORTED_LANGUAGES = ("en", "de")
#: Language names are shown in their own language, so a user can find their
#: language even when the interface currently speaks another one.
LANGUAGE_NAMES = {"en": "English", "de": "Deutsch"}

_translation: gettext.NullTranslations | gettext.GNUTranslations = (
    gettext.NullTranslations()
)
_language = "en"
_setting = "auto"


def resolve_language(setting: str | None, environ: Mapping[str, str] | None = None) -> str:
    """The concrete language (``en``/``de``) for a ``language`` setting.

    ``auto`` (or an unknown value) follows gettext's lookup order: the first
    non-empty of ``LANGUAGE``, ``LC_ALL``, ``LC_MESSAGES`` and ``LANG`` decides.
    ``LANGUAGE`` may hold a priority list (``de:en``); its first entry wins.
    """
    if setting in SUPPORTED_LANGUAGES:
        return setting
    env = os.environ if environ is None else environ
    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        value = env.get(name, "")
        if not value:
            continue
        first = value.split(":")[0].strip().lower()
        if first in ("c", "posix") or not first:
            return "en"
        return "de" if first.split("_")[0].split(".")[0] == "de" else "en"
    return "en"


def candidate_localedirs() -> list[Path]:
    """Where an installed catalogue may live, most specific first.

    ``install.sh`` and the packages install under ``$PREFIX/share/locale``;
    a pip install puts it below ``sys.prefix``.  Running from a source
    checkout falls back to the compiled catalogue in ``po/``.
    """
    dirs = [
        Path(sys.prefix) / "share" / "locale",
        Path("/usr/local/share/locale"),
        DEFAULT_LOCALEDIR,
        Path(__file__).resolve().parents[2] / "po",
    ]
    unique: list[Path] = []
    for directory in dirs:
        if directory not in unique:
            unique.append(directory)
    return unique


def find_localedir(language: str) -> Path | None:
    for directory in candidate_localedirs():
        if (directory / language / "LC_MESSAGES" / f"{DOMAIN}.mo").is_file():
            return directory
    return None


def setup_i18n(
    language: str | None = "auto",
    localedir: Path | str | None = None,
    domain: str = DOMAIN,
) -> str:
    """Load the catalogue for ``language``; returns the language now in use.

    Never raises: a missing or broken catalogue means English output.
    """
    global _translation, _language, _setting
    resolved = resolve_language(language)
    _language = resolved
    _setting = language if language in LANGUAGE_CHOICES else "auto"
    if resolved == "en":
        _translation = gettext.NullTranslations()
        return resolved
    directory = Path(localedir) if localedir else find_localedir(resolved)
    if directory is None:
        log.debug("no %s catalogue installed for %r", domain, resolved)
        _translation = gettext.NullTranslations()
        return resolved
    try:
        _translation = gettext.translation(
            domain, localedir=str(directory), languages=[resolved], fallback=True
        )
    except Exception as exc:  # noqa: BLE001 - output falls back to English
        log.warning("cannot load translations for %s: %s", domain, exc)
        _translation = gettext.NullTranslations()
    return resolved


def current_language() -> str:
    """The language output is produced in (``en`` or ``de``)."""
    return _language


def current_setting() -> str:
    """The ``language`` setting last passed to :func:`setup_i18n` (may be ``auto``)."""
    return _setting


def _(message: str) -> str:
    return _translation.gettext(message)


def N_(message: str) -> str:
    """Mark ``message`` for extraction without translating it yet.

    For module-level constants: translate them with ``_()`` where they are
    shown, after :func:`setup_i18n` has run.
    """
    return message


class Translatable(str):
    """English text that remembers how to translate itself.

    Error messages are logged and stored in the run history, which stay
    English, but are also shown to the user.  An exception raised with a
    ``Translatable`` is English through ``str()``; :func:`localized` gives the
    text in the interface language.  The message is formatted with
    ``str.format`` named fields, e.g. ``Translatable("no such source: {name}",
    name=name)``.
    """

    msgid: str
    params: dict[str, object]

    def __new__(cls, msgid: str, **params: object) -> Translatable:
        obj = super().__new__(cls, msgid.format(**params) if params else msgid)
        obj.msgid = msgid
        obj.params = params
        return obj

    def localized(self) -> str:
        if not self.msgid:  # gettext("") would return the catalogue header
            return ""
        text = _(self.msgid)
        if not self.params:
            return text
        params = {key: localized(value) for key, value in self.params.items()}
        try:
            return text.format(**params)
        except (KeyError, IndexError, ValueError):  # a broken translation
            return str(self)


def join_translatable(parts: Iterable[object], separator: str = "\n") -> Translatable:
    """Join ``parts`` like ``separator.join``, keeping each part translatable."""
    fields = {f"part{index}": part for index, part in enumerate(parts)}
    escaped = separator.replace("{", "{{").replace("}", "}}")
    return Translatable(escaped.join(f"{{{name}}}" for name in fields), **fields)


def localized(value: object) -> str:
    """``value`` as text in the interface language.

    Understands :class:`Translatable` strings and exceptions raised with one;
    anything else is ``str(value)``.
    """
    if isinstance(value, Translatable):
        return value.localized()
    if isinstance(value, BaseException) and len(value.args) == 1:
        arg = value.args[0]
        if isinstance(arg, Translatable):
            return arg.localized()
    return str(value)


def language_from_config_text(text: str) -> str:
    """The ``language`` value of a TOML document, ``auto`` when unset or invalid."""
    import tomllib

    try:
        value = tomllib.loads(text).get("language", "auto")
    except (tomllib.TOMLDecodeError, AttributeError):
        return "auto"
    return value if value in LANGUAGE_CHOICES else "auto"


def language_from_config_file(path: Path) -> str:
    """Best-effort ``language`` from the configuration file.

    The file is usually ``0640 root:root``; an unprivileged process cannot read
    it and gets ``auto`` (the locale) here.  Callers that can ask the daemon
    should do so instead.
    """
    try:
        return language_from_config_text(path.read_text(encoding="utf-8"))
    except OSError:
        return "auto"
