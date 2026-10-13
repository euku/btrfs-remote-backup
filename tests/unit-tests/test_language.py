"""Interface language: the ``language`` setting, translation and English logs.

The conftest fixture ``english_locale`` runs every test in English; tests here
select German explicitly with ``setup_i18n("de")``, which loads the compiled
catalogue from ``po/``, and the fixture switches back afterwards.
"""

from __future__ import annotations

import ast
import logging
import re
import sys
import tomllib
from pathlib import Path

import pytest

from btrfs_remote_backup import i18n
from btrfs_remote_backup.config import Config, parse_config
from btrfs_remote_backup.errors import ConfigError
from btrfs_remote_backup.i18n import (
    Translatable,
    _,
    join_translatable,
    localized,
    resolve_language,
    setup_i18n,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "btrfs_remote_backup"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from po.compile_mo import parse_po  # noqa: E402
from po.extract_pot import extract  # noqa: E402

CONFIG_TEMPLATE = """\
version = 2
{language}
[paths]
snapshot_base = "{base}/snaps"
state = "{base}/state.db"
lock = "{base}/run.lock"
[[source]]
subvolume = "{base}/live/home"
name = "home"
[destination]
type = "local"
local_path = "{base}/dest"
"""


@pytest.fixture
def config_file(tmp_path):
    def make(language: str | None = None) -> Path:
        (tmp_path / "live" / "home").mkdir(parents=True, exist_ok=True)
        (tmp_path / "snaps").mkdir(exist_ok=True)
        (tmp_path / "dest").mkdir(exist_ok=True)
        path = tmp_path / "config.toml"
        line = f'language = "{language}"' if language else ""
        path.write_text(CONFIG_TEMPLATE.format(base=tmp_path, language=line))
        return path

    return make


# ---- resolving the setting ----------------------------------------------


@pytest.mark.parametrize(
    ("setting", "env", "expected"),
    [
        ("de", {"LANG": "en_US.UTF-8"}, "de"),
        ("en", {"LANG": "de_DE.UTF-8"}, "en"),
        ("auto", {"LANG": "de_DE.UTF-8"}, "de"),
        ("auto", {"LANG": "de_AT.UTF-8"}, "de"),
        ("auto", {"LANG": "fr_FR.UTF-8"}, "en"),
        ("auto", {"LANG": "C.UTF-8"}, "en"),
        ("auto", {}, "en"),
        # gettext's precedence: LANGUAGE, LC_ALL, LC_MESSAGES, LANG.
        ("auto", {"LANGUAGE": "de:en", "LANG": "en_US.UTF-8"}, "de"),
        ("auto", {"LC_ALL": "en_GB.UTF-8", "LANG": "de_DE.UTF-8"}, "en"),
        ("auto", {"LC_MESSAGES": "de_CH.UTF-8", "LANG": "en_US.UTF-8"}, "de"),
        ("auto", {"LANGUAGE": "", "LANG": "de_DE.UTF-8"}, "de"),
        ("bogus", {"LANG": "de_DE.UTF-8"}, "de"),
        (None, {"LANG": "en_US.UTF-8"}, "en"),
    ],
)
def test_resolve_language(setting, env, expected):
    assert resolve_language(setting, env) == expected


def test_auto_follows_the_locale_of_the_process(monkeypatch):
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert setup_i18n("auto") == "de"
    assert _("Back Up Now") == "Jetzt sichern"
    assert i18n.current_setting() == "auto"
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert setup_i18n("auto") == "en"
    assert _("Back Up Now") == "Back Up Now"


def test_explicit_language_beats_the_locale(monkeypatch):
    monkeypatch.setenv("LANGUAGE", "de")
    assert setup_i18n("en") == "en"
    assert _("Back Up Now") == "Back Up Now"
    monkeypatch.setenv("LANGUAGE", "en")
    assert setup_i18n("de") == "de"
    assert _("Back Up Now") == "Jetzt sichern"


def test_missing_catalogue_falls_back_to_english(tmp_path):
    assert setup_i18n("de", localedir=tmp_path) == "de"
    assert _("Back Up Now") == "Back Up Now"


def test_source_checkout_catalogue_is_found():
    assert i18n.find_localedir("de") is not None


# ---- Translatable: English for logs, translated for display -----------------


def test_translatable_is_english_text_but_localizes():
    setup_i18n("de")
    message = Translatable("no such source: {name}", name="home")
    assert str(message) == "no such source: home"
    assert message == "no such source: home"
    assert localized(message) == "keine solche Quelle: home"
    error = ConfigError(message)
    assert str(error) == "no such source: home"
    assert localized(error) == "keine solche Quelle: home"
    assert localized(RuntimeError("plain")) == "plain"


def test_translatable_parameters_are_localized_too():
    setup_i18n("de")
    inner = Translatable("authorization failed")
    outer = Translatable("Cannot launch the privileged helper: {error}", error=inner)
    assert str(outer) == "Cannot launch the privileged helper: authorization failed"
    assert localized(outer).endswith("Autorisierung fehlgeschlagen")


def test_join_translatable_keeps_parts_translatable():
    setup_i18n("de")
    joined = join_translatable([Translatable("output:"), "  raw {tool} output", "x"])
    assert str(joined) == "output:\n  raw {tool} output\nx"
    assert localized(joined) == "Ausgabe:\n  raw {tool} output\nx"
    assert localized(join_translatable([])) == ""


def test_broken_translation_falls_back_to_english(monkeypatch):
    setup_i18n("de")
    monkeypatch.setattr(i18n, "_", lambda message: "kaputt {unknown}")
    assert localized(Translatable("no such source: {name}", name="x")) == "no such source: x"


# ---- the catalogue ----------------------------------------------------------


PLACEHOLDER = re.compile(r"\{[^{}]*\}|%\([a-z_]+\)[sdr]|%[sdr]")


def test_every_message_has_a_german_translation():
    translated = parse_po((REPO_ROOT / "po" / "de.po").read_text(encoding="utf-8"))
    missing = [msgid for msgid in extract(REPO_ROOT / "src") if msgid not in translated]
    assert missing == [], "add these to po/de.po, then run python3 po/compile_mo.py"


def test_translations_keep_their_placeholders():
    translated = parse_po((REPO_ROOT / "po" / "de.po").read_text(encoding="utf-8"))
    broken = [
        msgid
        for msgid, msgstr in translated.items()
        if msgid and sorted(PLACEHOLDER.findall(msgid)) != sorted(PLACEHOLDER.findall(msgstr))
    ]
    assert broken == []


def test_pot_is_up_to_date():
    from po.extract_pot import render_pot

    pot = (REPO_ROOT / "po" / "btrfs-remote-backup.pot").read_text(encoding="utf-8")
    assert pot == render_pot(extract(REPO_ROOT / "src")), "run python3 po/extract_pot.py"


def _translation_calls() -> list[tuple[Path, ast.Call]]:
    calls = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("_", "N_", "Translatable")
                and node.args
            ):
                calls.append((path, node))
    return calls


