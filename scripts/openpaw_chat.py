#!/usr/bin/env python3
"""Standalone OpenPaw chat client (SemiFin workspace) — Discord-style terminal chat.

Talks to the OpenPaw AI assistant (NORI) local chat server on raspi0-opeter
(127.0.0.1:8765 there) through an SSH tunnel; this workspace's local side of
the tunnel is TCP 18765 by default. Fully self-contained: no imports or state
from the openpaw project, the bot database is not touched. Ported from the
kraken workspace (step S11); the wire protocol is unchanged.

Tunnel handling:
    --tunnel         launch + supervise the SSH tunnel (killed on exit)
    (default)        reuse an already-running tunnel / direct connection

Usage:
    .venv/bin/python scripts/openpaw_chat.py                # reuse existing tunnel
    .venv/bin/python scripts/openpaw_chat.py --tunnel       # create own tunnel
    .venv/bin/python scripts/openpaw_chat.py --host 127.0.0.1 --port 18765

Protocol (newline-delimited JSON), identical to openpaw's local chat:
    client → server: {"text": "..."} | {"cmd": "reset"} | {"cmd": "quit"}
    server → client: {"event": "ready"|"reset", "channel": "local-N"}
                     {"response": "..."} | {"error": "..."}
                     {"event": "bye"}   (after "!quit")
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from rich.console import Console, Group
    from rich.live import Live
    from rich.markdown import Markdown
    from rich.panel import Panel
    from rich.text import Text
except ImportError:
    print("Error: the 'rich' package is required for the Discord-style output.")
    print("Install it with: .venv/bin/pip install rich")
    sys.exit(1)

# Discord-ish palette
BOT_NAME = "OpenPaw"
BOT_EMOJI = "\U0001f415"
BOT_COLOR = "bright_magenta"
_USER_COLOR = "bright_cyan"
_SYSTEM_STYLE = "dim italic"
_INPUT_STYLE = "bright_blue"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
DEFAULT_REMOTE_PORT = 8765
TUNNEL_SSH_HOST = "raspi0-opeter"
SSH_BIN = os.getenv("OPENPAW_SSH_BIN", "ssh")

console = Console()

_pending_image_path: str | None = None


def _timestamp() -> str:
    return f"Today at {datetime.now().strftime('%H:%M')}"


def _print_system(text: str) -> None:
    console.print(Text(f"— {text}", style=_SYSTEM_STYLE))


def _print_bot_message(content: str) -> None:
    header = Text()
    header.append(f"{BOT_EMOJI} ", style=BOT_COLOR)
    header.append(BOT_NAME, style=f"bold {BOT_COLOR}")
    header.append(f"  {_timestamp()}", style="dim")
    body = Markdown(content) if content.strip() else Text("(empty response)")
    console.print(Group(header, body))


def _print_user_message(content: str) -> None:
    header = Text()
    header.append("You", style=f"bold {_USER_COLOR}")
    header.append(f"  {_timestamp()}", style="dim")
    console.print(Group(header, Text(content)))


def _recv_json(sock: socket.socket) -> dict:
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("Connection closed by bot.")
        buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


def _send_json(sock: socket.socket, payload: dict) -> None:
    sock.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))


CONN_WAIT_S = 5.0  # ssh on this network can take ~3s to establish the listener


class SshTunnel:
    """Owns a child `ssh -N -L port:host:port ssh_host` process."""

    def __init__(self, ssh_host: str, local_port: int, remote_port: int) -> None:
        self.ssh_host = ssh_host
        self.local_port = local_port
        self.remote_port = remote_port
        self.proc: subprocess.Popen | None = None

    def _wait_listening(self, timeout_s: float) -> bool:
        """Poll until the local listener accepts a TCP connection."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                s = socket.create_connection(("127.0.0.1", self.local_port), timeout=1)
            except OSError:
                time.sleep(0.25)
            else:
                s.close()
                return True
        return False

    def start(self) -> None:
        if self.proc is not None:
            return
        self.proc = subprocess.Popen(
            [
                SSH_BIN,
                "-N",
                "-L",
                f"{self.local_port}:127.0.0.1:{self.remote_port}",
                self.ssh_host,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        if not self._wait_listening(CONN_WAIT_S):
            if self.proc.poll() is not None:
                err = (
                    (self.proc.stderr.read() or b"").decode("utf-8", "replace").strip()
                )
                reason = err or "ssh exited immediately"
            else:
                reason = (
                    f"listener on {self.local_port} did not come up "
                    f"within {CONN_WAIT_S}s"
                )
            raise ConnectionError(f"SSH tunnel to {self.ssh_host} failed: {reason}")

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        except Exception:
            pass
        self.proc = None


def _encode_image_file(path: str) -> str | None:
    p = Path(path).expanduser()
    if not p.is_file():
        return None
    if p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}:
        return None
    try:
        return base64.b64encode(p.read_bytes()).decode("utf-8")
    except Exception:
        return None


def _chat(sock: socket.socket) -> None:
    global _pending_image_path

    ready = _recv_json(sock)
    if ready.get("event") != "ready":
        print(f"Unexpected server message: {ready}")
        return
    channel = ready.get("channel", "local")
    console.print()
    _print_system(
        f"Connected to #{channel} — talking to {BOT_EMOJI} {BOT_NAME}. "
        "/reset to clear history, quit or !quit to leave, /image <path> to attach an image."
    )
    console.print()

    while True:
        try:
            user_input = console.input(
                f"[{_INPUT_STYLE}]Message #{channel} »[/{_INPUT_STYLE}] "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            _send_json(sock, {"cmd": "quit"})
            console.print()
            _print_system("Disconnected. Goodbye!")
            return

        if not user_input:
            continue
        if user_input.lower() in ("quit", "exit"):
            _send_json(sock, {"cmd": "quit"})
            _print_system("Disconnected. Goodbye!")
            return
        if user_input == "/reset":
            _send_json(sock, {"cmd": "reset"})
            try:
                ack = _recv_json(sock)
            except ConnectionError:
                _print_system("Connection lost.")
                return
            if ack.get("event") == "reset":
                _print_system("🧹 Conversation history cleared.")
            else:
                _print_system(f"Unexpected server message: {ack}")
            console.print()
            continue
        if user_input.lower().startswith("/image "):
            path = user_input[len("/image ") :].strip()
            if _encode_image_file(path):
                _pending_image_path = path
                _print_system(f"📎 Image attached: {path}")
            else:
                _print_system(f"⚠️ Could not read image: {path}")
            console.print()
            continue

        _print_user_message(user_input)
        payload: dict = {"text": user_input}
        if _pending_image_path:
            encoded = _encode_image_file(_pending_image_path)
            if encoded:
                payload["images"] = [encoded]
                _print_system("📎 Sending image with message.")
            _pending_image_path = None
        _send_json(sock, payload)

        try:
            with Live(
                Text(f"{BOT_EMOJI} {BOT_NAME} is typing…", style=_SYSTEM_STYLE),
                console=console,
                refresh_per_second=4,
            ) as live:
                reply = _recv_json(sock)
                live.update(Text(""))
        except ConnectionError:
            console.print()
            _print_system("Connection lost — is the bot still running?")
            return

        console.print()
        if "response" in reply:
            _print_bot_message(reply["response"])
        elif "error" in reply:
            console.print(Text(f"⚠️ {reply['error']}", style="bold red"))
        elif reply.get("event") == "bye":
            _print_system("👋 Conversation ended. Goodbye!")
            return
        else:
            _print_system(f"Unexpected server message: {reply}")
        console.print()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Standalone terminal chat with OpenPaw (NORI, the OpenPaw AI on raspi0-opeter).",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="host to connect to (default 127.0.0.1, the tunnel side)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help="local port to connect to (default 18765)",
    )
    parser.add_argument(
        "--tunnel",
        action="store_true",
        help="create + supervise the SSH tunnel "
        f"to {TUNNEL_SSH_HOST} (killed on exit)",
    )
    parser.add_argument(
        "--ssh-host",
        default=TUNNEL_SSH_HOST,
        help=f"ssh host for --tunnel (default {TUNNEL_SSH_HOST})",
    )
    parser.add_argument(
        "--ssh-port",
        type=int,
        default=DEFAULT_REMOTE_PORT,
        help=f"remote port on the bot host (default {DEFAULT_REMOTE_PORT})",
    )
    args = parser.parse_args()

    tunnel: SshTunnel | None = None
    if args.tunnel:
        tunnel = SshTunnel(args.ssh_host, args.port, args.ssh_port)
    remote_port = args.ssh_port

    console.print(
        Panel(
            Text(
                f"{BOT_EMOJI} {BOT_NAME} — local chat (semifin standalone)",
                style=f"bold {BOT_COLOR}",
                justify="center",
            ),
            border_style=BOT_COLOR,
        )
    )

    try:
        if tunnel:
            _print_system(
                f"Opening SSH tunnel {args.port} → "
                f"{args.ssh_host}:127.0.0.1:{remote_port} …"
            )
            tunnel.start()
        try:
            sock = socket.create_connection((args.host, args.port), timeout=5)
        except (ConnectionRefusedError, socket.timeout, OSError) as exc:
            console.print(
                Text(
                    f"Could not connect to {args.host}:{args.port} — {exc}",
                    style="bold red",
                )
            )
            console.print(
                Text(
                    "Is the bot running on the remote host? With --tunnel this "
                    "script manages its own SSH tunnel; otherwise start one "
                    f"yourself: {SSH_BIN} -N -L {args.port}:127.0.0.1:{remote_port} "
                    f"{args.ssh_host} &",
                    style=_SYSTEM_STYLE,
                )
            )
            return 1
        sock.settimeout(None)
        try:
            _chat(sock)
        except (ConnectionError, json.JSONDecodeError) as exc:
            _print_system(f"Disconnected: {exc}")
            return 1
        finally:
            sock.close()
    finally:
        if tunnel:
            tunnel.stop()
            _print_system("SSH tunnel closed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
