"""``btrfs-remote-backup`` command line interface.

Milestone M0: behaviour parity with the original shell script, plus dry-run,
status and inventory subcommands.  The GUI milestones will drive the same
:mod:`btrfs_remote_backup.job` code through the daemon.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from .. import __version__
from ..config import (
    CONFIG_VERSION,
    DEFAULT_CONFIG_PATH,
    DEFAULT_SSH_KEY,
    DEFAULT_SSH_USER,
    Config,
    load_config,
)
from ..core.btrfs import Btrfs
from ..core.lock import RunLock
from ..core.remote import describe_destination, make_destination
from ..core.retention import plan_local_retention, plan_retention
from ..core.runner import Runner
from ..core.space import format_space, load_space, space_cache_path
from ..core.transfer import format_run_figures
from ..errors import BtrfsRemoteBackupError, ConfigError, LockError
from ..gui.client import BUS_NAME
from ..i18n import (
    LANGUAGE_CHOICES,
    LANGUAGE_NAMES,
    N_,
    Translatable,
    _,
    current_language,
    current_setting,
    language_from_config_text,
    localized,
    setup_i18n,
)
from ..job import BackupJob, JobResult
from ..journal import audit, audited
from ..journal import setup_logging as setup_journal_logging
from ..state import StateStore

log = logging.getLogger("btrfs-remote-backup")


class ColourFormatter(logging.Formatter):
    """Colourised log output, matching the original script's levels.

    It also translates: log calls keep English format strings (marked with
    ``N_``) so the journal stays English, and only the terminal copy is shown
    in the interface language.
    """

    COLOURS = {
        logging.DEBUG: "\033[0;34m",
        logging.INFO: "\033[0m",
        logging.WARNING: "\033[1;33m",
        logging.ERROR: "\033[0;31m",
        logging.CRITICAL: "\033[0;31m",
    }
    RESET = "\033[0m"

    def __init__(self, use_colour: bool) -> None:
        super().__init__("[%(asctime)s] [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
        self.use_colour = use_colour

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(_localized_record(record))
        if not self.use_colour:
            return text
        return f"{self.COLOURS.get(record.levelno, '')}{text}{self.RESET}"


def _localized_record(record: logging.LogRecord) -> logging.LogRecord:
    """A copy of ``record`` with its message and arguments translated."""
    if not isinstance(record.msg, str) or not record.msg:
        return record
    copy = logging.makeLogRecord(record.__dict__)
    copy.msg = _(record.msg)
    if isinstance(record.args, tuple):
        copy.args = tuple(
            localized(arg) if isinstance(arg, (Translatable, BaseException)) else arg
            for arg in record.args
        )
    return copy


def setup_logging(verbosity: int, quiet: bool) -> None:
    """Console output per -v/-q; the journal always gets INFO and above.

    ``--quiet`` only silences the terminal: the journal keeps the record of
    what this invocation changed (see ``journalctl -t btrfs-remote-backup``).
    """
    level = logging.WARNING if quiet else (logging.DEBUG if verbosity else logging.INFO)
    use_colour = sys.stderr.isatty() and os.environ.get("NO_COLOR") is None
    setup_journal_logging(
        "btrfs-remote-backup",
        console_level=level,
        journal_level=logging.DEBUG if verbosity else logging.INFO,
        console_formatter=ColourFormatter(use_colour),
    )


def require_root(dry_run: bool) -> None:
    if dry_run:
        return
    if os.geteuid() != 0:
        raise BtrfsRemoteBackupError(
            Translatable(
                "btrfs snapshot operations require root; re-run with sudo "
                "(or use --dry-run to preview)"
            )
        )


# argparse's own texts.  They are looked up in our catalogue because Python
# ships no German translation for them; listing them here marks them for
# extraction.
_ARGPARSE_MESSAGES = (
    N_("usage: "),
    N_("positional arguments"),
    N_("options"),
    N_("show this help message and exit"),
    N_("show program's version number and exit"),
    N_("the following arguments are required: %s"),
    N_("unrecognized arguments: %s"),
    N_("%(prog)s: error: %(message)s\n"),
    N_("argument %(argument_name)s: %(message)s"),
    N_("invalid choice: %(value)r (choose from %(choices)s)"),
    N_("invalid %(type)s value: %(value)r"),
    N_("expected one argument"),
)


def _translate_argparse() -> None:
    """Route argparse's messages (usage, errors, --help) through our catalogue."""
    argparse._ = _  # type: ignore[attr-defined]


