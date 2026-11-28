"""Запуск PitStopServerCLI через cmd.exe вместо PowerShell (29.11.2026: −0,7 с на проверку)."""
from __future__ import annotations

import os
from pathlib import PureWindowsPath
from unittest import mock

import pytest

from server.settings import _pitstop_launcher
from services.pitstop.service import PitStopServiceSettings, _remote_command

CLI = PureWindowsPath(r"C:\Program Files\Enfocus\Enfocus PitStop Server 23\PitStopServerCLI.exe")
SHARE = r"\\192.168.88.100\shared"


def command(launcher: str, name: str) -> str:
    return _remote_command(
        launcher,
        CLI,
        input_pdf=PureWindowsPath(SHARE + r"\PDF\\" + name),
        profile=PureWindowsPath(SHARE + r"\soft\Sborka_2Core.ppp"),
        report_json=PureWindowsPath(SHARE + r"\output_report\pitstop\job\report.json"),
        report_xml=PureWindowsPath(SHARE + r"\output_report\pitstop\job\report.xml"),
    )


def test_cmd_launch_quotes_every_argument_and_keeps_exit_status_one():
    result = command("cmd", "26_NP(P)_O'Brien a&b (1-2)-face.pdf")
    assert result.startswith(f'"{CLI}" "-input" "')
    assert '"-input" "\\\\192.168.88.100\\shared\\PDF\\26_NP(P)_O\'Brien a&b (1-2)-face.pdf"' in result
    assert '"-mutator" "\\\\192.168.88.100\\shared\\soft\\Sborka_2Core.ppp"' in result
    assert result.endswith(" || exit 1")  # любой сбой CLI — 1, как у PowerShell
    assert "powershell" not in result


def test_percent_in_a_path_keeps_the_powershell_launch():
    # cmd.exe раскрывает %NAME% и внутри кавычек.
    result = command("cmd", "100%_tint.pdf")
    assert result.startswith("powershell.exe -NoProfile -NonInteractive -Command")
    assert "'-input'" in result


def test_powershell_launcher_is_the_previous_command():
    result = command("powershell", "order.pdf")
    assert result.startswith('powershell.exe -NoProfile -NonInteractive -Command "& ')
    assert f"'{CLI}' '-input'" in result


def test_unknown_launcher_is_rejected_by_service_settings():
    with pytest.raises(ValueError):
        PitStopServiceSettings(
            cli_path=CLI, mac_shared_root=PureWindowsPath("/mnt/shared"),  # type: ignore[arg-type]
            windows_shared_root=PureWindowsPath(SHARE), report_root=PureWindowsPath("/tmp"),  # type: ignore[arg-type]
            launcher="bash",
        )


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, "cmd"), ("cmd", "cmd"), (" PowerShell ", "powershell"), ("", "cmd"), ("wsl", "powershell")],
)
def test_launcher_setting_from_environment(value, expected):
    env = {k: v for k, v in os.environ.items() if k != "IMAGE_MAGIC_PITSTOP_LAUNCHER"}
    if value is not None:
        env["IMAGE_MAGIC_PITSTOP_LAUNCHER"] = value
    with mock.patch.dict(os.environ, env, clear=True):
        assert _pitstop_launcher() == expected
