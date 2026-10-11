"""Configuration model and TOML loading.

The schema is documented in ``data/config/config.example.toml``.  Only the parts
needed by milestone M0 (sources, destination, retention, behaviour) are
consumed; the ``[schedule]`` section is parsed and validated so that the M1
daemon can use it without a config format change.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ConfigError
from .i18n import LANGUAGE_CHOICES, Translatable

DEFAULT_CONFIG_PATH = Path("/etc/btrfs-remote-backup/config.toml")
DEFAULT_STATE_PATH = Path("/var/lib/btrfs-remote-backup/state.db")
DEFAULT_SNAPSHOT_BASE = Path("/mnt/btrfs_snapshots")
DEFAULT_LOCK_PATH = Path("/run/btrfs-remote-backup.lock")

CONFIG_VERSION = 2
FULL_SEND_MODES = ("ask", "always", "never")
DEFAULT_SSH_USER = "btrfs-backup"
DEFAULT_SSH_KEY = Path("/var/lib/btrfs-remote-backup/ssh/id_ed25519")
DEFAULT_SSH_KNOWN_HOSTS = Path("/var/lib/btrfs-remote-backup/ssh/known_hosts")


@dataclass(frozen=True)
class Source:
    """One live subvolume to protect."""

    subvolume: Path
    name: str
    enabled: bool = True
    exclude: tuple[str, ...] = ()

    def validate(self) -> None:
        if not self.name or "/" in self.name:
            raise ConfigError(Translatable("invalid source name: {name}", name=repr(self.name)))
        if not self.subvolume.is_absolute():
            raise ConfigError(
                Translatable("source subvolume must be absolute: {path}", path=self.subvolume)
            )
        for pattern in self.exclude:
            if not isinstance(pattern, str) or not pattern or not pattern.startswith("/"):
                raise ConfigError(
                    Translatable(
                        "source.exclude entries must be absolute patterns: {pattern}",
                        pattern=repr(pattern),
                    )
                )


DESTINATION_TYPES = ("ssh", "local")


def destination_path_key(dest_type: str) -> str:
    """TOML key holding the destination path for ``dest_type``.

    Each type has its own key so that switching between an SSH host and a
    local disk keeps the other path instead of reusing one ambiguous value.
    """
    return "remote_path" if dest_type == "ssh" else "local_path"


@dataclass(frozen=True)
class Destination:
    """Where snapshots are sent.

    ``path`` is the path of the active ``type``.  ``other_path`` keeps the
    path configured for the inactive type, so it survives a save.
    """

    type: str = "ssh"
    path: Path = Path("/")
    host: str | None = None
    port: int = 22
    user: str | None = None
    key: Path | None = None
    known_hosts: Path | None = None
    bandwidth_limit_kbps: int = 0
    compression: str = "auto"
    other_path: Path | None = None

    @property
    def is_remote(self) -> bool:
        return self.type == "ssh"

    @property
    def remote_path(self) -> Path | None:
        return self.path if self.is_remote else self.other_path

    @property
    def local_path(self) -> Path | None:
        return self.other_path if self.is_remote else self.path

    def validate(self) -> None:
        if self.type not in DESTINATION_TYPES:
            raise ConfigError(
                Translatable("unknown destination type: {type}", type=repr(self.type))
            )
        if not self.path.is_absolute():
            raise ConfigError(
                Translatable("destination path must be absolute: {path}", path=self.path)
            )
        if self.other_path is not None and not self.other_path.is_absolute():
            raise ConfigError(
                Translatable("destination path must be absolute: {path}", path=self.other_path)
            )
        if self.is_remote and not self.host:
            raise ConfigError(Translatable("destination type 'ssh' requires a host"))
        if self.is_remote and self.user is not None and not self.user:
            raise ConfigError(Translatable("destination SSH user cannot be empty"))
        if self.is_remote and self.known_hosts is not None and not self.known_hosts.is_absolute():
            raise ConfigError(Translatable("destination known_hosts path must be absolute"))
        if not 0 < self.port < 65536:
            raise ConfigError(Translatable("invalid port: {port}", port=self.port))
        if self.bandwidth_limit_kbps < 0:
            raise ConfigError(Translatable("bandwidth_limit_kbps must be >= 0"))
        if self.compression not in ("auto", "zstd", "none"):
            raise ConfigError(
                Translatable(
                    "unknown compression: {compression}", compression=repr(self.compression)
                )
            )


@dataclass(frozen=True)
class RetentionPolicy:
    """Tiered retention, expressed the way a user thinks about it.

    ``keep_all_hours`` keeps *every* snapshot taken within that window; the
    remaining tiers keep the newest snapshot of each period, for N periods.
    """

    keep_all_hours: int = 24
    keep_hourly: int = 48
    keep_daily: int = 14
    keep_weekly: int = 8
    keep_monthly: int = 12
    keep_yearly: int = 3

    def validate(self) -> None:
        for name in (
            "keep_all_hours",
            "keep_hourly",
            "keep_daily",
            "keep_weekly",
            "keep_monthly",
            "keep_yearly",
        ):
            if getattr(self, name) < 0:
                raise ConfigError(Translatable("retention.{name} must be >= 0", name=name))


@dataclass(frozen=True)
class LocalRetention:
    """How many local snapshots to keep as incremental-send parents."""

    keep_snapshots: int = 2

    def validate(self) -> None:
        if self.keep_snapshots < 1:
            raise ConfigError(Translatable("retention.local.keep_snapshots must be >= 1"))


@dataclass(frozen=True)
class Schedule:
    mode: str = "hourly"
    custom: str | None = None
    on_ac_only: bool = True
    require_network: str = "any"
    skip_if_metered: bool = True

    def validate(self) -> None:
        if self.mode not in ("hourly", "daily", "manual", "custom"):
            raise ConfigError(Translatable("unknown schedule mode: {mode}", mode=repr(self.mode)))
        if self.mode == "custom" and not self.custom:
            raise ConfigError(
                Translatable("schedule mode 'custom' requires a 'custom' expression")
            )
        if not isinstance(self.require_network, str) or not self.require_network.strip():
            raise ConfigError(Translatable("schedule.require_network must not be empty"))


@dataclass(frozen=True)
class Behaviour:
    allow_full_send: str = "ask"
    notify: str = "errors"

    def validate(self) -> None:
        if self.allow_full_send not in FULL_SEND_MODES:
            raise ConfigError(
                Translatable(
                    "behaviour.allow_full_send must be one of {choices}",
                    choices=FULL_SEND_MODES,
                )
            )
        if self.notify not in ("all", "errors", "never"):
            raise ConfigError(
                Translatable("behaviour.notify must be one of ('all','errors','never')")
            )


@dataclass(frozen=True)
class Config:
    version: int = CONFIG_VERSION
    snapshot_base: Path = DEFAULT_SNAPSHOT_BASE
    state_path: Path = DEFAULT_STATE_PATH
    lock_path: Path = DEFAULT_LOCK_PATH
    sources: tuple[Source, ...] = ()
    destination: Destination = field(default_factory=Destination)
    retention: RetentionPolicy = field(default_factory=RetentionPolicy)
    local_retention: LocalRetention = field(default_factory=LocalRetention)
    schedule: Schedule = field(default_factory=Schedule)
    behaviour: Behaviour = field(default_factory=Behaviour)
    #: Interface language: ``auto`` follows the locale (see ``i18n``).
    language: str = "auto"

    def validate(self) -> None:
        if self.language not in LANGUAGE_CHOICES:
            raise ConfigError(
                Translatable("language must be one of {choices}", choices=LANGUAGE_CHOICES)
            )
        if self.version != CONFIG_VERSION:
            raise ConfigError(
                Translatable(
                    "unsupported config version {version} (this build understands {supported})",
                    version=self.version,
                    supported=CONFIG_VERSION,
                )
            )
        if not self.sources:
            raise ConfigError(Translatable("no [[source]] entries configured"))
        seen: set[str] = set()
        for source in self.sources:
            source.validate()
            if source.name in seen:
                raise ConfigError(
                    Translatable("duplicate source name: {name}", name=source.name)
                )
            seen.add(source.name)
        self.destination.validate()
        self.retention.validate()
        self.local_retention.validate()
        self.schedule.validate()
        self.behaviour.validate()

    def enabled_sources(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]

    def source_by_name(self, name: str) -> Source:
        for source in self.sources:
            if source.name == name:
                return source
        raise ConfigError(Translatable("no such source: {name}", name=name))


def _path(value: Any, field_name: str) -> Path:
    if not isinstance(value, str):
        raise ConfigError(Translatable("{field} must be a string path", field=field_name))
    return Path(value)


def parse_config(data: dict[str, Any]) -> Config:
    """Build a :class:`Config` from an already-decoded TOML mapping."""
    if not isinstance(data, dict):
        raise ConfigError(Translatable("config root must be a table"))

    sources: list[Source] = []
    raw_sources = data.get("source") or data.get("sources", [])
    if isinstance(raw_sources, dict):  # tolerate a single [source] table
        raw_sources = [raw_sources]
    for entry in raw_sources:
        if "subvolume" not in entry:
            raise ConfigError(Translatable("each [[source]] needs a 'subvolume'"))
        subvolume = _path(entry["subvolume"], "source.subvolume")
        name = entry.get("name") or _default_source_name(subvolume)
        sources.append(
            Source(
                subvolume=subvolume,
                name=name,
                enabled=bool(entry.get("enabled", True)),
                exclude=tuple(str(pattern) for pattern in (entry.get("exclude") or [])),
            )
        )

    dest_raw = data.get("destination", {})
    dest_type = dest_raw.get("type", "ssh")
    if "path" in dest_raw:
        raise ConfigError(
            Translatable(
                "destination.path is no longer supported: use remote_path for "
                "type = \"ssh\" and local_path for type = \"local\""
            )
        )
    active_key = destination_path_key(dest_type)
    other_key = destination_path_key("local" if dest_type == "ssh" else "ssh")
    if not dest_raw.get(active_key):
        raise ConfigError(
            Translatable(
                "destination type {type} requires destination.{key}",
                type=repr(dest_type),
                key=active_key,
            )
        )
    destination = Destination(
        type=dest_type,
        path=_path(dest_raw[active_key], f"destination.{active_key}"),
        other_path=(
            _path(dest_raw[other_key], f"destination.{other_key}")
            if dest_raw.get(other_key)
            else None
        ),
        host=dest_raw.get("host"),
        port=int(dest_raw.get("port", 22)),
        user=(
            dest_raw.get("user")
            or (DEFAULT_SSH_USER if dest_raw.get("type", "ssh") == "ssh" else None)
        ),
        key=(
            _path(dest_raw["key"], "destination.key")
            if dest_raw.get("key")
            else (DEFAULT_SSH_KEY if dest_raw.get("type", "ssh") == "ssh" else None)
        ),
        known_hosts=(
            _path(dest_raw["known_hosts"], "destination.known_hosts")
            if dest_raw.get("known_hosts")
            else (DEFAULT_SSH_KNOWN_HOSTS if dest_raw.get("type", "ssh") == "ssh" else None)
        ),
        bandwidth_limit_kbps=int(dest_raw.get("bandwidth_limit_kbps", 0)),
        compression=dest_raw.get("compression", "auto"),
    )

    retention_raw = data.get("retention", {})
    remote_raw = retention_raw.get("remote", {})
    local_raw = retention_raw.get("local", {})
    retention = RetentionPolicy(
        keep_all_hours=int(remote_raw.get("keep_all_hours", 24)),
        keep_hourly=int(remote_raw.get("keep_hourly", 48)),
        keep_daily=int(remote_raw.get("keep_daily", 14)),
        keep_weekly=int(remote_raw.get("keep_weekly", 8)),
        keep_monthly=int(remote_raw.get("keep_monthly", 12)),
        keep_yearly=int(remote_raw.get("keep_yearly", 3)),
    )
    local_retention = LocalRetention(
        keep_snapshots=int(local_raw.get("keep_snapshots", 2))
    )

    schedule_raw = data.get("schedule", {})
    schedule = Schedule(
        mode=schedule_raw.get("mode", "hourly"),
        custom=schedule_raw.get("custom"),
        on_ac_only=bool(schedule_raw.get("on_ac_only", True)),
        require_network=schedule_raw.get("require_network", "any"),
        skip_if_metered=bool(schedule_raw.get("skip_if_metered", True)),
    )

    behaviour_raw = data.get("behaviour", {})
    behaviour = Behaviour(
        allow_full_send=behaviour_raw.get("allow_full_send", "ask"),
        notify=behaviour_raw.get("notify", "errors"),
    )

    paths_raw = data.get("paths", {})
    config = Config(
        version=int(data.get("version", CONFIG_VERSION)),
        snapshot_base=_path(
            paths_raw.get("snapshot_base", str(DEFAULT_SNAPSHOT_BASE)),
            "paths.snapshot_base",
        ),
        state_path=_path(
            paths_raw.get("state", str(DEFAULT_STATE_PATH)), "paths.state"
        ),
        lock_path=_path(paths_raw.get("lock", str(DEFAULT_LOCK_PATH)), "paths.lock"),
        sources=tuple(sources),
        destination=destination,
        retention=retention,
        local_retention=local_retention,
        schedule=schedule,
        behaviour=behaviour,
        language=data.get("language", "auto"),
    )
    config.validate()
    return config


def _default_source_name(subvolume: Path) -> str:
    name = subvolume.name
    return name if name else "root"


def load_config(path: Path | None = None) -> Config:
    """Load and validate the TOML configuration file."""
    path = path or DEFAULT_CONFIG_PATH
    if not path.exists():
        raise ConfigError(
            Translatable(
                "configuration file not found: {path}\n"
                "Copy the example from data/config/config.example.toml to get started.",
                path=path,
            )
        )
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(
            Translatable("{path}: invalid TOML: {error}", path=path, error=exc)
        ) from exc
    return parse_config(data)