def build_parser() -> argparse.ArgumentParser:
    _translate_argparse()
    parser = argparse.ArgumentParser(
        prog="btrfs-remote-backup",
        description=_("Incremental Btrfs backups to a remote or attached Btrfs disk."),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=__version__,
        help=_("show program's version number and exit"),
    )
    parser.add_argument(
        "-c", "--config", type=Path, default=None, help=_("path to config.toml")
    )
    parser.add_argument(
        "-v", "--verbose", action="count", default=0, help=_("show debug output")
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help=_("only show warnings and errors")
    )

    sub = parser.add_subparsers(
        dest="command", required=True, title=_("commands"), metavar=_("COMMAND")
    )

    setup_p = sub.add_parser("setup", help=_("run the onboarding setup wizard"))
    setup_p.add_argument("--gui", action="store_true", help=_("launch the Qt GUI wizard"))
    setup_p.add_argument(
        "--source", action="append", help=_("source subvolume path (repeatable)")
    )
    setup_p.add_argument(
        "--name", action="append", help=_("source name matching --source (repeatable)")
    )
    setup_p.add_argument(
        "--type",
        choices=("ssh", "local"),
        default=None,
        help=_("destination type; prompted when omitted in an interactive setup"),
    )
    setup_p.add_argument(
        "--admin",
        help=_("administrator user name (or user@host) used to provision a remote"),
    )
    setup_p.add_argument(
        "--admin-key",
        type=Path,
        default=None,
        help=_("SSH key for the administrator connection (default: guessed from ~/.ssh)"),
    )
    setup_p.add_argument("--host", help=_("backup host (defaults from --admin)"))
    setup_p.add_argument("--port", type=int, default=None, help=_("SSH port (default: 22)"))
    setup_p.add_argument("--user", default=None, help=_("runtime SSH user on the backup host"))
    setup_p.add_argument("--path", help=_("remote or local destination path"))
    setup_p.add_argument("--key", type=Path, default=None, help=_("runtime SSH private key"))
    setup_p.add_argument(
        "--language",
        choices=LANGUAGE_CHOICES,
        default=None,
        help=_("interface language (auto follows the system locale)"),
    )
    setup_p.add_argument(
        "--retention-preset",
        choices=("conservative", "balanced", "space-saving", "custom"),
        default=None,
        help=_("initial retention preset"),
    )
    setup_p.add_argument("--keep-all-hours", type=int, help=_("keep every snapshot of N hours"))
    setup_p.add_argument("--keep-hourly", type=int, help=_("keep N hourly snapshots"))
    setup_p.add_argument("--keep-daily", type=int, help=_("keep N daily snapshots"))
    setup_p.add_argument("--keep-weekly", type=int, help=_("keep N weekly snapshots"))
    setup_p.add_argument("--keep-monthly", type=int, help=_("keep N monthly snapshots"))
    setup_p.add_argument("--keep-yearly", type=int, help=_("keep N yearly snapshots"))
    setup_p.add_argument(
        "--keep-local-snapshots", type=int, help=_("local snapshots kept as send parents")
    )
    setup_p.add_argument(
        "--no-first-backup",
        action="store_true",
        help=_("save setup but leave the explicit first full backup for later"),
    )

    backup = sub.add_parser("backup", help=_("run a backup of one or all sources"))
    backup.add_argument(
        "sources", nargs="*", help=_("source names (default: all enabled sources)")
    )
    backup.add_argument(
        "--full",
        action="store_true",
        help=_("force a full send even if an incremental parent exists"),
    )
    backup.add_argument(
        "-n", "--dry-run", action="store_true", help=_("show what would happen")
    )

    status = sub.add_parser("status", help=_("show last run per source"))
    status.add_argument(
        "-n", "--limit", type=int, default=10, help=_("number of runs to show")
    )

    listing = sub.add_parser("list", help=_("list snapshots on both sides"))
    listing.add_argument("sources", nargs="*", help=_("source names (default: all)"))

    prune = sub.add_parser("prune", help=_("apply the retention policy without backing up"))
    prune.add_argument("sources", nargs="*", help=_("source names (default: all)"))
    prune.add_argument(
        "-n", "--dry-run", action="store_true", help=_("show what would happen")
    )

    sub.add_parser("check", help=_("validate config and destination reachability"))

    sub.add_parser("config", help=_("print the effective configuration"))

    language = sub.add_parser(
        "language",
        help=_("show or change the interface language"),
        description=_(
            "Without an argument, show the interface language. With one, store it "
            "in config.toml (needs root). auto: German for a German locale, "
            "English otherwise. Log messages are always English."
        ),
    )
    language.add_argument(
        "value", nargs="?", choices=LANGUAGE_CHOICES, help=_("auto, en or de")
    )

    snapshots = sub.add_parser("snapshots", help=_("list restorable snapshots"))
    snapshots.add_argument("source", help=_("source name"))

    browse = sub.add_parser("browse", help=_("list files inside a snapshot"))
    browse.add_argument("source", help=_("source name"))
    browse.add_argument("snapshot", help=_("snapshot name"))
    browse.add_argument(
        "path", nargs="?", default="", help=_("directory inside the snapshot")
    )

    restore = sub.add_parser("restore", help=_("restore files from a snapshot"))
    restore.add_argument("source", help=_("source name"))
    restore.add_argument("snapshot", help=_("snapshot name"))
    restore.add_argument("paths", nargs="+", help=_("paths relative to the snapshot root"))
    restore.add_argument(
        "-t", "--target", type=Path, default=None, help=_("directory to restore into")
    )
    restore.add_argument(
        "--overwrite",
        action="store_true",
        help=_("restore in place instead of into a new folder"),
    )

    restore_subvol = sub.add_parser(
        "restore-subvolume", help=_("send a whole snapshot back from the destination")
    )
    restore_subvol.add_argument("source", help=_("source name"))
    restore_subvol.add_argument("snapshot", help=_("snapshot name"))

    bootstrap = sub.add_parser(
        "bootstrap", help=_("bare-metal restore onto a freshly prepared filesystem")
    )
    bootstrap.add_argument("target", type=Path, help=_("mounted target filesystem"))
    bootstrap.add_argument("sources", nargs="*", help=_("source names (default: all)"))
    bootstrap.add_argument(
        "-n", "--dry-run", action="store_true", help=_("show what would happen")
    )

    return parser


def load(args: argparse.Namespace) -> Config:
    return load_config(args.config)


def _context(config: Config, dry_run: bool):
    runner = Runner(dry_run=dry_run)
    btrfs = Btrfs(runner)
    destination = make_destination(
        config.destination, runner, space_cache=space_cache_path(config.state_path)
    )
    return runner, btrfs, destination


def _selected_sources(config: Config, names: list[str]):
    if not names:
        return config.enabled_sources()
    return [config.source_by_name(name) for name in names]


def _setup_prompt(prompt: str, default: str | None = None) -> str:
    """Read one setup answer without making automation silently guess a host."""

    suffix = f" [{default}]" if default else ""
    try:
        answer = input(f"{prompt}{suffix}: ").strip()
    except EOFError as exc:
        raise ConfigError(
            Translatable(
                "setup needs destination details; use --type/--host/--path "
                "for non-interactive setup"
            )
        ) from exc
    return answer or (default or "")


def _setup_choice(prompt: str, choices: tuple[str, ...], default: str) -> str:
    while True:
        answer = _setup_prompt(f"{prompt} ({'/'.join(choices)})", default).lower()
        if answer in choices:
            return answer
        print(_("Please choose one of: {choices}").format(choices=", ".join(choices)))


def _read_setup_seed(path: Path) -> dict:
    """Load an existing config as defaults, including the shipped example.

    Version validation happens after setup merges flags and writes version 2.
    A version-1 example must not abort first-run setup before its destination
    and retention values are used.
    """

    if not path.is_file():
        return {}
    import tomllib

    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: invalid TOML: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: config root must be a table")
    return data


def _seed_table(seed: dict, key: str) -> dict:
    value = seed.get(key) or {}
    return value if isinstance(value, dict) else {}