def test_no_formatted_strings_are_passed_to_gettext():
    # _(f"...") would look up the already formatted text and never match.
    offenders = [
        f"{path.relative_to(REPO_ROOT)}:{node.lineno}"
        for path, node in _translation_calls()
        if isinstance(node.args[0], (ast.JoinedStr, ast.BinOp))
    ]
    assert offenders == []


def test_log_calls_never_translate():
    """Logs stay English: no _() result may be passed to a logger."""
    offenders = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("debug", "info", "warning", "error", "exception")
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("log", "logger")
            ):
                continue
            for arg in ast.walk(node):
                if isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name):
                    if arg.func.id == "_" or arg.func.id == "localized":
                        offenders.append(f"{path.relative_to(REPO_ROOT)}:{node.lineno}")
    assert offenders == []


# ---- configuration ----------------------------------------------------------


def _minimal(**extra) -> dict:
    data = {
        "version": 2,
        "source": [{"subvolume": "/home", "name": "home"}],
        "destination": {"type": "local", "local_path": "/mnt/backup"},
    }
    data.update(extra)
    return data


def test_language_defaults_to_auto():
    assert parse_config(_minimal()).language == "auto"
    assert Config().language == "auto"


@pytest.mark.parametrize("value", ["auto", "en", "de"])
def test_language_round_trips_through_the_renderer(value):
    from btrfs_remote_backup.core.setup import config_to_dict, render_config_toml

    config = parse_config(_minimal(language=value))
    assert config.language == value
    rendered = render_config_toml(config_to_dict(config))
    assert f'language = "{value}"' in rendered
    assert parse_config(tomllib.loads(rendered)).language == value


def test_invalid_language_is_a_config_error():
    with pytest.raises(ConfigError, match="language must be one of"):
        parse_config(_minimal(language="fr"))


def test_config_errors_are_shown_translated():
    setup_i18n("de")
    with pytest.raises(ConfigError) as info:
        parse_config(_minimal(language="fr"))
    assert str(info.value).startswith("language must be one of")
    assert localized(info.value).startswith("language muss einer dieser Werte sein")


def test_changed_settings_reports_the_language():
    from dataclasses import replace

    from btrfs_remote_backup.core.setup import changed_settings

    before = parse_config(_minimal())
    assert changed_settings(before, replace(before, language="de")) == ["language"]


