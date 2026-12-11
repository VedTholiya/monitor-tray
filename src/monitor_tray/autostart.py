"""XDG autostart desktop entry manager for launching monitor-tray on Linux login."""

from __future__ import annotations

import os
import shlex
import shutil
import sys
from pathlib import Path
from typing import Sequence

AUTOSTART_FILENAME = "monitor-tray.desktop"

# Characters that require double-quoting an argument in a freedesktop.org Exec value.
_EXEC_RESERVED_CHARS = set(" \t\n\"'\\><~|&;$*?#()`")
# Characters that must be backslash-escaped inside double quotes in Exec (Layer 2).
_EXEC_DOUBLE_QUOTE_ESCAPE = set('"`$\\')


def autostart_dir() -> Path:
    """Return the user's XDG autostart directory (~/.config/autostart)."""
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config and Path(xdg_config).is_absolute():
        return Path(xdg_config) / "autostart"
    return Path.home() / ".config" / "autostart"


def autostart_file_path() -> Path:
    """Return the path to monitor-tray's XDG autostart desktop entry."""
    return autostart_dir() / AUTOSTART_FILENAME


def _validate_desktop_value(value: str, field_name: str) -> None:
    if not value or any(ch in value for ch in ("\n", "\r", "\0")):
        raise ValueError(f"Invalid desktop entry value for {field_name}: {value!r}")


def _escape_desktop_string(value: str) -> str:
    """Escape a value for a freedesktop.org desktop entry 'string' field (Layer 1)."""
    _validate_desktop_value(value, "string")
    escaped = value.replace("\\", "\\\\").replace("\t", "\\t")
    if escaped.startswith(" "):
        escaped = "\\s" + escaped[1:]
    return escaped


def escape_desktop_exec_arg(arg: str) -> str:
    """Escape a single argv token for a freedesktop.org desktop entry Exec= key.

    Follows the two-layer escaping rules in the Desktop Entry Specification:
    - Literal '%' is always doubled to '%%' to avoid field-code expansion.
    - Empty args or args containing reserved characters are wrapped in double quotes,
      escaping '"', '`', '$', and '\\' for Exec parsing and then doubling '\\' for
      desktop-entry string unescaping.
    """
    if any(ch in arg for ch in ("\n", "\r", "\0")):
        raise ValueError(f"Invalid control character in Exec argument: {arg!r}")

    needs_quoting = not arg or any(ch in _EXEC_RESERVED_CHARS for ch in arg)
    if not needs_quoting:
        return arg.replace("%", "%%")

    # Layer 2: Exec= field-code expansion ('%' -> '%%') and double-quote escaping.
    layer2_parts: list[str] = ['"']
    for ch in arg:
        if ch == "%":
            layer2_parts.append("%%")
        elif ch in _EXEC_DOUBLE_QUOTE_ESCAPE:
            layer2_parts.append("\\" + ch)
        else:
            layer2_parts.append(ch)
    layer2_parts.append('"')
    # Layer 1: desktop entry 'string' escaping doubles every backslash (so '\\' -> '\\\\').
    return _escape_desktop_string("".join(layer2_parts))


def format_desktop_exec(argv: Sequence[str]) -> str:
    """Format an argv sequence as a spec-compliant freedesktop.org Exec= value."""
    if not argv:
        raise ValueError("Exec argv must not be empty")
    return " ".join(escape_desktop_exec_arg(part) for part in argv)