def _apply_existing_setup_defaults(
    args: argparse.Namespace, seed: dict, remembered: dict | None = None
) -> None:
    """Fill omitted flags from the configuration file setup is about to update.

    ``remembered`` holds the values of the last setup run (see
    :mod:`..core.setup_memory`); they win over the configuration file so a
    retry after a failure starts from what was typed last.  Command-line
    flags always win.  The remembered administrator is only offered as a
    prompt default, never used without asking.
    """

    destination = _seed_table(seed, "destination")
    # Remembered values describe an SSH destination; a local one keeps its own.
    remembered = remembered or {}
    if (args.type or destination.get("type") or "ssh") != "ssh":
        remembered = {}
    converters = (("host", str), ("port", int), ("user", str), ("path", str), ("key", Path))
    for name, convert in converters:
        if getattr(args, name) is None and remembered.get(name):
            setattr(args, name, convert(remembered[name]))
    args.remembered_admin = str(remembered.get("admin_user") or "")
    args.remembered_admin_key = str(remembered.get("admin_key") or "")

    if args.type is None and destination.get("type") in ("ssh", "local"):
        args.type = destination["type"]
    if args.host is None and destination.get("host"):
        args.host = str(destination["host"])
    if args.port is None and destination.get("port") not in (None, ""):
        try:
            args.port = int(destination["port"])
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                Translatable("destination port in the existing configuration is invalid")
            ) from exc
    if args.user is None and destination.get("user"):
        args.user = str(destination["user"])
    from ..config import destination_path_key

    dest_type = args.type or "ssh"
    if args.path is None and destination.get(destination_path_key(dest_type)):
        args.path = str(destination[destination_path_key(dest_type)])
    # The inactive type's path is kept, so a later type switch finds it again.
    other_key = destination_path_key("local" if dest_type == "ssh" else "ssh")
    args.other_path = destination.get(other_key) or None
    if args.key is None and destination.get("key"):
        args.key = Path(str(destination["key"]))
    args.known_hosts = destination.get("known_hosts")
    args.compression = str(destination.get("compression") or "auto")
    try:
        args.bandwidth_limit_kbps = int(destination.get("bandwidth_limit_kbps") or 0)
    except (TypeError, ValueError) as exc:
        raise ConfigError("destination bandwidth_limit_kbps is invalid") from exc
    args.setup_seed = seed


def _retention_overridden(args: argparse.Namespace) -> bool:
    names = (
        "keep_all_hours",
        "keep_hourly",
        "keep_daily",
        "keep_weekly",
        "keep_monthly",
        "keep_yearly",
        "keep_local_snapshots",
    )
    return any(getattr(args, name) is not None for name in names)


def _admin_target(user_or_target: str, host: str) -> str | None:
    """Compose the administrator SSH target from a user name and the host.

    Accepts a bare user name ("root") or a full "user@host" target; the host
    already asked for is appended to the bare form.
    """
    text = (user_or_target or "").strip()
    if not text:
        return None
    if "@" in text:
        return text
    return f"{text}@{host}"


def _complete_setup_inputs(args: argparse.Namespace) -> None:
    """Ask for the setup parameters interactively.

    Values already known (command-line flags or the current configuration)
    are offered as prompt defaults so nothing is used without being shown
    first.  Non-interactive runs never prompt.
    """

    from ..core.setup import DEFAULT_DEST_PATH, guess_admin_user, guess_private_key

    interactive = sys.stdin.isatty()
    if args.type is None:
        if args.admin or args.host:
            args.type = "ssh"
        elif interactive:
            args.type = _setup_choice(_("Destination type"), ("ssh", "local"), "ssh")
        else:
            raise ConfigError(
                Translatable(
                    "non-interactive setup requires --type local or --host/--admin for SSH, "
                    "or an existing configuration with a destination"
                )
            )

    if args.type == "ssh":
        admin_text = str(args.admin).strip() if args.admin else ""
        if not args.host and admin_text and "@" in admin_text:
            args.host = admin_text.rsplit("@", 1)[-1]
        if interactive:
            # Always ask for the destination parameters -- the host name,
            # port and remote path must never be used without being asked
            # for first.  Known values show up as prompt defaults.
            args.host = _setup_prompt(_("Backup host"), args.host or None) or args.host
            if not args.host:
                raise ConfigError(_HOST_REQUIRED)
            args.port = int(_setup_prompt(_("SSH port"), str(args.port or 22)))
            args.user = _setup_prompt(_("Runtime SSH user"), args.user or DEFAULT_SSH_USER)
            args.path = _setup_prompt(
                _("Destination path"), args.path or str(DEFAULT_DEST_PATH)
            )
            if not admin_text:
                remembered_admin = getattr(args, "remembered_admin", "")
                if remembered_admin:
                    skip = _("enter - to skip remote provisioning")
                else:
                    skip = _(
                        "e.g. {user}; leave empty to skip remote provisioning"
                    ).format(user=guess_admin_user())
                admin_text = _setup_prompt(
                    _(
                        "User name (administrator account used to install the remote "
                        "receiver; {skip})"
                    ).format(skip=skip),
                    remembered_admin or None,
                )
                if admin_text == "-":
                    admin_text = ""
            args.admin = _admin_target(admin_text, str(args.host))
            if args.admin and args.admin_key is None:
                args.admin_key = Path(
                    _setup_prompt(
                        _("Key file (administrator's private key)"),
                        getattr(args, "remembered_admin_key", "")
                        or str(guess_private_key()),
                    )
                )
        else:
            if not args.host:
                raise ConfigError(_HOST_REQUIRED)
            args.admin = _admin_target(admin_text, str(args.host))
        if args.port is None:
            args.port = 22
        if not args.user:
            args.user = DEFAULT_SSH_USER
        if not args.path:
            args.path = str(DEFAULT_DEST_PATH)
        if args.key is None:
            args.key = DEFAULT_SSH_KEY
    else:
        if args.port is None:
            args.port = 22
        if not args.path:
            args.path = (
                _setup_prompt(_("Local destination path"), "/mnt/backup")
                if interactive
                else "/mnt/backup"
            )

    seed = getattr(args, "setup_seed", {}) or {}
    has_seed_retention = bool(_seed_table(seed, "retention").get("remote"))
    if args.retention_preset is None and not _retention_overridden(args) and not has_seed_retention:
        args.retention_preset = (
            _setup_choice(
                _("Initial retention preset"),
                ("conservative", "balanced", "space-saving", "custom"),
                "balanced",
            )
            if interactive
            else "balanced"
        )

    if args.retention_preset == "custom":
        defaults = {
            "keep_all_hours": 24,
            "keep_hourly": 48,
            "keep_daily": 14,
            "keep_weekly": 8,
            "keep_monthly": 12,
            "keep_yearly": 3,
            "keep_local_snapshots": 2,
        }
        missing = [name for name in defaults if getattr(args, name) is None]
        if missing and not interactive:
            raise ConfigError(
                Translatable(
                    "custom retention requires {options}",
                    options=", ".join(f"--{name.replace('_', '-')}" for name in missing),
                )
            )
        labels = {
            "keep_all_hours": _("Keep all hours"),
            "keep_hourly": _("Keep hourly"),
            "keep_daily": _("Keep daily"),
            "keep_weekly": _("Keep weekly"),
            "keep_monthly": _("Keep monthly"),
            "keep_yearly": _("Keep yearly"),
            "keep_local_snapshots": _("Keep local snapshots"),
        }
        for name in missing:
            setattr(args, name, int(_setup_prompt(labels[name], str(defaults[name]))))


