"""CLI entry point and application bootstrap for monitor-tray."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
from typing import Callable, Sequence

from monitor_tray import __app_name__, __version__
from monitor_tray.ddc import create_backend

logger = logging.getLogger(__name__)


def default_instance_socket_name() -> str:
    """Return a per-user local IPC socket name for single-instance enforcement."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"monitor-tray-{uid}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="monitor-tray",
        description="Linux notification tray app to control external monitor brightness and contrast via DDC/CI.",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "ddcutil", "i2c", "demo"),
        default="auto",
        help="DDC/CI backend to use (default: auto — prefers ddcutil, falls back to direct /dev/i2c-*).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run with simulated dual monitors (shorthand for --backend demo).",
    )
    parser.add_argument(
        "--show",
        action="store_true",
        help="Open the brightness & contrast popup immediately on launch.",
    )
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="Print Linux DDC/CI environment diagnostics and detected monitors, then exit.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable verbose debug logging.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def run_diagnostics(backend_name: str) -> int:
    """Print diagnostics and detected monitor readings directly to stdout."""
    backend = create_backend(backend_name)
    error: Exception | None = None
    monitors = []
    try:
        monitors = backend.detect_monitors()
    except Exception as exc:
        error = exc
    diag = backend.diagnostics()

    print(f"=== {__app_name__} v{__version__} Diagnostics ===")
    print(diag.format_text())
    print("")
    if error is not None:
        print(f"Monitor detection failed: {error}", file=sys.stderr)
        return 1
    if monitors:
        print(f"Detected {len(monitors)} DDC/CI monitor(s):")
        for idx, mon in enumerate(monitors, start=1):
            b_str = f"{mon.brightness}%" if mon.supports_brightness and mon.brightness is not None else "N/A"
            c_str = f"{mon.contrast}%" if mon.supports_contrast and mon.contrast is not None else "N/A"
            print(
                f"  {idx}. {mon.name} [{mon.bus_label}] — Brightness: {b_str}, Contrast: {c_str} "
                f"(backend: {mon.backend_name})"
            )
    else:
        print("Detected 0 DDC/CI monitors.")
    return 0


def create_single_instance_guard(server_name: str | None = None):
    """Create a Qt QLocalServer/QLocalSocket single-instance guard."""
    from PySide6.QtCore import QObject, Signal
    from PySide6.QtNetwork import QLocalServer, QLocalSocket

    class SingleInstanceGuard(QObject):
        """Ensures only one monitor-tray daemon runs per user and forwards activate requests."""

        activated = Signal(str)

        def __init__(self, name: str, parent: QObject | None = None) -> None:
            super().__init__(parent)
            self._name = name
            self._server: QLocalServer | None = None

        @property
        def server_name(self) -> str:
            return self._name

        def notify_existing(self, command: str = "show", timeout_ms: int = 250) -> bool:
            """If an existing instance is listening, send it a command and return True."""
            sock = QLocalSocket()
            sock.connectToServer(self._name)
            if not sock.waitForConnected(timeout_ms):
                return False
            payload = (command.strip() + "\n").encode("utf-8")
            sock.write(payload)
            sock.flush()
            sock.waitForBytesWritten(timeout_ms)
            sock.disconnectFromServer()
            return True

        def try_acquire(self, command_if_running: str = "show") -> bool:
            """Acquire the primary instance lock, or notify the running instance and return False."""
            if self.notify_existing(command_if_running):
                return False

            # Clean up any stale socket left by an ungraceful crash (e.g., SIGKILL)
            QLocalServer.removeServer(self._name)
            server = QLocalServer(self)
            server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            if not server.listen(self._name):
                # Another instance may have won a concurrent startup race
                if self.notify_existing(command_if_running):
                    return False
                logger.warning(
                    "Could not bind single-instance socket %r: %s",
                    self._name,
                    server.errorString(),
                )
                return True

            server.newConnection.connect(self._on_new_connection)
            self._server = server
            return True

        def _on_new_connection(self) -> None:
            if self._server is None:
                return
            while self._server.hasPendingConnections():
                client = self._server.nextPendingConnection()
                if client is None:
                    continue
                client.readyRead.connect(self._on_client_ready_read)
                client.disconnected.connect(client.deleteLater)
                if client.bytesAvailable() > 0:
                    self._read_client(client)

        def _on_client_ready_read(self) -> None:
            sender = self.sender()
            if isinstance(sender, QLocalSocket):
                self._read_client(sender)

        def _read_client(self, client: QLocalSocket) -> None:
            raw = bytes(client.readAll()).decode("utf-8", errors="ignore").strip()
            if raw:
                self.activated.emit(raw)
            client.disconnectFromServer()
            if client.state() == QLocalSocket.LocalSocketState.UnconnectedState:
                client.deleteLater()

        def close(self) -> None:
            if self._server is not None:
                self._server.close()
                self._server.deleteLater()
                self._server = None
                QLocalServer.removeServer(self._name)

    return SingleInstanceGuard(server_name or default_instance_socket_name())