def test_wizard_keeps_the_language_of_the_session(monkeypatch):
    from btrfs_remote_backup.gui import wizard_presenter
    from btrfs_remote_backup.gui.wizard_presenter import WizardPresenter, WizardState

    monkeypatch.setattr(wizard_presenter, "detect_subvolumes", lambda: ([], []))
    setup_i18n("de")
    state = WizardState(detected_sources=[{"subvolume": "/", "name": "root", "enabled": True}])
    assert WizardPresenter(state).build_config_dict()["language"] == "de"


def test_language_from_config_text():
    assert i18n.language_from_config_text('version = 2\nlanguage = "de"\n') == "de"
    assert i18n.language_from_config_text("version = 2\n") == "auto"
    assert i18n.language_from_config_text('language = "xx"') == "auto"
    assert i18n.language_from_config_text("not toml [") == "auto"
    assert i18n.language_from_config_file(Path("/nonexistent/config.toml")) == "auto"


# ---- CLI --------------------------------------------------------------------


def test_cli_follows_the_configured_language(config_file, capsys):
    from btrfs_remote_backup.cli.main import main

    assert main(["-c", str(config_file("de")), "status"]) == 0
    assert "Noch keine Sicherungsläufe aufgezeichnet." in capsys.readouterr().out
    assert main(["-c", str(config_file("en")), "status"]) == 0
    assert "No backup runs recorded yet." in capsys.readouterr().out


def test_cli_auto_language_uses_the_locale(config_file, capsys, monkeypatch):
    from btrfs_remote_backup.cli.main import main

    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert main(["-c", str(config_file()), "status"]) == 0
    assert "Noch keine Sicherungsläufe" in capsys.readouterr().out


def test_cli_help_is_translated(config_file, capsys):
    from btrfs_remote_backup.cli.main import main

    with pytest.raises(SystemExit):
        main(["-c", str(config_file("de")), "--help"])
    out = capsys.readouterr().out
    # argparse's own texts ("usage:") are translated best effort only; how
    # argparse looks up gettext differs between Python versions.
    assert "Befehle:" in out
    assert "Sprache der Oberfläche anzeigen oder ändern" in out
    assert "Debug-Ausgaben anzeigen" in out


class _Collect(logging.Handler):
    """Sees records the way the journal handler does."""

    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_cli_errors_are_german_on_screen_but_english_in_the_log(tmp_path, capsys):
    from btrfs_remote_backup.cli.main import main

    config = tmp_path / "config.toml"
    # No [[source]]: invalid.
    config.write_text(
        'version = 2\nlanguage = "de"\n[destination]\ntype = "local"\nlocal_path = "/mnt"\n'
    )
    collect = _Collect()
    logger = logging.getLogger("btrfs-remote-backup")
    logger.addHandler(collect)
    try:
        assert main(["-c", str(config), "status"]) == 3
    finally:
        logger.removeHandler(collect)
    err = capsys.readouterr().err
    assert "Konfigurationsfehler: keine [[source]]-Einträge konfiguriert" in err
    assert collect.messages == ["configuration error: no [[source]] entries configured"]