def _seed_sources(seed: dict) -> list[dict]:
    raw = seed.get("source") or seed.get("sources") or []
    if isinstance(raw, dict):
        raw = [raw]
    return [entry for entry in raw if isinstance(entry, dict)]


def _selected_setup_sources(
    args: argparse.Namespace,
    detected: list[dict[str, object]],
    seed: dict,
) -> list[dict[str, object]]:
    seeded = _seed_sources(seed)
    by_path = {str(entry.get("subvolume")): entry for entry in seeded}
    by_name = {str(entry.get("name")): entry for entry in seeded}
    if args.source:
        selected = list(args.source)
    else:
        selected = [str(source["subvolume"]) for source in detected if source.get("enabled")]
        if not selected and seeded:
            selected = [str(entry["subvolume"]) for entry in seeded if entry.get("subvolume")]
    if not selected:
        selected = ["/"]

    names = args.name or []
    detected_by_name = {str(source["name"]): source for source in detected}
    sources_data: list[dict[str, object]] = []
    for index, path in enumerate(selected):
        default_name = "root" if path == "/" else Path(path).name
        prior = by_path.get(path) or by_name.get(default_name) or {}
        name = names[index] if index < len(names) else str(prior.get("name") or default_name)
        detected_source = detected_by_name.get(name, {})
        exclude = list(prior.get("exclude") or detected_source.get("exclude") or [])
        sources_data.append(
            {
                "subvolume": path,
                "name": name,
                "enabled": True,
                "exclude": exclude,
            }
        )
        print(f"  - {name} ({path})")
    return sources_data


def _setup_policy(args: argparse.Namespace) -> tuple[dict, dict, dict]:
    from copy import deepcopy

    from ..core.setup import PRESETS

    seed = getattr(args, "setup_seed", {}) or {}
    preset_name = args.retention_preset
    if preset_name in PRESETS:
        preset = deepcopy(PRESETS[preset_name])
    else:
        preset = deepcopy(PRESETS["balanced"])
        remote = _seed_table(seed, "retention").get("remote") or {}
        local = _seed_table(seed, "retention").get("local") or {}
        if isinstance(remote, dict):
            for key in (
                "keep_all_hours",
                "keep_hourly",
                "keep_daily",
                "keep_weekly",
                "keep_monthly",
                "keep_yearly",
            ):
                if key in remote:
                    preset["retention"][key] = int(remote[key])
        if isinstance(local, dict) and local.get("keep_snapshots") is not None:
            preset["local_retention"]["keep_snapshots"] = int(local["keep_snapshots"])
        schedule = seed.get("schedule")
        if isinstance(schedule, dict) and schedule:
            preset["schedule"] = {
                "mode": schedule.get("mode", preset["schedule"].get("mode", "hourly")),
                "on_ac_only": bool(schedule.get("on_ac_only", True)),
                "require_network": schedule.get("require_network", "any"),
                "skip_if_metered": bool(schedule.get("skip_if_metered", True)),
            }
            if schedule.get("custom"):
                preset["schedule"]["custom"] = schedule["custom"]

    retention = dict(preset["retention"])
    for name in (
        "keep_all_hours",
        "keep_hourly",
        "keep_daily",
        "keep_weekly",
        "keep_monthly",
        "keep_yearly",
    ):
        value = getattr(args, name)
        if value is not None:
            if value < 0:
                raise ConfigError(Translatable("{name} must be >= 0", name=name))
            retention[name] = value
    local_keep = args.keep_local_snapshots
    if local_keep is not None:
        if local_keep < 1:
            raise ConfigError(Translatable("keep-local-snapshots must be >= 1"))
        preset["local_retention"] = {"keep_snapshots": local_keep}
    return preset["schedule"], retention, preset["local_retention"]


