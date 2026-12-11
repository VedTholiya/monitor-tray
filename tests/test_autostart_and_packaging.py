"""Tests for XDG autostart edge cases, desktop assets, setup script, and packaging."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from monitor_tray import __version__
from monitor_tray.autostart import (
    autostart_dir,
    autostart_file_path,
    escape_desktop_exec_arg,
    format_desktop_exec,
    is_autostart_enabled,
    render_desktop_entry,
    resolve_exec_argv,
    resolve_exec_command,
    set_autostart_enabled,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# XDG_CONFIG_HOME & autostart state parsing
# ---------------------------------------------------------------------------


def test_autostart_dir_ignores_relative_or_empty_xdg_config_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))

    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/config")
    assert autostart_dir() == fake_home / ".config" / "autostart"

    monkeypatch.setenv("XDG_CONFIG_HOME", "")
    assert autostart_dir() == fake_home / ".config" / "autostart"

    abs_xdg = tmp_path / "custom-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(abs_xdg))
    assert autostart_dir() == abs_xdg / "autostart"


def test_is_autostart_enabled_respects_hidden_and_gnome_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = autostart_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # Disabled via Hidden=true (KDE/XFCE/GNOME startup manager behavior)
    path.write_text(
        "[Desktop Entry]\nType=Application\nExec=/usr/bin/monitor-tray\nHidden=true\n",
        encoding="utf-8",
    )
    assert not is_autostart_enabled()

    # Disabled via X-GNOME-Autostart-enabled=false
    path.write_text(
        "[Desktop Entry]\nType=Application\nExec=/usr/bin/monitor-tray\n"
        "X-GNOME-Autostart-enabled=false\n",
        encoding="utf-8",
    )
    assert not is_autostart_enabled()

    # Keys in a different section must not override [Desktop Entry]
    path.write_text(
        "[Desktop Entry]\nType=Application\nExec=/usr/bin/monitor-tray\n"
        "X-GNOME-Autostart-enabled=true\n\n"
        "[Desktop Action Other]\nHidden=true\n",
        encoding="utf-8",
    )
    assert is_autostart_enabled()

    # Re-enabling overwrites a Hidden=true entry cleanly
    path.write_text("[Desktop Entry]\nHidden=true\n", encoding="utf-8")
    assert not is_autostart_enabled()
    set_autostart_enabled(True, exec_cmd="/usr/local/bin/monitor-tray")
    assert is_autostart_enabled()


# ---------------------------------------------------------------------------
# Desktop Entry Exec= escaping
# ---------------------------------------------------------------------------


def test_escape_desktop_exec_arg_spec_compliance() -> None:
    # Simple path stays unquoted
    assert escape_desktop_exec_arg("/usr/local/bin/monitor-tray") == "/usr/local/bin/monitor-tray"

    # Spaces require double quotes
    assert (
        escape_desktop_exec_arg("/home/alice/My Apps/.venv/bin/monitor-tray")
        == '"/home/alice/My Apps/.venv/bin/monitor-tray"'
    )

    # Literal '%' is always doubled to '%%'
    assert escape_desktop_exec_arg("/opt/100%/monitor-tray") == "/opt/100%%/monitor-tray"
    assert (
        escape_desktop_exec_arg("/home/alice/100% ok/monitor-tray")
        == '"/home/alice/100%% ok/monitor-tray"'
    )

    # Reserved characters inside double quotes get two-layer escaping (\\$, \\", \\`, \\\\)
    assert (
        escape_desktop_exec_arg('/home/a$b/c"d/e`f/g\\h/bin')
        == '"/home/a\\\\$b/c\\\\"d/e\\\\`f/g\\\\\\\\h/bin"'
    )

    # Empty arg is quoted
    assert escape_desktop_exec_arg("") == '""'

    # Newlines/control chars are rejected to prevent desktop-entry key injection
    with pytest.raises(ValueError):
        escape_desktop_exec_arg("/usr/bin/monitor-tray\nHidden=true")


def test_format_desktop_exec_and_render_with_spaces(tmp_path: Path) -> None:
    spaced_dir = tmp_path / "My Projects" / "venv" / "bin"
    spaced_dir.mkdir(parents=True)
    binary = spaced_dir / "monitor-tray"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)

    assert format_desktop_exec([str(binary), "--show"]) == f'"{binary}" --show'

    entry = render_desktop_entry(exec_cmd=str(binary))
    assert f"TryExec={binary}\n" in entry
    assert f'Exec="{binary}"\n' in entry
    assert "Icon=video-display\n" in entry
    assert "X-GNOME-Autostart-Delay=5\n" in entry
    assert "X-KDE-autostart-after=panel\n" in entry

    with pytest.raises(ValueError):
        render_desktop_entry(exec_cmd="/usr/bin/monitor-tray\nExec=/bin/evil")


# ---------------------------------------------------------------------------
# Frozen, virtualenv, and PATH executable resolution
# ---------------------------------------------------------------------------


def test_resolve_exec_frozen_pyinstaller_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    frozen_bin = tmp_path / "My Apps" / "monitor-tray"
    frozen_bin.parent.mkdir(parents=True)
    frozen_bin.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(frozen_bin))
    monkeypatch.setattr("monitor_tray.autostart.shutil.which", lambda _name: None)

    assert resolve_exec_argv() == [str(frozen_bin)]
    assert resolve_exec_command() == f'"{frozen_bin}"'


def test_resolve_exec_prefers_active_venv_sibling_and_preserves_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_python = tmp_path / "system" / "python3.12"
    real_python.parent.mkdir(parents=True)
    real_python.write_text("", encoding="utf-8")

    venv_bin = tmp_path / "My Venv" / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(real_python)

    sibling_cli = venv_bin / "monitor-tray"
    sibling_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    sibling_cli.chmod(0o755)

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "My Venv" / ".venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    # Even if another monitor-tray is on PATH, the active venv sibling must win
    monkeypatch.setattr("monitor_tray.autostart.shutil.which", lambda _name: "/usr/local/bin/monitor-tray")

    assert resolve_exec_argv() == [str(sibling_cli)]
    assert resolve_exec_command() == f'"{sibling_cli}"'


def test_resolve_exec_venv_fallback_does_not_leak_global_path_or_dereference_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_python = tmp_path / "system" / "python3.12"
    real_python.parent.mkdir(parents=True)
    real_python.write_text("", encoding="utf-8")

    venv_bin = tmp_path / "space venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_python = venv_bin / "python"
    venv_python.symlink_to(real_python)

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "space venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setattr("monitor_tray.autostart.shutil.which", lambda _name: "/usr/local/bin/monitor-tray")

    # Symlink path in venv is preserved (not resolved to real_python)
    assert resolve_exec_argv() == [str(venv_python), "-m", "monitor_tray"]
    assert resolve_exec_command() == f'"{venv_python}" -m monitor_tray'


def test_resolve_exec_non_venv_uses_path_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sys_python = tmp_path / "usr" / "bin" / "python3"
    sys_python.parent.mkdir(parents=True)
    sys_python.write_text("", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(sys_python))
    monkeypatch.setattr(sys, "prefix", "/usr")
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    monkeypatch.setattr(
        "monitor_tray.autostart.shutil.which",
        lambda _name: "/home/alice/.local/bin/monitor-tray",
    )

    assert resolve_exec_argv() == ["/home/alice/.local/bin/monitor-tray"]


# ---------------------------------------------------------------------------
# Setup script, desktop asset, and packaging configuration checks
# ---------------------------------------------------------------------------


def test_setup_i2c_script_syntax_help_and_hardening() -> None:
    script = PROJECT_ROOT / "scripts" / "setup-i2c-permissions.sh"
    assert script.is_file()
    assert script.stat().st_mode & stat.S_IXUSR

    # Valid bash syntax
    syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    # --help works without root
    help_run = subprocess.run(
        ["bash", str(script), "--help"], capture_output=True, text=True, check=False
    )
    assert help_run.returncode == 0
    assert "--all-i2c" in help_run.stdout

    # Unknown option returns exit 2
    bad_opt = subprocess.run(
        ["bash", str(script), "--bogus-flag"], capture_output=True, text=True, check=False
    )
    assert bad_opt.returncode == 2

    text = script.read_text(encoding="utf-8")
    assert "65-monitor-tray-i2c.rules" in text
    assert "45-ddcutil-i2c.rules" not in text
    assert 'SUBSYSTEM=="i2c-dev"' in text
    assert 'ATTRS{class}=="0x03*"' in text
    assert 'TAG+="uaccess"' in text
    assert "install -D -m 0644" in text
    assert "/usr/sbin:/sbin" in text
    assert "DOAS_USER" in text
    assert "PKEXEC_UID" in text
    assert "udevadm settle" in text


def test_desktop_asset_has_required_keys() -> None:
    desktop = PROJECT_ROOT / "assets" / "monitor-tray.desktop"
    assert desktop.is_file()
    text = desktop.read_text(encoding="utf-8")

    assert text.startswith("[Desktop Entry]\n")
    for expected in (
        "Type=Application",
        "Version=1.0",
        "Name=Display Control",
        "TryExec=monitor-tray",
        "Exec=monitor-tray",
        "Icon=video-display",
        "Terminal=false",
        "Categories=Utility;Settings;HardwareSettings;",
        "X-GNOME-Autostart-enabled=true",
        "X-GNOME-Autostart-Delay=5",
        "X-KDE-autostart-after=panel",
    ):
        assert expected in text


def test_pyproject_packaging_metadata_and_license() -> None:
    pyproject_path = PROJECT_ROOT / "pyproject.toml"
    license_path = PROJECT_ROOT / "LICENSE"
    gitignore_path = PROJECT_ROOT / ".gitignore"

    assert license_path.is_file()
    assert "MIT License" in license_path.read_text(encoding="utf-8")
    assert gitignore_path.is_file()

    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data["project"]
    assert "version" in project.get("dynamic", [])
    assert project["license"] == "MIT"
    assert project["license-files"] == ["LICENSE"]
    assert "Operating System :: POSIX :: Linux" in project["classifiers"]

    hatch = data["tool"]["hatch"]
    assert hatch["version"]["path"] == "src/monitor_tray/__init__.py"
    assert __version__ == "0.1.0"

    sdist_only = set(hatch["build"]["targets"]["sdist"]["only-include"])
    assert {"src", "tests", "assets", "scripts", "README.md", "LICENSE", "pyproject.toml"} <= sdist_only

    wheel_force = hatch["build"]["targets"]["wheel"]["force-include"]
    assert wheel_force["assets/monitor-tray.desktop"] == "monitor_tray/assets/monitor-tray.desktop"
    assert (
        wheel_force["scripts/setup-i2c-permissions.sh"]
        == "monitor_tray/scripts/setup-i2c-permissions.sh"
    )
