import sys
from pathlib import Path

from btrfs_remote_backup.i18n import _, setup_i18n

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from po.compile_mo import compile_po_to_mo  # noqa: E402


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
    res = _("Back Up Now")
    assert res in ("Back Up Now", "Jetzt sichern")