def cmd_setup(args: argparse.Namespace) -> int:
    from ..core.setup import ensure_config_file

    config_path = args.config or DEFAULT_CONFIG_PATH
    created_example = ensure_config_file(config_path)
    if created_example:
        audit("create-config", path=config_path, origin="config.example.toml")
        print(
            _("Created initial configuration from config.example.toml at {path}").format(
                path=config_path
            )
        )

    if args.gui:
        try:
            from PyQt6.QtWidgets import QApplication

            from ..gui.wizard import WizardWindow

            app = QApplication(sys.argv)
            wizard = WizardWindow(config_path=config_path)
            wizard.show()
            return app.exec()
        except ImportError:
            log.error(N_("PyQt6 is required for the GUI setup wizard"))
            return 1

    from ..config import DEFAULT_SSH_KNOWN_HOSTS
    from ..core.remote_provision import run_remote_setup
    from ..core.setup import detect_subvolumes, generate_ssh_key, save_config_toml
    from ..core.setup_memory import load_last_setup, save_last_setup

    seed = _read_setup_seed(config_path)
    remembered = load_last_setup() if sys.stdin.isatty() else {}
    _apply_existing_setup_defaults(args, seed, remembered)
    sources, warnings = detect_subvolumes()
    print(_("=== Btrfs Remote Backup Setup ==="))
    if warnings:
        print("\n" + _("Warnings:"))
        for warning in warnings:
            print(f"  * {localized(warning)}")
    if int(seed.get("version", CONFIG_VERSION) or CONFIG_VERSION) != CONFIG_VERSION:
        print(
            _("Upgrading configuration version {old} to {new}").format(
                old=seed.get("version"), new=CONFIG_VERSION
            )
        )

    sources_data = _selected_setup_sources(args, sources, seed)
    _complete_setup_inputs(args)
    schedule, retention, local_retention = _setup_policy(args)

    host = args.host
    destination = {
        "type": args.type,
        "path": args.path,
        "other_path": getattr(args, "other_path", None),
        "host": host if args.type == "ssh" else None,
        "port": args.port if args.type == "ssh" else 22,
        "user": args.user if args.type == "ssh" else None,
        "key": str(args.key) if args.type == "ssh" and args.key else None,
        "known_hosts": (
            str(args.known_hosts or DEFAULT_SSH_KNOWN_HOSTS) if args.type == "ssh" else None
        ),
        "compression": args.compression,
        "bandwidth_limit_kbps": args.bandwidth_limit_kbps,
    }
    public_key_path = None
    if args.type == "ssh":
        if not host:
            raise ConfigError(_HOST_REQUIRED)
        # Remember what was used (never a password) for the next run.
        save_last_setup(
            {
                "host": host,
                "port": args.port,
                "user": args.user,
                "path": args.path,
                "key": args.key,
                "admin_user": args.admin.rsplit("@", 1)[0] if args.admin else None,
                "admin_key": (
                    Path(args.admin_key).expanduser() if args.admin and args.admin_key else None
                ),
            }
        )
        try:
            key_path, _public = generate_ssh_key(Path(args.key))
        except BtrfsRemoteBackupError as exc:
            if args.admin:
                raise
            print(
                _("Warning: could not create the SSH key at {path}: {error}").format(
                    path=args.key, error=localized(exc)
                )
            )
        else:
            args.key = key_path
            destination["key"] = str(key_path)
            public_key_path = Path(f"{key_path}.pub")

    behaviour = _seed_table(seed, "behaviour") or {
        "allow_full_send": "ask",
        "notify": "errors",
    }
    paths = _seed_table(seed, "paths")
    data = {
        "version": CONFIG_VERSION,
        "language": args.language or seed.get("language") or "auto",
        "schedule": schedule,
        "sources": sources_data,
        "destination": destination,
        "retention": retention,
        "local_retention": local_retention,
        "behaviour": {
            "allow_full_send": behaviour.get("allow_full_send", "ask"),
            "notify": behaviour.get("notify", "errors"),
        },
    }
    if paths:
        data["paths"] = paths

    # Validate and provision before committing the local configuration.  This
    # keeps setup atomic: a failed administrator install does not leave a file
    # that appears ready to back up to an unconfigured destination.
    from ..core.setup import parse_config_dict

    candidate = parse_config_dict(data)
    if args.admin:
        if public_key_path is None:
            raise ConfigError(
                Translatable("--admin requires an SSH destination and a generated runtime key")
            )
        admin_key = Path(args.admin_key).expanduser() if args.admin_key else None
        result = run_remote_setup(
            admin=args.admin,
            admin_key=admin_key,
            destination=candidate.destination,
            public_key=public_key_path,
            retention=retention,
        )
        for message in result.messages:
            print(localized(message))
        for warning in result.warnings:
            print(_("Warning: {message}").format(message=localized(warning)))
        for error in result.errors:
            print(_("Error: {message}").format(message=localized(error)), file=sys.stderr)
        if result.errors:
            print(
                _("Remote setup is NOT complete: the destination check failed."),
                file=sys.stderr,
            )
        # The values that worked for provisioning become the configuration.
        destination.update(
            {key: value for key, value in result.destination.items() if value is not None}
        )
    elif args.type == "ssh":
        print(
            _(
                "Remote receiver was not provisioned. "
                "Rerun with --admin user@host to install it."
            )
        )

    try:
        with audited(
            "save-config",
            path=config_path,
            destination=args.type,
            host=host if args.type == "ssh" else None,
            destination_path=args.path,
            sources=[source.get("name") for source in sources_data],
        ):
            config = save_config_toml(data, config_path)
    except OSError as exc:
        raise BtrfsRemoteBackupError(
            Translatable(
                "cannot write {path}: {error}. Re-run setup with sudo.",
                path=config_path,
                error=exc,
            )
        ) from exc
    described = make_destination(config.destination, Runner()).describe()
    print("\n" + _("Destination: {destination}").format(destination=described))
    placeholder_hosts = {"backup.example.net", "backup.example.com", "backup.example"}
    if args.type == "ssh" and host in placeholder_hosts:
        print(
            _(
                "Warning: the destination host is still the example placeholder. "
                "Set --host before the first backup."
            )
        )
    print(
        _("Initial retention policy: {policy}; local snapshots: {local}").format(
            policy=retention, local=config.local_retention.keep_snapshots
        )
    )
    print(_("Wrote setup configuration to {path}").format(path=config_path))
    if args.admin:
        print(
            _(
                "Remote provisioning completed; the forced receiver key is ready for "
                "the first backup."
            )
        )
    if args.no_first_backup:
        print(_("First full backup deferred. Run: sudo btrfs-remote-backup backup --full"))
    else:
        print(
            _("Review the retention policy, then run: sudo btrfs-remote-backup backup --full")
        )
    return 0


_DAEMON_HINTS = (
    "\n  sudo btrfs-remote-backup check\n"
    "  sudo systemctl restart btrfs-remote-backup-daemon\n"
    "  journalctl -u btrfs-remote-backup-daemon -n 50"
)


def _daemon_unreachable(exc: BaseException) -> Translatable:
    return Translatable(
        "the backup daemon is not reachable on D-Bus ({bus}): {error}{hints}",
        bus=BUS_NAME,
        error=exc,
        hints=_DAEMON_HINTS,
    )


#: Seconds between two progress updates while waiting for a daemon run.
PROGRESS_INTERVAL = 1.0


