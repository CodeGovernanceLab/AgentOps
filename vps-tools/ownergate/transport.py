"""Telegram client, systemd/runner Box controller, card text validator, and Unix socket RPC."""

import json
import os
import pwd
import re
import secrets
import select
import socket
import string
import struct
import subprocess
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path

FIELDS = {"title": ("", 30), "do": ("要做什么", 150), "why": ("为什么", 100), "worst": ("最坏情况", 100)}
MAX_RESULT = 100
CODE_RE = re.compile(
    r"`|(?<!\w)--?[a-z]|\w=\w|\b(?=\w*\d)[0-9a-f]{7,40}\b|\w\.(?:ya?ml|json|toml|py|m?js|ts|sh|md|txt|conf)\b|https?://",
    re.I,
)
MAX_MESSAGE = 1_000_000

CONFIG_DIR = Path(os.environ.get("OWNERGATE_CONFIG", "/etc/ownergate"))
STATE_DIR = Path(os.environ.get("OWNERGATE_STATE", "/var/lib/ownergate"))
API_BASE = os.environ.get("OWNERGATE_API", "https://api.telegram.org")
BOX_USER = os.environ.get("OWNERGATE_BOX_USER", "ownerbox")
DESKTOP_UNIT = os.environ.get("OWNERGATE_DESKTOP_UNIT", "ownerbox-desktop.service")
RUNNER_SOCKET = os.environ.get("OWNERGATE_RUNNER", "/run/ownerbox/run.sock")


def log(message):
    print(message, flush=True)


def text_problem(name, text, longest):
    """Return why this text cannot go on a card for the Owner, or None."""
    if not isinstance(text, str) or not text.strip():
        return f"{name} is empty"
    if len(text) > longest:
        return f"{name} is longer than {longest} characters"
    for char in text:
        if char not in "\n\t" and unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs", "Cn"):
            return f"{name} contains an invisible character (U+{ord(char):04X})"
    if len(re.findall(r"[\u4e00-\u9fff]", text)) < max(2, len(re.findall(r"[A-Za-z]", text))):
        return f"{name} must be plain Chinese; at most a product or repository name may stay in English"
    if CODE_RE.search(text):
        return f"{name} contains code (file name, option, commit, link); say in plain words what it does"
    return None


