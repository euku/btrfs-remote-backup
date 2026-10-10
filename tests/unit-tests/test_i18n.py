import gettext
import sys
from pathlib import Path

import pytest

from btrfs_remote_backup import i18n
from btrfs_remote_backup.gui.presenter import MenuModel
from btrfs_remote_backup.i18n import _, setup_i18n

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from po.compile_mo import compile_po_to_mo, parse_po  # noqa: E402

PO_DIR = REPO_ROOT / "po"


@pytest.fixture(autouse=True)
def german(monkeypatch):
    """Select German, and drop any loaded catalogue so it cannot leak into other tests."""
    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGUAGE", "de")
    gettext._translations.clear()
    yield
    i18n._translation = gettext.NullTranslations()
    gettext._translations.clear()


def test_i18n_fallback_returns_original_string():
    setup_i18n(domain="btrfs-remote-backup", localedir="/nonexistent")
    assert _("Back Up Now") == "Back Up Now"


def test_i18n_translation_loading(tmp_path):
    po_dir = tmp_path / "po"
    mo_dir = po_dir / "de" / "LC_MESSAGES"
    mo_dir.mkdir(parents=True, exist_ok=True)

    po_file = po_dir / "de.po"
    po_file.write_text(
        'msgid "Back Up Now"\nmsgstr "Jetzt sichern"\n',
        encoding="utf-8",
    )

    mo_file = mo_dir / "btrfs-remote-backup.mo"
    compile_po_to_mo(po_file, mo_file)

    setup_i18n(domain="btrfs-remote-backup", localedir=po_dir)
    assert _("Back Up Now") == "Jetzt sichern"


def test_parse_po_keeps_header_and_joins_multiline_strings():
    entries = parse_po(
        'msgid ""\n'
        'msgstr ""\n'
        '"Content-Type: text/plain; charset=UTF-8\\n"\n'
        "\n"
        'msgid "Restore Files…"\n'
        'msgstr "Dateien "\n'
        '"wiederherstellen…"\n'
        "\n"
        'msgid "Say \\"hi\\""\n'
        'msgstr ""\n'
    )
    assert entries[""] == "Content-Type: text/plain; charset=UTF-8\n"
    assert entries["Restore Files…"] == "Dateien wiederherstellen…"
    assert 'Say "hi"' not in entries  # untranslated entries are dropped


def test_shipped_german_catalogue_compiles_and_loads(tmp_path):
    compile_po_to_mo(PO_DIR / "de.po", tmp_path / "de" / "LC_MESSAGES" / "btrfs-remote-backup.mo")
    setup_i18n(localedir=tmp_path)
    assert _("Restore Files…") == "Dateien wiederherstellen…"


def test_committed_mo_matches_de_po(tmp_path):
    fresh = tmp_path / "btrfs-remote-backup.mo"
    compile_po_to_mo(PO_DIR / "de.po", fresh)
    committed = PO_DIR / "de" / "LC_MESSAGES" / "btrfs-remote-backup.mo"
    assert committed.read_bytes() == fresh.read_bytes(), "run python3 po/compile_mo.py"


def test_tray_menu_is_translated():
    setup_i18n(localedir=PO_DIR)
    model = MenuModel(
        last_backup_label="", can_backup=True, can_cancel=True, is_paused=False
    )
    labels = {action: label for action, label, _enabled in model.entries()}
    assert labels["backup"] == "Jetzt sichern"
    assert labels["status"] == "Status & Übersicht…"
    assert labels["quit"] == "Beenden"