async def _daemon_backup(sources: list[str], full: bool, *, show_progress: bool = True) -> int:
    """Submit a run to the resident daemon and wait for its terminal state.

    While waiting it shows what the status window shows, updated once per
    second on stderr (see cli/progress.py); ``--quiet`` turns that off.
    """
    from ..gui.client import DBusBackupClient
    from .progress import CliProgress

    client = DBusBackupClient()
    try:
        await client.connect()
    except Exception as exc:  # noqa: BLE001
        raise BtrfsRemoteBackupError(_daemon_unreachable(exc)) from exc
    started = await client.start_backup(sources, full)
    if not started:
        log.error(N_("backup daemon is already running or paused"))
        return 2
    progress = CliProgress(sys.stderr, live=sys.stderr.isatty()) if show_progress else None
    last_update: float | None = None
    try:
        while True:
            try:
                status = await client.get_status()
            except Exception as exc:  # noqa: BLE001
                raise BtrfsRemoteBackupError(
                    Translatable(
                        "lost contact with the backup daemon while waiting for the run; "
                        "it may still be running.\n{reason}",
                        reason=_daemon_unreachable(exc),
                    )
                ) from exc
            if status.get("state") not in {"running"}:
                break
            now = time.monotonic()
            if progress is not None and (
                last_update is None or now - last_update >= PROGRESS_INTERVAL
            ):
                # Like the status window: the rates of the last second.
                progress.update(now, status)
                last_update = now
            await asyncio.sleep(0.2)
    finally:
        if progress is not None:
            progress.finish()
    state = status.get("state", "error")
    if state in {"idle", "paused"}:
        return 0
    log.error(N_("backup daemon finished in %s: %s"), state, status.get("last_error", ""))
    return 1


def cmd_backup(args: argparse.Namespace, config: Config) -> int:
    # A real run belongs to the resident system daemon.  Keep dry-run as a
    # local, read-only preview for scripts on machines where no daemon is
    # installed yet; it never owns a backup job or modifies state.
    if not args.dry_run:
        if args.config is not None:
            raise ConfigError(
                Translatable(
                    "a real backup uses the resident daemon configuration; omit --config"
                )
            )
        return asyncio.run(
            _daemon_backup(args.sources, args.full, show_progress=not args.quiet)
        )

    require_root(True)
    _runner, btrfs, destination = _context(config, True)
    sources = _selected_sources(config, args.sources)
    if not sources:
        log.warning(N_("no enabled sources to back up"))
        return 0

    timestamp = datetime.now().replace(microsecond=0)
    log.info(N_("=== Starting backup run [%s] ==="), timestamp.isoformat(" "))

    results: list[JobResult] = []
    try:
        with RunLock(config.lock_path), StateStore(config.state_path) as state:
            for source in sources:
                job = BackupJob(
                    config=config,
                    source=source,
                    btrfs=btrfs,
                    destination=destination,
                    state=state,
                    timestamp=timestamp,
                    dry_run=args.dry_run,
                    force_full=args.full,
                )
                results.append(job.run())
    except LockError as exc:
        log.error("%s", exc)
        return 2

    failures = 0
    for result in results:
        if result.ok:
            if result.parent_name:
                log.info(
                    N_("%s: OK (%s, parent %s)"),
                    result.source,
                    result.strategy,
                    result.parent_name,
                )
            else:
                log.info(N_("%s: OK (%s)"), result.source, result.strategy)
        else:
            failures += 1
            log.error("%s: %s -- %s", result.source, result.status, result.message)

    log.info(N_("=== Backup run finished ==="))
    return 1 if failures else 0


def _print_destination_space(config: Config) -> None:
    """The space seen at the end of the last action (cached; nothing is measured)."""
    path = space_cache_path(config.state_path)
    description = describe_destination(config.destination)
    space = load_space(path, description) if path is not None else None
    if space is None:
        print(_("Destination space: not reported yet (run 'btrfs-remote-backup check')"))
    else:
        print(
            _("Destination space: {space} (as of {checked})").format(
                space=format_space(space), checked=f"{space.checked:%Y-%m-%d %H:%M}"
            )
        )
    print()


def cmd_status(args: argparse.Namespace, config: Config) -> int:
    _print_destination_space(config)
    with StateStore(config.state_path) as state:
        runs = state.recent_runs(limit=args.limit)
        if not runs:
            print(_("No backup runs recorded yet."))
            return 0
        print(
            f"{_('SOURCE'):<12} {_('STARTED'):<20} {_('STATUS'):<16} "
            f"{_('STRATEGY'):<12} {_('TRANSFERRED'):>11}  {_('DURATION'):>8}  "
            f"{_('DETAIL')}"
        )
        for run in runs:
            detail = run.message or run.snapshot or ""
            size, took = format_run_figures(run.bytes_sent, run.duration)
            print(
                f"{run.source:<12} {run.started:%Y-%m-%d %H:%M:%S}  "
                f"{run.status:<16} {run.strategy or '-':<12} "
                f"{size:>11}  {took:>8}  "
                f"{detail.splitlines()[0] if detail else ''}"
            )
    return 0


def cmd_list(args: argparse.Namespace, config: Config) -> int:
    _runner, btrfs, destination = _context(config, dry_run=True)
    for source in _selected_sources(config, args.sources):
        print(f"== {source.name} ({source.subvolume}) ==")
        local_dir = config.snapshot_base / source.name
        local = [p.name for p in btrfs.list_snapshot_dirs(local_dir)]
        remote = destination.list_snapshot_names(source.name)
        print(
            _("  local  ({count}): {names}").format(
                count=len(local), names=", ".join(local) or "-"
            )
        )
        print(
            _("  remote ({count}): {names}").format(
                count=len(remote), names=", ".join(remote) or "-"
            )
        )
    return 0


def cmd_prune(args: argparse.Namespace, config: Config) -> int:
    require_root(args.dry_run)
    _runner, btrfs, destination = _context(config, args.dry_run)
    now = datetime.now()
    exit_code = 0
    with StateStore(config.state_path) as state:
        for source in _selected_sources(config, args.sources):
            remote = destination.list_snapshots(source.name)
            plan = plan_retention(remote, config.retention, now)
            print(_("== {source}: remote ==").format(source=source.name))
            for snapshot in plan.delete:
                print(
                    _("  delete {name}  ({reason})").format(
                        name=snapshot.name, reason=plan.reasons[snapshot.name]
                    )
                )
                if not args.dry_run:
                    with audited(
                        "prune-snapshot", source=source.name, snapshot=snapshot.name,
                        location="remote",
                    ):
                        destination.delete_snapshot(snapshot.path)
                    state.forget_snapshot(source.name, snapshot.name, snapshot.location)
            if plan.is_noop:
                print(_("  nothing to prune"))

            local_dir = config.snapshot_base / source.name
            local_snaps = []
            from ..core.snapshots import Snapshot

            for path in btrfs.list_snapshot_dirs(local_dir):
                snapshot = Snapshot.from_path(source.name, path)
                if snapshot:
                    local_snaps.append(snapshot)
            local_plan = plan_local_retention(
                local_snaps, config.local_retention.keep_snapshots
            )
            print(_("== {source}: local ==").format(source=source.name))
            for snapshot in local_plan.delete:
                print(_("  delete {name}").format(name=snapshot.name))
                if not args.dry_run:
                    with audited(
                        "prune-snapshot", source=source.name, snapshot=snapshot.name,
                        location="local",
                    ):
                        btrfs.delete(snapshot.path)
                    state.forget_snapshot(source.name, snapshot.name, "local")
            if local_plan.is_noop:
                print(_("  nothing to prune"))
    return exit_code


