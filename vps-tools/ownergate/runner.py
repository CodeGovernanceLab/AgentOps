#!/usr/bin/env python3
"""Runs approved commands as the full-credential account.

Lives inside ownerbox-desktop.service, so locking the account ends it and every command.
Only the gate can reach the socket: its folder belongs to ownerbox with mode 0700.

Several tasks share the account. Each program carries its task id in the environment, so
one task can be ended together with everything it left in the background. The X11 desktop
and Chrome are started lazily on demand via {"gui": true} without OWNER_REQUEST_ID.
"""

import json
import os
import select
import signal
import socket
import subprocess
import threading
import time
import urllib.request

SOCKET_PATH = os.path.join(os.environ["XDG_RUNTIME_DIR"], "run.sock")
HOME = os.environ["HOME"]
LIB = os.environ.get("LIB", os.path.dirname(os.path.realpath(__file__)))
CDP_VERSION_URL = os.environ.get("OWNERBOX_CDP_URL", "http://localhost:9222/json/version")
MARK = "OWNER_REQUEST_ID"
starting = threading.Lock()
gui_lock = threading.Lock()
gui_proc = None
ended = set()


def read_message(connection):
    data, descriptors = b"", []
    while not data.endswith(b"\n"):
        chunk, received, _, _ = socket.recv_fds(connection, 65536, 3)
        descriptors += received
        if not chunk:
            break
        data += chunk
    return json.loads(data), descriptors


def start(message, descriptors):
    stdin, stdout, stderr = descriptors
    folder = os.path.join(HOME, "work", message.get("cwd") or "")
    try:
        with starting:
            if message["task"] in ended:
                return None
            return subprocess.Popen(
                message["argv"], cwd=folder, stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True,
                env={**os.environ, MARK: message["task"]},
            )
    except OSError as error:
        os.write(stderr, f"{message['argv'][0]}: {error.strerror}\n".encode())
        return None


def _wait_for_cdp(attempts=10):
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(CDP_VERSION_URL, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def ensure_gui():
    """Start VNC + noVNC + openbox + Chrome lazily (idempotent)."""
    global gui_proc
    with gui_lock:
        if gui_proc is not None and gui_proc.poll() is None and os.path.exists("/tmp/.X11-unix/X1"):
            return True
        script = os.path.join(LIB, "start-gui.sh")
        env = {k: v for k, v in os.environ.items() if k != MARK}
        gui_proc = subprocess.Popen(
            ["/bin/bash", script],
            cwd=HOME,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
        ready = False
        for _ in range(60):
            if os.path.exists("/tmp/.X11-unix/X1"):
                ready = True
                break
            if gui_proc.poll() is not None:
                return False
            time.sleep(0.2)
        if not ready:
            return False
        _wait_for_cdp()
        return True


def marked(task_id):
    """Process ids that carry this task id."""
    wanted, found = f"{MARK}={task_id}".encode(), []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/environ", "rb") as handle:
                    if wanted in handle.read().split(b"\0"):
                        found.append(int(name))
            except OSError:
                pass
    return found


def end(task_id):
    with starting:
        ended.add(task_id)
    for _ in range(50):
        left = marked(task_id)
        if not left:
            return True
        for pid in left:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.1)
    return False


def handle(connection):
    descriptors = []
    with connection:
        try:
            message, descriptors = read_message(connection)
            if "end" in message:
                connection.sendall(json.dumps({"ended": end(message["end"])}).encode())
                return
            if "alive" in message:
                connection.sendall(json.dumps({"alive": bool(marked(message["alive"]))}).encode())
                return
            if message.get("gui"):
                connection.sendall(json.dumps({"gui": ensure_gui()}).encode())
                return
            process = start(message, descriptors)
        finally:
            for descriptor in descriptors:
                os.close(descriptor)
        if process is None:
            connection.sendall(b'{"exit": 127}')
            return
        while process.poll() is None:
            if select.select([connection], [], [], 0.1)[0]:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                return
        code = process.returncode
        connection.sendall(json.dumps({"exit": code if code >= 0 else 128 - code}).encode())


def main():
    os.makedirs(os.path.join(HOME, "work"), exist_ok=True)
    try:
        os.unlink(SOCKET_PATH)
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX)
    server.bind(SOCKET_PATH)
    server.listen(32)
    while True:
        connection, _ = server.accept()
        threading.Thread(target=handle, args=(connection,), daemon=True).start()


if __name__ == "__main__":
    main()