def install_signal_handlers(on_quit: Callable[[], None]) -> Callable[[], None]:
    """Install deadlock-free SIGINT/SIGTERM handlers bridged onto the Qt event loop.

    Never calls Qt GUI or lock-acquiring shutdown code directly inside a POSIX signal
    handler; instead uses `signal.set_wakeup_fd` + `QSocketNotifier` so the quit callback
    always executes cleanly on the main Qt event loop with zero idle timer wakeups.
    """
    from PySide6.QtCore import QSocketNotifier

    rsock, wsock = socket.socketpair()
    rsock.setblocking(False)
    wsock.setblocking(False)

    received: list[int] = []
    quit_dispatched = False

    def _posix_handler(signum: int, _frame: object) -> None:
        received.append(signum)

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _posix_handler)
    signal.signal(signal.SIGTERM, _posix_handler)
    prev_wakeup_fd = signal.set_wakeup_fd(wsock.fileno(), warn_on_full_buffer=False)

    notifier = QSocketNotifier(rsock.fileno(), QSocketNotifier.Type.Read)

    def _on_signal_ready(_fd: int = 0) -> None:
        nonlocal quit_dispatched
        try:
            while rsock.recv(64):
                pass
        except BlockingIOError:
            pass
        if received and not quit_dispatched:
            quit_dispatched = True
            logger.info("Received signal %s; shutting down cleanly.", received[-1])
            on_quit()

    notifier.activated.connect(_on_signal_ready)

    def _cleanup() -> None:
        notifier.setEnabled(False)
        try:
            notifier.activated.disconnect(_on_signal_ready)
        except (RuntimeError, TypeError):
            pass
        try:
            signal.set_wakeup_fd(prev_wakeup_fd)
        except (ValueError, OSError):
            pass
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        rsock.close()
        wsock.close()

    return _cleanup


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    backend_kind = "demo" if args.demo else args.backend
    if args.diagnose:
        return run_diagnostics(backend_kind)

    from PySide6.QtWidgets import QApplication

    from monitor_tray.controller import MonitorController
    from monitor_tray.ui.tray import MonitorTrayApp

    qt_argv = [sys.argv[0], *argv] if argv is not None else list(sys.argv)
    app = QApplication(qt_argv)
    app.setApplicationName(__app_name__)
    app.setApplicationVersion(__version__)
    app.setDesktopFileName("monitor-tray")
    app.setQuitOnLastWindowClosed(False)

    guard = create_single_instance_guard()
    if not guard.try_acquire(command_if_running="show"):
        logger.info("Another monitor-tray instance is already running; focusing existing instance.")
        return 0

    backend = create_backend(backend_kind)
    controller = MonitorController(backend)
    tray_app = MonitorTrayApp(controller, app=app)
    guard.activated.connect(lambda _cmd: tray_app.show_popup())

    cleanup_signals = install_signal_handlers(tray_app.quit)

    try:
        tray_app.start(show_popup=args.show)
        return app.exec()
    finally:
        cleanup_signals()
        guard.close()
        controller.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