def build_message(owner_id, text, rows=()):
    """Build a Telegram HTML message payload with optional inline keyboard rows."""
    params = {
        "chat_id": owner_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if rows:
        params["reply_markup"] = {
            "inline_keyboard": [
                [
                    {"text": label, "url" if target.startswith("https://") else "callback_data": target}
                    for label, target in row
                ]
                for row in rows
            ]
        }
    return params


class Telegram:
    def __init__(self, token):
        self._base = f"{API_BASE}/bot{token}/"

    def call(self, method, timeout=15, **params):
        request = urllib.request.Request(
            self._base + method,
            data=json.dumps(params).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)["result"]

    def updates(self, offset, wait=20):
        request = urllib.request.Request(
            self._base + "getUpdates",
            data=json.dumps({
                "offset": offset,
                "timeout": wait,
                "allowed_updates": ["message", "callback_query"],
            }).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=wait + 10) as response:
            return json.load(response)["result"]


class Box:
    """The full-credential account, driven through systemd."""

    def __init__(self):
        self.user = pwd.getpwnam(BOX_USER)

    def _run(self, *command, **kwargs):
        return subprocess.run(command, capture_output=True, text=True, timeout=60, **kwargs)

    def _runner_rpc(self, payload, timeout=15):
        with socket.socket(socket.AF_UNIX) as runner:
            runner.settimeout(timeout)
            runner.connect(RUNNER_SOCKET)
            runner.sendall(json.dumps(payload).encode() + b"\n")
            return json.loads(runner.recv(200) or b"{}")

    def new_vnc_password(self):
        alphabet = string.ascii_letters + string.digits
        password = "".join(secrets.choice(alphabet) for _ in range(8))
        hashed = subprocess.run(
            ["vncpasswd", "-f"], input=(password + "\n").encode(),
            capture_output=True, check=True, timeout=15,
        ).stdout
        directory = STATE_DIR / "vnc"
        directory.mkdir(mode=0o700, exist_ok=True)
        os.chown(directory, self.user.pw_uid, self.user.pw_gid)
        target = directory / "passwd"
        target.unlink(missing_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(descriptor, "wb") as handle:
            os.fchown(handle.fileno(), self.user.pw_uid, self.user.pw_gid)
            handle.write(hashed)
        return password

    def address(self):
        result = self._run("tailscale", "ip", "-4")
        return result.stdout.strip().splitlines()[0] if result.stdout.strip() else ""

    def open(self):
        """Start the lightweight ownerbox runner unit (GUI/Chrome starts lazily on demand)."""
        started = self._run("systemctl", "start", DESKTOP_UNIT)
        if started.returncode:
            raise RuntimeError("runner did not start")
        for _ in range(100):
            if os.path.exists(RUNNER_SOCKET):
                return True
            time.sleep(0.1)
        raise RuntimeError("runner is not ready")

    def start_gui(self):
        """Create a fresh VNC password and ask runner.py to start VNC + desktop + Chrome."""
        password = self.new_vnc_password()
        if not self._runner_rpc({"gui": True}, timeout=30).get("gui"):
            raise RuntimeError("desktop GUI did not start")
        return password

    def end_task(self, task_id):
        """Stop every program of one task; True when none is left."""
        return bool(self._runner_rpc({"end": task_id}, timeout=15).get("ended"))

    def task_alive(self, task_id):
        """Return True if any background process still carries this task id."""
        return bool(self._runner_rpc({"alive": task_id}, timeout=10).get("alive"))

    def processes(self):
        return self._run("pgrep", "-u", str(self.user.pw_uid)).stdout.split()

    def close(self):
        self._run("systemctl", "stop", DESKTOP_UNIT)
        for _ in range(10):
            if not self.processes():
                break
            self._run("pkill", "-KILL", "-u", str(self.user.pw_uid))
            time.sleep(0.3)
        (STATE_DIR / "vnc" / "passwd").unlink(missing_ok=True)
        return not self.processes()


def read_message(connection):
    data, descriptors = b"", []
    while not data.endswith(b"\n") and len(data) < MAX_MESSAGE:
        chunk, received, _, _ = socket.recv_fds(connection, 65536, 3)
        descriptors += received
        if not chunk:
            break
        data += chunk
    return data, descriptors


def run_command(gate, connection, message, descriptors):
    argv = message["argv"]
    if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
        return {"error": "bad request"}
    if len(descriptors) != 3:
        return {"error": "bad request"}
    task_id = message["id"]
    ok, err = gate.begin_command(task_id, argv)
    if not ok:
        return {"error": err}
    try:
        with socket.socket(socket.AF_UNIX) as runner:
            runner.settimeout(10)
            runner.connect(RUNNER_SOCKET)
            line = json.dumps({"task": task_id, "argv": argv, "cwd": message.get("cwd")}).encode() + b"\n"
            sent = socket.send_fds(runner, [line], descriptors)
            runner.sendall(line[sent:])
            while True:
                ready, _, _ = select.select([runner, connection], [], [])
                if connection in ready:
                    return {"error": "client went away"}
                reply = runner.recv(200)
                if reply and gate.allows(task_id):
                    return json.loads(reply)
                return {"error": "stopped, the task has ended and is locked"}
    finally:
        gate.end_command(task_id)


def answer(gate, connection, line, descriptors):
    try:
        message = json.loads(line)
        operation = message["op"]
        if operation == "ask":
            return gate.request(message["fields"], tier=message.get("tier"))
        if operation == "status":
            return gate.status(message.get("id"))
        if operation == "done":
            return gate.finish(message["id"], message.get("result"))
        if operation == "run":
            return run_command(gate, connection, message, descriptors)
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    return {"error": "bad request"}


def serve_one(gate, connection, allowed_uids):
    descriptors = []
    with connection:
        try:
            connection.settimeout(10)
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", credentials)[1] not in allowed_uids:
                return
            line, descriptors = read_message(connection)
            reply = answer(gate, connection, line, descriptors)
            connection.sendall(json.dumps(reply).encode() + b"\n")
        except Exception as error:
            log(f"request failed: {type(error).__name__}")
        finally:
            for descriptor in descriptors:
                os.close(descriptor)


def serve_requests(gate, server, allowed_uids):
    while True:
        connection, _ = server.accept()
        threading.Thread(target=serve_one, args=(gate, connection, allowed_uids), daemon=True).start()


def ticker(gate):
    while True:
        time.sleep(3)
        try:
            gate.tick()
        except Exception as error:
            log(f"tick failed: {type(error).__name__}")


def poll(gate, telegram):
    offset = 0
    while True:
        try:
            for update in telegram.updates(offset):
                offset = update["update_id"] + 1
                gate.handle_update(update)
        except Exception as error:
            log(f"poll failed: {type(error).__name__}")
            time.sleep(5)


def serve_forever(gate, telegram, socket_path, dev_user):
    dev = pwd.getpwnam(dev_user)
    Path(socket_path).unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX)
    server.bind(socket_path)
    os.chown(socket_path, 0, dev.pw_gid)
    os.chmod(socket_path, 0o660)
    server.listen(32)
    threading.Thread(target=serve_requests, args=(gate, server, {0, dev.pw_uid}), daemon=True).start()
    threading.Thread(target=ticker, args=(gate,), daemon=True).start()
    log("ready, locked")
    poll(gate, telegram)
    return 0


def pair(telegram, seconds=900):
    code = secrets.token_hex(4)
    log(f"Send this message to the bot from the Owner's Telegram account: /pair {code}")
    offset, end = 0, time.time() + seconds
    while time.time() < end:
        for update in telegram.updates(offset, wait=20):
            offset = update["update_id"] + 1
            message = update.get("message") or {}
            sender = message.get("from", {}).get("id")
            private = message.get("chat", {}).get("id") == sender
            if private and (message.get("text") or "").strip() == f"/pair {code}":
                (CONFIG_DIR / "config.json").write_text(json.dumps({"owner_id": sender}))
                telegram.updates(offset, wait=1)
                telegram.call("sendMessage", chat_id=sender, text="✅ 已绑定，只有你能授权。")
                log("paired")
                return 0
    log("pairing timed out")
    return 1
