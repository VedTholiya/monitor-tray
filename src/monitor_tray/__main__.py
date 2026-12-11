"""Allow running the application via `python -m monitor_tray`."""

from __future__ import annotations

from monitor_tray.app import main

if __name__ == "__main__":
    raise SystemExit(main())
