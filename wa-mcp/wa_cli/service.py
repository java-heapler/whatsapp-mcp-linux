"""Service-manager port: keep the bridge alive under the OS's own supervisor.

Linux uses a systemd *user* unit (~/.config/systemd/user/<name>.service,
`systemctl --user`); macOS uses a LaunchAgent plist (`launchctl`). Each
adapter only ever calls its own OS's tool. The command runner is injected so
tests never touch a real supervisor.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol, Sequence

Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


class ServiceError(RuntimeError):
    """The service manager refused or is unavailable."""


@dataclass(frozen=True)
class ServiceSpec:
    name: str
    argv: list[str]
    cwd: Path
    log: Path


class ServiceManager(Protocol):
    def start(self, spec: ServiceSpec) -> None:
        """Write the unit, enable it, and start it."""

    def stop(self, name: str) -> None:
        """Stop and disable it; a missing unit is not an error."""

    def pid(self, name: str) -> int | None:
        """Main pid when running, else None."""


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), capture_output=True, text=True)


def _call(run: Runner, argv: list[str], *, check: bool) -> subprocess.CompletedProcess:
    try:
        proc = run(argv)
    except FileNotFoundError as exc:
        raise ServiceError(f"{argv[0]} not found ({exc})") from exc
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ServiceError(f"`{' '.join(argv)}` failed ({proc.returncode}): {detail}")
    return proc


def systemd_unit(spec: ServiceSpec) -> str:
    return (
        "[Unit]\n"
        f"Description=wa-cli {spec.name}\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f"WorkingDirectory={spec.cwd}\n"
        f"ExecStart={shlex.join(spec.argv)}\n"
        "Restart=always\n"
        "RestartSec=5\n"
        f"StandardOutput=append:{spec.log}\n"
        f"StandardError=append:{spec.log}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


@dataclass
class Systemd:
    unit_dir: Path = field(default_factory=lambda: Path.home() / ".config" / "systemd" / "user")
    run: Runner = _run

    def _ctl(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return _call(self.run, ["systemctl", "--user", *args], check=check)

    def start(self, spec: ServiceSpec) -> None:
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        (self.unit_dir / f"{spec.name}.service").write_text(systemd_unit(spec))
        self._ctl("daemon-reload")
        self._ctl("enable", "--now", f"{spec.name}.service")

    def stop(self, name: str) -> None:
        if (self.unit_dir / f"{name}.service").exists():
            self._ctl("disable", "--now", f"{name}.service", check=False)

    def pid(self, name: str) -> int | None:
        proc = self._ctl("show", "-p", "MainPID", "--value", f"{name}.service", check=False)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 or not out.isdigit() or int(out) == 0:
            return None
        return int(out)


@dataclass
class Launchd:
    agents_dir: Path = field(default_factory=lambda: Path.home() / "Library" / "LaunchAgents")
    uid: int = field(default_factory=os.getuid)
    run: Runner = _run

    def _target(self, name: str) -> str:
        return f"gui/{self.uid}/com.mlubich.{name}"

    def start(self, spec: ServiceSpec) -> None:
        label = f"com.mlubich.{spec.name}"
        self.agents_dir.mkdir(parents=True, exist_ok=True)
        plist = self.agents_dir / f"{label}.plist"
        plist.write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "ProgramArguments": list(spec.argv),
                    "WorkingDirectory": str(spec.cwd),
                    "RunAtLoad": True,
                    "KeepAlive": True,
                    "StandardOutPath": str(spec.log),
                    "StandardErrorPath": str(spec.log),
                }
            )
        )
        # bootstrap refuses an already-loaded label, so unload any stale copy first.
        _call(self.run, ["launchctl", "bootout", self._target(spec.name)], check=False)
        _call(self.run, ["launchctl", "bootstrap", f"gui/{self.uid}", str(plist)], check=True)

    def stop(self, name: str) -> None:
        _call(self.run, ["launchctl", "bootout", self._target(name)], check=False)

    def pid(self, name: str) -> int | None:
        proc = _call(self.run, ["launchctl", "print", self._target(name)], check=False)
        match = re.search(r"^\s*pid = (\d+)", proc.stdout or "", re.MULTILINE)
        return int(match.group(1)) if proc.returncode == 0 and match else None


def for_platform(platform: str = sys.platform, *, run: Runner = _run) -> ServiceManager:
    if platform == "darwin":
        return Launchd(run=run)
    if platform.startswith("linux"):
        return Systemd(run=run)
    raise ServiceError(f"no service manager for platform {platform!r} (need linux or darwin)")
