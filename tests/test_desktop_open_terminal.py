"""Opening a terminal by hand: launched standalone, forgotten, still unassigned.

The launch itself is a Popen of the terminal's own exe; what is pinned here is the
bridge's judgement around it -- who may be opened, what a second click does, and that
nothing is recorded that any close path could later act on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mt5copier import ownership, winfocus
from mt5copier.config import AppConfig, Role, TerminalConfig
from mt5copier.desktop import api as api_mod
from mt5copier.desktop.api import DesktopApi

T_FREE = "t-free"
T_SLAVE = "t-slave"
T_CT = "t-ctrader"
T_GHOST = "t-ghost"


class _Engine:
    def sync(self) -> None:  # pragma: no cover - never reached by these tests
        raise AssertionError("open_terminal must not touch the engine")


def _cfg(tmp_path: Path) -> AppConfig:
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")
    return AppConfig(
        terminals={
            T_FREE: TerminalConfig(
                terminal_id=T_FREE,
                label="Spare",
                exe_path=exe,
                role=Role.UNASSIGNED,
                last_login=20481,
                last_server="E8-Demo",
            ),
            T_SLAVE: TerminalConfig(
                terminal_id=T_SLAVE,
                label="FTMO",
                exe_path=exe,
                role=Role.SLAVE,
                last_login=51234,
                last_server="FTMO-Demo",
            ),
            T_CT: TerminalConfig(
                terminal_id=T_CT,
                label="IC cTrader",
                role=Role.UNASSIGNED,
                ctrader_account_id=7,
            ),
            T_GHOST: TerminalConfig(
                terminal_id=T_GHOST,
                label="Config only",
                role=Role.UNASSIGNED,
            ),
        },
    )


def _api(tmp_path: Path) -> DesktopApi:
    return DesktopApi(cfg=_cfg(tmp_path), engine=_Engine())  # type: ignore[arg-type]


class _Spawn:
    """Stands in for subprocess.Popen and remembers how it was called."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.refuse: OSError | None = None

    def __call__(self, cmd: list[str], **kwargs: Any) -> object:
        if self.refuse is not None:
            raise self.refuse
        self.calls.append((cmd, kwargs))
        return object()


@pytest.fixture
def spawn(monkeypatch: pytest.MonkeyPatch) -> _Spawn:
    fake = _Spawn()
    monkeypatch.setattr(api_mod.subprocess, "Popen", fake)
    return fake


def _nothing_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_mod, "find_terminal_pid", lambda exe: None)


def test_an_unassigned_terminal_is_launched_from_its_own_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn: _Spawn
) -> None:
    _nothing_running(monkeypatch)
    api = _api(tmp_path)
    out = api.open_terminal(T_FREE)
    assert out["ok"] is True
    assert "stays unassigned" in out["message"]
    (cmd, kwargs), *rest = spawn.calls
    assert rest == []
    assert cmd == [str(tmp_path / "terminal64.exe")]
    assert kwargs["cwd"] == str(tmp_path)
    # The card may say 'open' right away instead of waiting out a psutil sweep.
    assert api._running[T_FREE][1] is True


def test_a_second_click_brings_the_running_window_to_the_front(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn: _Spawn
) -> None:
    monkeypatch.setattr(api_mod, "find_terminal_pid", lambda exe: 4242)
    focused: list[int] = []
    monkeypatch.setattr(winfocus, "focus_window_of_pid", lambda pid: focused.append(pid) or True)
    out = _api(tmp_path).open_terminal(T_FREE)
    assert out["ok"] is True
    assert "already open" in out["message"]
    assert focused == [4242]
    assert spawn.calls == []


def test_assigned_ctrader_configonly_and_gone_are_all_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn: _Spawn
) -> None:
    _nothing_running(monkeypatch)
    api = _api(tmp_path)
    for tid, said in (
        (T_SLAVE, "assigned"),
        (T_CT, "cTrader"),
        (T_GHOST, "no terminal executable"),
        ("t-gone", "rescan"),
    ):
        out = api.open_terminal(tid)
        assert out["ok"] is False
        assert said in out["message"]
    assert spawn.calls == []


def test_another_profiles_assignment_blocks_the_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn: _Spawn
) -> None:
    _nothing_running(monkeypatch)
    monkeypatch.setattr(ownership, "assigned_elsewhere", lambda tcfg: "paris")
    out = _api(tmp_path).open_terminal(T_FREE)
    assert out["ok"] is False
    assert "paris" in out["message"]
    assert spawn.calls == []


def test_a_launch_that_fails_comes_back_as_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawn: _Spawn
) -> None:
    _nothing_running(monkeypatch)
    spawn.refuse = OSError("access denied")
    out = _api(tmp_path).open_terminal(T_FREE)
    assert out["ok"] is False
    assert "access denied" in out["message"]