def _daemon_on_bus(timeout: float = 5.0) -> bool | None:
    """True/False when the daemon's bus name has an owner; None if unknown."""
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    async def query() -> bool:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        try:
            reply = await bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="NameHasOwner",
                    signature="s",
                    body=[BUS_NAME],
                )
            )
            if reply.message_type != MessageType.METHOD_RETURN:
                raise RuntimeError(reply.error_name or "NameHasOwner failed")
            return bool(reply.body[0])
        finally:
            bus.disconnect()

    try:
        return asyncio.run(asyncio.wait_for(query(), timeout))
    except Exception as exc:  # noqa: BLE001 - no system bus, timeout, ...
        log.debug("could not ask the bus for %s: %s", BUS_NAME, exc)
        return None


def cmd_check(args: argparse.Namespace, config: Config) -> int:
    _runner, _btrfs, destination = _context(config, dry_run=True)
    problems = 0
    print(_("config version {version}: OK").format(version=config.version))
    for source in config.sources:
        marker = _("enabled") if source.enabled else _("disabled")
        exists = source.subvolume.exists()
        print(
            _("  source {name} -> {subvolume} [{state}]").format(
                name=source.name, subvolume=source.subvolume, state=marker
            )
            + ("" if exists else _("  MISSING"))
        )
        if source.enabled and not exists:
            problems += 1
    try:
        reach_warnings = destination.check_reachable()
        print(_("destination {destination}: reachable").format(destination=destination.describe()))
        for warning in reach_warnings:
            print(_("  warning: {message}").format(message=localized(warning)))
    except BtrfsRemoteBackupError as exc:
        print(
            _("destination {destination}: FAILED").format(destination=destination.describe())
            + f"\n  {localized(exc)}"
        )
        problems += 1
    # Daemon health check (best-effort).  We only flag it as a problem when
    # the unit file exists and systemd is reachable but the service isn't
    # active; on systems without systemd (containers, the test sandbox,
    # non-systemd distros) or on machines where the unit has never been
    # installed (LoadState=not-found) we print an informational line so the
    # user knows, but do NOT fail the check -- `btrfs-remote-backup check`
    # is primarily for validating config and destination reachability.
    daemon_state = ""
    try:
        import shutil
        if shutil.which("systemctl"):
            from ..core.sysd import daemon_diagnostic
            diag = daemon_diagnostic()
            first_line = diag.splitlines()[0] if diag else ""
            if "Failed to connect to bus" in diag:
                # systemd isn't reachable in this session (container, etc.).
                pass
            elif "LoadState=not-found" in first_line:
                print(_("daemon: unit not installed (normal for manual/CLI-only runs)"))
            elif "ActiveState=active" in first_line and "SubState=running" in first_line:
                # systemd only knows the process is alive; clients need it on
                # the bus.  A daemon that lost its bus connection is useless.
                if _daemon_on_bus() is False:
                    print(
                        _("daemon: running but NOT reachable on D-Bus ({bus} has no owner)")
                        .format(bus=BUS_NAME)
                    )
                    print(_("  restart it: sudo systemctl restart btrfs-remote-backup-daemon"))
                    daemon_state = "failed"
                else:
                    print(_("daemon: running"))
            else:
                print(_("daemon: NOT RUNNING"))
                print("  " + diag.replace("\n", "\n  "))
                daemon_state = "failed"
    except Exception as exc:  # noqa: BLE001
        print(_("daemon: could not query ({error})").format(error=exc))
    problems += 1 if daemon_state == "failed" else 0
    problems += _check_schedule(config)
    return 1 if problems else 0


def _check_schedule(config: Config) -> int:
    """Report whether the systemd timer follows the schedule; 1 if it does not.

    A configured schedule with a disabled timer runs no backup at all and
    says nothing about it, so it counts as a problem.  Without systemd or an
    installed timer there is nothing to compare.
    """
    from ..daemon import scheduler

    state = scheduler.timer_state()
    if state is None:
        return 0
    mode = config.schedule.mode
    if mode == "manual":
        print(_("schedule manual: no automatic backups"))
        return 0
    enabled, active = state
    if enabled and active:
        print(_("schedule {mode}: timer active").format(mode=mode))
        return 0
    print(_("schedule {mode}: timer NOT ACTIVE, no automatic backups run").format(mode=mode))
    print(_("  the daemon enables it when it starts: "
            "sudo systemctl restart btrfs-remote-backup-daemon"))
    return 1


def cmd_config(args: argparse.Namespace, config: Config) -> int:
    dest = config.destination
    print(f"version           = {config.version}")
    print(f"snapshot_base     = {config.snapshot_base}")
    print(f"state             = {config.state_path}")
    print(f"lock              = {config.lock_path}")
    print(f"destination       = {make_destination(dest, Runner()).describe()}")
    print(f"compression       = {dest.compression}")
    print(f"bandwidth_limit   = {dest.bandwidth_limit_kbps} kbps")
    print(f"allow_full_send   = {config.behaviour.allow_full_send}")
    print(f"schedule          = {config.schedule.mode}")
    print(f"language          = {config.language}")
    print("sources:")
    for source in config.sources:
        state = _("enabled") if source.enabled else _("disabled")
        print(f"  - {source.name}: {source.subvolume} ({state})")
    r = config.retention
    print("retention (remote):")
    print(f"  keep_all_hours={r.keep_all_hours} hourly={r.keep_hourly} "
          f"daily={r.keep_daily} weekly={r.keep_weekly} "
          f"monthly={r.keep_monthly} yearly={r.keep_yearly}")
    print(f"retention (local): keep_snapshots={config.local_retention.keep_snapshots}")
    return 0