def resolve_exec_argv() -> list[str]:
    """Determine the cleanest argv to launch monitor-tray at desktop login.

    Uses os.path.abspath (never Path.resolve) so virtualenv symlinks retain pyvenv.cfg.
    """
    exe_path = os.path.abspath(sys.executable) if sys.executable else ""

    # 1. Standalone frozen executable (e.g. PyInstaller) — never append `-m monitor_tray`
    if getattr(sys, "frozen", False) and exe_path:
        return [exe_path]

    # 2. Console script installed in the active Python environment (activated or not)
    if exe_path:
        sibling = Path(exe_path).parent / "monitor-tray"
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return [str(sibling)]

    # 3. Outside a virtualenv, prefer monitor-tray on PATH (e.g. ~/.local/bin, /usr/local/bin)
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    if not in_venv:
        cli = shutil.which("monitor-tray")
        if cli:
            return [os.path.abspath(cli)]

    # 4. Fallback to invoking the module with the current interpreter
    if exe_path:
        return [exe_path, "-m", "monitor_tray"]

    return ["monitor-tray"]


def resolve_exec_command() -> str:
    """Determine the cleanest Exec= command line to launch monitor-tray at login."""
    return format_desktop_exec(resolve_exec_argv())


def _extract_try_exec(exec_cmd: str) -> str | None:
    """Best-effort extraction of the executable token for TryExec= from an Exec= line."""
    try:
        tokens = shlex.split(exec_cmd)
    except ValueError:
        return None
    if not tokens:
        return None
    # Undo desktop-entry %% escaping if present in the parsed executable token
    return tokens[0].replace("%%", "%")


def render_desktop_entry(exec_cmd: str | None = None) -> str:
    """Render a valid freedesktop.org .desktop file for system tray autostart."""
    try_exec: str | None
    if exec_cmd is None:
        argv = resolve_exec_argv()
        command = format_desktop_exec(argv)
        try_exec = argv[0]
    else:
        _validate_desktop_value(exec_cmd, "Exec")
        stripped = exec_cmd.strip()
        if not stripped:
            raise ValueError("Exec command must not be empty")
        # If caller supplied a raw filesystem path with spaces/reserved chars, escape it.
        if (
            os.path.isabs(stripped)
            and os.path.exists(stripped)
            and not (stripped.startswith('"') and stripped.endswith('"'))
        ):
            command = escape_desktop_exec_arg(stripped)
            try_exec = stripped
        else:
            command = stripped
            try_exec = _extract_try_exec(stripped)

    lines = [
        "[Desktop Entry]",
        "Type=Application",
        "Version=1.0",
        "Name=Display Control",
        "GenericName=Monitor Brightness & Contrast Controller",
        "Comment=Control external monitor brightness and contrast via DDC/CI from the system tray",
    ]
    if try_exec:
        lines.append(f"TryExec={_escape_desktop_string(try_exec)}")
    lines.extend(
        [
            f"Exec={command}",
            "Icon=video-display",
            "Terminal=false",
            "Categories=Utility;Settings;HardwareSettings;",
            "StartupNotify=false",
            "X-GNOME-Autostart-enabled=true",
            "X-GNOME-Autostart-Delay=5",
            "X-KDE-autostart-after=panel",
        ]
    )
    return "\n".join(lines) + "\n"


def _parse_desktop_entry_section(path: Path) -> dict[str, str]:
    """Read key=value pairs from the [Desktop Entry] group of a .desktop file."""
    entries: dict[str, str] = {}
    in_section = False
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section == "Desktop Entry":
                in_section = True
                continue
            if in_section:
                break
            continue
        if in_section and "=" in line:
            key, value = line.split("=", 1)
            entries[key.strip()] = value.strip()
    return entries


def is_autostart_enabled() -> bool:
    """Check whether the user's XDG autostart entry is installed and enabled."""
    path = autostart_file_path()
    if not path.is_file():
        return False
    try:
        entries = _parse_desktop_entry_section(path)
    except OSError:
        return False
    if entries.get("Hidden", "").lower() == "true":
        return False
    if entries.get("X-GNOME-Autostart-enabled", "").lower() == "false":
        return False
    return True


def set_autostart_enabled(enabled: bool, exec_cmd: str | None = None) -> Path:
    """Enable or disable automatic launch at desktop login."""
    path = autostart_file_path()
    if enabled:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_desktop_entry(exec_cmd), encoding="utf-8")
    elif path.exists():
        path.unlink()
    return path
