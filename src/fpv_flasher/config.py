"""Settings, defaults and directories. Nothing here is specific to any device."""

from __future__ import annotations

import logging
import time
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

import platformdirs

APP_NAME = "fpv-flasher"
_KEEP_LOGS = 50


@dataclass
class Settings:
    # Path to dfu-util; None means "look it up on PATH".
    dfu_util: str | None = None
    # Seconds to wait for one MSP reply.
    msp_timeout: float = 1.5
    # Seconds to wait for one Betaflight CLI command (dump can be long).
    cli_timeout: float = 30.0
    # Seconds of silence after the CLI prompt before a command counts as finished.
    cli_idle: float = 0.4
    # Seconds to wait for the FC to show up in DFU mode after a reboot request.
    dfu_appear_timeout: float = 20.0
    # Seconds to let a device that just entered DFU mode settle (the system applies access
    # rules a moment after it appears) before a failed access check counts.
    dfu_settle_timeout: float = 3.0
    # Seconds to wait for the FC to come back in normal mode after flashing.
    reconnect_timeout: float = 30.0
    # Seconds without any dfu-util output before a transfer counts as stalled.
    stall_timeout: float = 90.0
    # Seconds allowed for listing DFU devices.
    list_timeout: float = 15.0
    # Free disk space required before a flash is allowed.
    min_free_bytes: int = 20 * 1024 * 1024
    # Seconds in which a second Ctrl-C aborts a running transfer.
    interrupt_window: float = 5.0
    baudrate: int = 115200
    # Seconds to wait for one answer from a firmware build service.
    network_timeout: float = 30.0
    # Seconds to wait for a firmware build service to finish building a file.
    build_timeout: float = 300.0

    config_dir: Path = field(default_factory=lambda: Path(platformdirs.user_config_dir(APP_NAME)))
    cache_dir: Path = field(default_factory=lambda: Path(platformdirs.user_cache_dir(APP_NAME)))
    data_dir: Path = field(default_factory=lambda: Path(platformdirs.user_data_dir(APP_NAME)))
    state_dir: Path = field(default_factory=lambda: Path(platformdirs.user_state_dir(APP_NAME)))

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"

    @property
    def firmware_dir(self) -> Path:
        """Firmware files fpv-flasher downloaded."""
        return self.data_dir / "firmware"

    @property
    def image_dir(self) -> Path:
        return self.cache_dir / "images"

    @property
    def log_dir(self) -> Path:
        return self.state_dir / "logs"

    @property
    def profile_dir(self) -> Path:
        return self.config_dir / "profiles"


_NUMBER_RANGES: dict[str, tuple[float, float]] = {
    # name: (lowest allowed, highest allowed)
    "msp_timeout": (0.1, 60), "cli_timeout": (1, 600), "cli_idle": (0.05, 10),
    "dfu_appear_timeout": (1, 600), "dfu_settle_timeout": (0, 60), "reconnect_timeout": (1, 600),
    "stall_timeout": (5, 3600), "list_timeout": (1, 300), "interrupt_window": (1, 60),
    "network_timeout": (1, 600), "build_timeout": (10, 3600),
    "min_free_bytes": (0, 1 << 50), "baudrate": (1200, 4_000_000),
}


def _convert(key: str, value: object, default: object) -> object:
    """Check one config value's type and range. Raises ValueError with a readable reason."""
    if key.endswith("_dir") or key == "dfu_util":
        if not isinstance(value, str) or not value.strip():
            raise ValueError("must be a path in quotes")
        return Path(value).expanduser() if key.endswith("_dir") else value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"must be a number without quotes, not {value!r}")
    low, high = _NUMBER_RANGES[key]
    if not low <= value <= high:
        raise ValueError(f"must be between {low:g} and {high:g}")
    if isinstance(default, int):
        if value != int(value):
            raise ValueError("must be a whole number")
        return int(value)
    return float(value)


def load_settings(config_file: Path | None = None) -> Settings:
    """Load settings, overriding defaults with values from config.toml if present.

    A wrong value is refused here, before anything touches a device: a bad timeout must not
    surface as a crash in the middle of a flash.
    """
    from .messages import UserError

    settings = Settings()
    path = config_file or settings.config_dir / "config.toml"
    if not path.is_file():
        return settings
    try:
        with path.open("rb") as fh:
            raw = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise UserError("E_CONFIG", file=path, detail=str(exc)) from None
    known = {f.name: f for f in fields(Settings)}
    for key, value in raw.items():
        if key not in known:
            continue
        try:
            setattr(settings, key, _convert(key, value, getattr(settings, key)))
        except ValueError as exc:
            raise UserError("E_CONFIG", file=path, detail=f"{key} {exc}") from None
    return settings


def setup_logging(settings: Settings) -> Path | None:
    """Send detailed logs to a file in the state directory. Returns the log path."""
    logger = logging.getLogger("fpv_flasher")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
    try:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        path = settings.log_dir / f"fpv-flasher-{time.strftime('%Y%m%d-%H%M%S')}.log"
        for stale in sorted(settings.log_dir.glob("fpv-flasher-*.log"))[:-_KEEP_LOGS]:
            stale.unlink(missing_ok=True)
        handler = logging.FileHandler(path, encoding="utf-8")
    except OSError:
        logger.addHandler(logging.NullHandler())
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logger.addHandler(handler)
    return path