def cmd_snapshots(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    snapshots = service.list_snapshots(args.source)
    if not snapshots:
        print(_("No snapshots for {source}.").format(source=args.source))
        return 0
    print(f"{_('SNAPSHOT'):<22} {_('CREATED'):<20} UUID")
    for snapshot in snapshots:
        print(
            f"{snapshot.name:<22} {snapshot.created:%Y-%m-%d %H:%M:%S}  "
            f"{(snapshot.uuid or '-')[:36]}"
        )
    return 0


def cmd_browse(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    entries = service.browse(args.source, args.snapshot, args.path)
    for entry in entries:
        kind = {"dir": "d", "link": "l"}.get(entry.kind, "-")
        size = "" if entry.is_dir else str(entry.size)
        print(f"{kind} {size:>12}  {entry.modified:%Y-%m-%d %H:%M}  {entry.path}")
    return 0


def cmd_restore(args: argparse.Namespace, config: Config) -> int:
    from ..restore import RestoreService

    service = RestoreService(config)
    with audited(
        "restore-files",
        source=args.source,
        snapshot=args.snapshot,
        paths=args.paths,
        target=args.target,
        overwrite=args.overwrite,
    ) as record:
        result = service.restore_paths(
            args.source,
            args.snapshot,
            args.paths,
            args.target,
            overwrite=args.overwrite,
        )
        record.details["restored_to"] = result.destination
    log.info(N_("restored %d item(s) to %s"), len(result.restored), result.destination)
    return 0


def cmd_restore_subvolume(args: argparse.Namespace, config: Config) -> int:
    require_root(False)
    from ..restore import RestoreService

    service = RestoreService(config)
    with audited(
        "restore-subvolume", source=args.source, snapshot=args.snapshot
    ) as record:
        path = service.restore_subvolume(args.source, args.snapshot)
        record.details["restored_to"] = path
    log.info(N_("restored subvolume to %s"), path)
    print(
        f"{path}\n\n"
        + _(
            "This is a read-only received subvolume. To use it, take a "
            "writable snapshot of it and update /etc/fstab or the default subvolume."
        )
    )
    return 0


def cmd_bootstrap(args: argparse.Namespace, config: Config) -> int:
    require_root(args.dry_run)
    from ..restore.bootstrap import BootstrapRestore

    bootstrap = BootstrapRestore(config, args.target)
    plan = bootstrap.plan(args.sources or None)
    print(plan.describe())
    if args.dry_run:
        print("\n" + _("(dry run: nothing was transferred)"))
        return 0
    with audited("bootstrap-restore", target=args.target, sources=args.sources or ["all"]):
        bootstrap.execute(plan)
    print()
    print(bootstrap.next_steps(plan))
    return 0


def cmd_language(args: argparse.Namespace) -> int:
    """Show the interface language, or store a new one in config.toml."""
    config_path = args.config or DEFAULT_CONFIG_PATH
    if args.value is None:
        setting = current_setting()
        active = LANGUAGE_NAMES[current_language()]
        if setting == "auto":
            print(_("Language: automatic ({language})").format(language=active))
        else:
            print(_("Language: {language}").format(language=active))
        print(_("Change it with: sudo btrfs-remote-backup language auto|en|de"))
        return 0

    from ..core.setup import config_to_dict, save_config_toml

    if os.geteuid() != 0:
        raise BtrfsRemoteBackupError(
            Translatable(
                "changing the language rewrites {path}; re-run with sudo", path=config_path
            )
        )
    config = load_config(config_path)
    data = config_to_dict(config)
    data["language"] = args.value
    with audited("set-language", path=config_path, language=args.value):
        save_config_toml(data, config_path)
    setup_i18n(args.value)
    if args.value == "auto":
        print(
            _("Language set to automatic ({language}).").format(
                language=LANGUAGE_NAMES[current_language()]
            )
        )
    else:
        print(_("Language set to {language}.").format(language=LANGUAGE_NAMES[args.value]))
    return 0


COMMANDS = {
    "backup": cmd_backup,
    "status": cmd_status,
    "list": cmd_list,
    "prune": cmd_prune,
    "check": cmd_check,
    "config": cmd_config,
    "snapshots": cmd_snapshots,
    "browse": cmd_browse,
    "restore": cmd_restore,
    "restore-subvolume": cmd_restore_subvolume,
    "bootstrap": cmd_bootstrap,
}


def _daemon_language(timeout: float = 2.0) -> str | None:
    """The ``language`` setting as the daemon has it, or None if unavailable."""
    from ..gui.client import DBusBackupClient

    async def query() -> str:
        client = DBusBackupClient()
        await client.connect()
        try:
            return str((await client.get_config()).get("language", ""))
        finally:
            client.disconnect()

    try:
        return asyncio.run(asyncio.wait_for(query(), timeout)) or None
    except Exception as exc:  # noqa: BLE001 - no bus, no daemon, older daemon, ...
        log.debug("could not ask the daemon for the language: %s", exc)
        return None


def configured_language(argv: list[str] | None) -> str:
    """The ``language`` setting for this invocation; never raises.

    It is read before the real parser exists, because ``--help`` is already
    translated.  The configuration is usually root-only (0640): an
    unprivileged user's CLI then asks the running daemon, and falls back to
    the locale (``auto``) when neither works.
    """
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("-c", "--config", type=Path, default=None)
    try:
        known, _rest = pre.parse_known_args(argv)
    except SystemExit:
        return "auto"
    path = known.config or DEFAULT_CONFIG_PATH
    try:
        return language_from_config_text(path.read_text(encoding="utf-8"))
    except PermissionError:
        if path == DEFAULT_CONFIG_PATH:
            return _daemon_language() or "auto"
    except (OSError, UnicodeDecodeError):
        pass
    return "auto"


_HOST_REQUIRED = Translatable("--host or --admin is required for an SSH destination")


def main(argv: list[str] | None = None) -> int:
    setup_i18n(configured_language(sys.argv[1:] if argv is None else argv))
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose, args.quiet)

    try:
        if args.command == "setup":
            return cmd_setup(args)
        if args.command == "language":
            return cmd_language(args)
        config = load(args)
        return COMMANDS[args.command](args, config)
    except ConfigError as exc:
        log.error(N_("configuration error: %s"), exc)
        return 3
    except BtrfsRemoteBackupError as exc:
        log.error("%s", exc)
        return 1
    except Exception as exc:  # noqa: BLE001 - client-facing operational failures
        log.error(N_("%s failed: %s"), args.command or "operation", exc)
        return 1
    except KeyboardInterrupt:  # pragma: no cover
        log.warning(N_("interrupted"))
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