def test_unreadable_config_asks_the_daemon(monkeypatch, tmp_path):
    import importlib

    cli = importlib.import_module("btrfs_remote_backup.cli.main")

    def unreadable(self, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(cli, "DEFAULT_CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(Path, "read_text", unreadable)
    monkeypatch.setattr(cli, "_daemon_language", lambda timeout=2.0: "de")
    assert cli.configured_language([]) == "de"
    monkeypatch.setattr(cli, "_daemon_language", lambda timeout=2.0: None)
    assert cli.configured_language([]) == "auto"


def test_language_command_shows_the_language(config_file, capsys):
    from btrfs_remote_backup.cli.main import main

    assert main(["-c", str(config_file("de")), "language"]) == 0
    assert "Sprache: Deutsch" in capsys.readouterr().out
    assert main(["-c", str(config_file()), "language"]) == 0
    assert "Language: automatic (English)" in capsys.readouterr().out


def test_language_command_needs_root(config_file, monkeypatch):
    from btrfs_remote_backup.cli.main import main

    monkeypatch.setattr("os.geteuid", lambda: 1000)
    path = config_file()
    assert main(["-c", str(path), "language", "de"]) == 1
    assert "language =" not in path.read_text()


def test_language_command_stores_the_language(config_file, monkeypatch, capsys):
    from btrfs_remote_backup.cli.main import main
    from btrfs_remote_backup.journal import AUDIT_LOGGER

    monkeypatch.setattr("os.geteuid", lambda: 0)
    collect = _Collect()
    logging.getLogger(AUDIT_LOGGER).addHandler(collect)
    path = config_file()
    try:
        assert main(["-c", str(path), "language", "de"]) == 0
    finally:
        logging.getLogger(AUDIT_LOGGER).removeHandler(collect)
    assert "Sprache auf Deutsch gesetzt." in capsys.readouterr().out
    config = parse_config(tomllib.loads(path.read_text()))
    assert config.language == "de"
    assert config.sources[0].name == "home"  # the rest of the file is kept
    audits = collect.messages
    assert any(m.startswith("user action set-language: ok") for m in audits)
    assert any("language=de" in m for m in audits)


def test_language_command_rejects_unknown_languages(config_file):
    from btrfs_remote_backup.cli.main import main

    with pytest.raises(SystemExit):
        main(["-c", str(config_file()), "language", "fr"])


def test_setup_language_flag_is_written(tmp_path, monkeypatch):
    from btrfs_remote_backup.cli.main import main

    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(
        "btrfs_remote_backup.core.setup.detect_subvolumes", lambda: ([], [])
    )
    (tmp_path / "dest").mkdir()
    config = tmp_path / "config.toml"
    code = main(
        [
            "-c", str(config), "setup", "--type", "local", "--path", str(tmp_path / "dest"),
            "--source", "/home", "--language", "de", "--no-first-backup",
        ]
    )
    assert code == 0
    assert parse_config(tomllib.loads(config.read_text())).language == "de"


# ---- daemon and GUI presenters ----------------------------------------------


def test_daemon_get_config_includes_the_language(tmp_path):
    from btrfs_remote_backup.daemon.api import BackupApi
    from btrfs_remote_backup.daemon.manager import JobManager

    config = parse_config(_minimal(language="de"))
    api = BackupApi(JobManager(config), authorizer=None)
    assert api.get_config()["language"] == "de"


def test_daemon_reports_a_language_changed_after_its_start(config_file):
    # ``sudo btrfs-remote-backup language de`` only rewrites the file; the
    # tray and unprivileged CLI ask the running daemon for the setting.
    from btrfs_remote_backup.config import load_config
    from btrfs_remote_backup.daemon.api import BackupApi
    from btrfs_remote_backup.daemon.manager import JobManager

    path = config_file()
    api = BackupApi(JobManager(load_config(path), config_path=path), authorizer=None)
    assert api.get_config()["language"] == "auto"
    path.write_text(path.read_text().replace("version = 2\n", 'version = 2\nlanguage = "de"\n'))
    assert api.get_config()["language"] == "de"


def test_tray_texts_follow_the_language():
    from datetime import datetime

    from btrfs_remote_backup.gui.presenter import build_menu, build_view, humanize_age

    now = datetime(2026, 10, 11, 12, 0)
    status = {"state": "idle", "last_success": "2026-10-11T11:00:00"}
    setup_i18n("de")
    assert build_view(status, now).tooltip == "Letzte Sicherung: vor 1 Stunde"
    assert build_menu(status, now).last_backup_label == "Letzte Sicherung: vor 1 Stunde"
    assert humanize_age(datetime(2026, 9, 1, 8, 5), now) == "01.09.2026, 08:05"
    setup_i18n("en")
    assert build_view(status, now).tooltip == "Last backup: 1 hour ago"


def test_settings_language_labels():
    from btrfs_remote_backup.gui.settings import NOTIFY_CHOICES, choice_labels, language_labels

    setup_i18n("de")
    assert language_labels() == ["Automatisch (Systemsprache)", "English", "Deutsch"]
    assert choice_labels(NOTIFY_CHOICES)[0] == "Nur Fehler"
    setup_i18n("en")
    assert language_labels() == ["Automatic (system language)", "English", "Deutsch"]


def test_remote_setup_detection_understands_german_check_output():
    from btrfs_remote_backup.gui.remote_setup import shows_remote_setup_needed

    setup_i18n("de")
    assert shows_remote_setup_needed("Ziel ssh://backup:/srv: FEHLGESCHLAGEN\n  boom")
    assert shows_remote_setup_needed("destination ssh://backup:/srv: FAILED")
    assert shows_remote_setup_needed(
        "Konfigurationsfehler: Konfigurationsdatei nicht gefunden: /etc/x.toml"
    )
    assert not shows_remote_setup_needed("Ziel ssh://backup:/srv: erreichbar")


def test_remote_setup_errors_are_english_in_str_and_german_on_screen():
    import subprocess

    from btrfs_remote_backup.core.remote_provision import _remote_error

    setup_i18n("de")
    result = subprocess.CompletedProcess(["ssh"], 255, stdout="", stderr="Permission denied")
    error = _remote_error(
        Translatable("cannot connect to {admin}", admin="root@host"),
        ["ssh", "root@host", "true"],
        result,
        hints=(Translatable("checked the remote account"),),
    )
    english = str(error)
    assert english.startswith("ROOT CAUSE: Permission denied\ncannot connect to root@host")
    german = localized(error)
    assert german.startswith("URSACHE: Permission denied\nkeine Verbindung zu root@host")
    assert "Hinweise:\n  - entferntes Konto geprüft" in german
