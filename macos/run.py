"""Runs sharp-search natively on macOS, without Docker, leaving src/server.py and src/fetch.py unchanged.

build.sh lays this out as <prefix>/app/run.py beside <prefix>/app/server.py and fetch.py, with
SearXNG in <prefix>/searxng. What this launcher changes, at start:
- server.SEARXNG points at that SearXNG, with its settings file and the image's granian settings.
- server.SEARXNG_PORT is a free port, and the temp folder (where SearXNG keeps its caches and
  clears them at start) is one per server, so several Claude sessions each run their own, as each
  container had its own network and disk.
- fetch.run_scripts runs the bot-check sandbox without `ulimit -d`, which macOS refuses and would
  otherwise make every bot check fail without a word. Its memory is watched instead (see below).
- SearXNG is stopped and the temp folder removed when the server ends, and a guard process stops
  SearXNG even when the server is killed outright. In Docker the container did that.
"""

import ctypes
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time


def guard(owner, command):
    """Runs SearXNG and stops it when the server that started it is gone, even if it was killed
    without a chance to clean up (kill -9, a crash). In Docker the container went with it."""
    engine = subprocess.Popen(command, stdin=subprocess.DEVNULL)

    def end(*_):
        if engine.poll() is None:
            engine.terminate()
            try:
                engine.wait(5)
            except subprocess.TimeoutExpired:
                engine.kill()
        # The server's temp folder (see SESSION_TMP below), which a killed server leaves behind.
        folder = os.environ.get("TMPDIR", "").rstrip("/")
        if os.path.basename(folder).startswith("sharp-search-"):
            shutil.rmtree(folder, ignore_errors=True)
        os._exit(0)

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, end)
    while engine.poll() is None:
        if os.getppid() != owner:
            end()
        time.sleep(0.5)
    os._exit(engine.returncode or 0)


if __name__ == "__main__" and sys.argv[1:2] == ["--guard"]:
    guard(int(sys.argv[2]), sys.argv[3:])

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
os.environ.setdefault("SEARXNG_SETTINGS_PATH", os.path.join(ROOT, "searxng", "settings.yml"))
# The image's Dockerfile sets these for granian, which serves SearXNG.
for key, value in {
    "GRANIAN_INTERFACE": "wsgi",
    "GRANIAN_WEBSOCKETS": "false",
    "GRANIAN_BLOCKING_THREADS": "4",
    "GRANIAN_BLOCKING_THREADS_IDLE_TIMEOUT": "5m",
    "GRANIAN_WORKERS_KILL_TIMEOUT": "3s",
    "GRANIAN_PROCESS_NAME": "sharp-search-searxng",
}.items():
    os.environ.setdefault(key, value)
# SearXNG keeps its caches in the temp folder and clears them at every start, so each server gets
# its own, as each container had its own disk.
SESSION_TMP = tempfile.mkdtemp(prefix="sharp-search-")
os.environ["TMPDIR"] = SESSION_TMP
sys.path.insert(0, HERE)

import fetch  # noqa: E402
import server  # noqa: E402

server.SEARXNG = os.path.join(ROOT, "searxng")
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    server.SEARXNG_PORT = probe.getsockname()[1]


# macOS doesn't enforce RLIMIT_DATA, and typed arrays live outside the V8 heap cap, so the sandbox's
# memory is watched instead: it is killed past fetch.CHALLENGE_KB of resident memory.
libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
PROC_PIDTASKINFO = 4


def resident_bytes(pid):
    info = (ctypes.c_uint64 * 12)()  # struct proc_taskinfo starts with virtual, then resident size
    if libproc.proc_pidinfo(pid, PROC_PIDTASKINFO, ctypes.c_uint64(0), info, ctypes.sizeof(info)) <= 0:
        return 0
    return info[1]


def run_scripts(address, html):
    """fetch.run_scripts without `ulimit -d`, which macOS refuses: same result, same limits."""
    data = json.dumps({"url": address, "html": html}).encode()
    try:
        child = subprocess.Popen([fetch.CHALLENGE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception:
        return None
    result = {}
    talker = threading.Thread(target=lambda: result.setdefault("out", child.communicate(data)[0]), daemon=True)
    talker.start()
    deadline = time.monotonic() + fetch.CHALLENGE_SECONDS
    stopped = False
    while talker.is_alive():
        if time.monotonic() > deadline or resident_bytes(child.pid) > fetch.CHALLENGE_KB << 10:
            child.kill()
            stopped = True
            break
        talker.join(0.02)
    talker.join(5)
    if stopped or child.returncode != 0 or "out" not in result:
        return None
    try:
        step = json.loads(result["out"])
    except Exception:
        return None
    return step if isinstance(step, dict) else None


fetch.run_scripts = run_scripts


def start_engine():
    """server.start_engine, with SearXNG started under a guard (see guard below)."""
    with server.engine_lock:
        if server.engine is None or server.engine.poll() is not None:
            env = {**os.environ, "GRANIAN_HOST": "127.0.0.1", "GRANIAN_PORT": str(server.SEARXNG_PORT), "SEARXNG_SECRET": secrets.token_hex(32)}
            command = [sys.executable, os.path.abspath(__file__), "--guard", str(os.getpid()), f"{server.SEARXNG}/.venv/bin/granian", "searx.webapp:app"]
            server.engine = subprocess.Popen(command, cwd=server.SEARXNG, env=env, stdin=subprocess.DEVNULL)


server.start_engine = start_engine


def stop_engine():
    engine = server.engine
    if engine is not None and engine.poll() is None:
        engine.terminate()  # the guard, which stops SearXNG within GRANIAN_WORKERS_KILL_TIMEOUT
        try:
            engine.wait(10)
        except subprocess.TimeoutExpired:
            engine.kill()
    shutil.rmtree(SESSION_TMP, ignore_errors=True)


def stop(*_):
    stop_engine()
    os._exit(0)


class Signals:
    """server.main() would install its own SIGTERM handler, which exits without stopping SearXNG."""

    def __getattr__(self, name):
        return getattr(signal, name)

    @staticmethod
    def signal(*_):
        return None


if __name__ == "__main__":
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, stop)
    server.signal = Signals()
    try:
        server.main()
    finally:
        stop_engine()
