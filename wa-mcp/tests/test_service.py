"""Tests for wa_cli.service — launchd and systemd adapters behind one port.

Every test injects a FakeRunner: no real `systemctl` or `launchctl` call is
ever made, and unit/plist files land in tmp_path.
"""

from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

import pytest

from wa_cli import service

SPEC = service.ServiceSpec(
    name="whatsapp-bridge",
    argv=["/opt/wa/whatsapp-bridge/whatsapp-bridge"],
    cwd=Path("/opt/wa/whatsapp-bridge"),
    log=Path("/home/u/.wa-cli/bridge.log"),
)


class FakeRunner:
    """Records argv lists; answers from a {tuple(argv): (rc, stdout, stderr)} map."""

    def __init__(self, answers: dict | None = None, default=(0, "", "")):
        self.answers = answers or {}
        self.default = default
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        rc, out, err = self.answers.get(tuple(argv), self.default)
        return subprocess.CompletedProcess(argv, rc, out, err)


# --- platform selection ---


def test_for_platform_linux_is_systemd():
    assert isinstance(service.for_platform("linux", run=FakeRunner()), service.Systemd)


def test_for_platform_darwin_is_launchd():
    assert isinstance(service.for_platform("darwin", run=FakeRunner()), service.Launchd)


def test_for_platform_other_raises():
    with pytest.raises(service.ServiceError, match="win32"):
        service.for_platform("win32")


# --- systemd ---


def test_systemd_start_writes_unit_reloads_and_enables_now(tmp_path):
    run = FakeRunner()
    mgr = service.Systemd(unit_dir=tmp_path / "user", run=run)

    mgr.start(SPEC)

    unit = (tmp_path / "user" / "whatsapp-bridge.service").read_text()
    assert "ExecStart=/opt/wa/whatsapp-bridge/whatsapp-bridge" in unit
    assert "WorkingDirectory=/opt/wa/whatsapp-bridge" in unit
    assert "Restart=always" in unit
    assert "StandardOutput=append:/home/u/.wa-cli/bridge.log" in unit
    assert "StandardError=append:/home/u/.wa-cli/bridge.log" in unit
    assert "WantedBy=default.target" in unit
    assert run.calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "whatsapp-bridge.service"],
    ]
    assert all("launchctl" not in c[0] for c in run.calls)


def test_systemd_unit_quotes_paths_with_spaces(tmp_path):
    spec = service.ServiceSpec("x", ["/a b/bin", "--flag"], Path("/a b"), Path("/l/x.log"))
    unit = service.systemd_unit(spec)
    assert "ExecStart='/a b/bin' --flag" in unit


def test_systemd_start_failure_raises_with_stderr(tmp_path):
    run = FakeRunner(
        {("systemctl", "--user", "enable", "--now", "whatsapp-bridge.service"): (1, "", "no bus")}
    )
    with pytest.raises(service.ServiceError, match="no bus"):
        service.Systemd(unit_dir=tmp_path, run=run).start(SPEC)


def test_systemd_missing_systemctl_raises_service_error(tmp_path):
    def run(argv):
        raise FileNotFoundError("systemctl")

    with pytest.raises(service.ServiceError, match="systemctl"):
        service.Systemd(unit_dir=tmp_path, run=run).start(SPEC)


def test_systemd_stop_disables_now(tmp_path):
    (tmp_path / "whatsapp-bridge.service").write_text("[Unit]\n")
    run = FakeRunner()
    service.Systemd(unit_dir=tmp_path, run=run).stop("whatsapp-bridge")
    assert run.calls == [["systemctl", "--user", "disable", "--now", "whatsapp-bridge.service"]]


def test_systemd_stop_without_unit_is_noop(tmp_path):
    run = FakeRunner()
    service.Systemd(unit_dir=tmp_path, run=run).stop("whatsapp-bridge")
    assert run.calls == []


def test_systemd_pid_reads_main_pid(tmp_path):
    argv = ("systemctl", "--user", "show", "-p", "MainPID", "--value", "whatsapp-bridge.service")
    run = FakeRunner({argv: (0, "4242\n", "")})
    assert service.Systemd(unit_dir=tmp_path, run=run).pid("whatsapp-bridge") == 4242


@pytest.mark.parametrize("answer", [(0, "0\n", ""), (1, "", "boom"), (0, "", "")])
def test_systemd_pid_none_when_not_running(tmp_path, answer):
    run = FakeRunner(default=answer)
    assert service.Systemd(unit_dir=tmp_path, run=run).pid("whatsapp-bridge") is None


# --- launchd ---


def test_launchd_start_writes_plist_and_bootstraps(tmp_path):
    run = FakeRunner()
    mgr = service.Launchd(agents_dir=tmp_path, uid=501, run=run)

    mgr.start(SPEC)

    plist_path = tmp_path / "com.mlubich.whatsapp-bridge.plist"
    data = plistlib.loads(plist_path.read_bytes())
    assert data["Label"] == "com.mlubich.whatsapp-bridge"
    assert data["ProgramArguments"] == SPEC.argv
    assert data["WorkingDirectory"] == str(SPEC.cwd)
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["StandardOutPath"] == data["StandardErrorPath"] == str(SPEC.log)
    assert run.calls == [
        ["launchctl", "bootout", "gui/501/com.mlubich.whatsapp-bridge"],
        ["launchctl", "bootstrap", "gui/501", str(plist_path)],
    ]
    assert all("systemctl" not in c[0] for c in run.calls)


def test_launchd_bootstrap_failure_raises(tmp_path):
    run = FakeRunner(default=(5, "", "Bootstrap failed"))
    with pytest.raises(service.ServiceError, match="Bootstrap failed"):
        service.Launchd(agents_dir=tmp_path, uid=501, run=run).start(SPEC)


def test_launchd_stop_boots_out(tmp_path):
    run = FakeRunner(default=(3, "", "not loaded"))  # tolerated
    service.Launchd(agents_dir=tmp_path, uid=501, run=run).stop("whatsapp-bridge")
    assert run.calls == [["launchctl", "bootout", "gui/501/com.mlubich.whatsapp-bridge"]]


def test_launchd_pid_parses_print(tmp_path):
    out = "gui/501/com.mlubich.whatsapp-bridge = {\n\tstate = running\n\tpid = 777\n}\n"
    run = FakeRunner({("launchctl", "print", "gui/501/com.mlubich.whatsapp-bridge"): (0, out, "")})
    assert service.Launchd(agents_dir=tmp_path, uid=501, run=run).pid("whatsapp-bridge") == 777


def test_launchd_pid_none_when_not_loaded(tmp_path):
    run = FakeRunner(default=(113, "", "Could not find service"))
    assert service.Launchd(agents_dir=tmp_path, uid=501, run=run).pid("whatsapp-bridge") is None
