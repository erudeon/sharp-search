"""Runs sharp-search natively on macOS, without Docker, leaving src/server.py and src/fetch.py unchanged.

build.sh lays this out as <release>/app/run.py beside <release>/app/server.py and fetch.py, with
SearXNG in <release>/searxng. What this launcher changes, at start:
- server.SEARXNG points at that SearXNG, with its settings file and the image's granian settings.
- SearXNG gets a free port at each start, and the temp folder (where SearXNG keeps its caches and
  clears them at start) is one per server, so several Claude sessions each run their own, as each
  container had its own network and disk.
- fetch.run_scripts runs the bot-check sandbox without `ulimit -d`, which macOS refuses and would
  otherwise make every bot check fail without a word. Its CPU time is limited instead, and its
  memory watched (see run_scripts).
- SearXNG and any sandbox still running are stopped, and the temp folder removed, when the server
  ends. A guard process does it for SearXNG even when the server is killed outright, and the
  sandbox's CPU limit ends it by itself. In Docker the container did all of that.
- --http is refused: server.py would listen on every network interface of the Mac, which the
  container's port publishing kept to localhost.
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
    """Runs SearXNG and stops it, workers included, when it ends or when the server that started it
    is gone, even if that server was killed without a chance to clean up (kill -9, a crash). The
    server starts the guard in a process group of its own, which SearXNG shares."""
    state = {"engine": None, "ending": False}

    def end(*_):
        if state["ending"]:
            return
        state["ending"] = True
        engine = state["engine"]
        if engine is not None and engine.poll() is None:
            engine.terminate()
            try:
                engine.wait(5)
            except subprocess.TimeoutExpired:
                pass
        # The server's temp folder (see SESSION_TMP below), which a killed server leaves behind.
        folder = os.environ.get("TMPDIR", "").rstrip("/")
        if os.path.basename(folder).startswith("sharp-search-"):
            shutil.rmtree(folder, ignore_errors=True)
        if os.getpgrp() == os.getpid():  # only the group the server started for this guard
            os.killpg(0, signal.SIGKILL)  # what is left of SearXNG's workers, and the guard itself
        os._exit(0)

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, end)
    state["engine"] = subprocess.Popen(command, stdin=subprocess.DEVNULL)
    while state["engine"].poll() is None and os.getppid() == owner:
        time.sleep(0.5)
    end()
    os._exit(0)  # only if a signal's end() is already finishing


if __name__ == "__main__" and sys.argv[1:2] == ["--guard"]:
    guard(int(sys.argv[2]), sys.argv[3:])

# Claude starts this through the `current` link. Run on the release's own venv instead, so a running
# server keeps its packages too when build.sh points `current` at a new release.
if __name__ == "__main__" and os.path.realpath(sys.prefix) != sys.prefix:
    own = os.path.join(os.path.realpath(sys.prefix), "bin", "python")
    os.execv(own, [own, os.path.realpath(__file__), *sys.argv[1:]])

if __name__ == "__main__" and "--http" in sys.argv[1:]:
    sys.exit("sharp-search on macOS serves stdio only: --http would listen on every network interface.")

# realpath, not abspath: Claude starts this through the `current` link, and a running server must
# keep using its own release when build.sh points `current` at a new one.
HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
# Set, not defaulted: the container ignored the host's environment, and so does this.
os.environ.update({
    "SEARXNG_SETTINGS_PATH": os.path.join(ROOT, "searxng", "settings.yml"),
    # The image's Dockerfile sets these for granian, which serves SearXNG.
    "GRANIAN_INTERFACE": "wsgi",
    "GRANIAN_WEBSOCKETS": "false",
    "GRANIAN_BLOCKING_THREADS": "4",
    "GRANIAN_BLOCKING_THREADS_IDLE_TIMEOUT": "5m",
    "GRANIAN_WORKERS_KILL_TIMEOUT": "3s",
    "GRANIAN_PROCESS_NAME": "sharp-search-searxng",
})
# SearXNG keeps its caches in the temp folder and clears them at every start, so each server gets
# its own, as each container had its own disk.
SESSION_TMP = tempfile.mkdtemp(prefix="sharp-search-")
os.environ["TMPDIR"] = SESSION_TMP
sys.path.insert(0, HERE)

import fetch  # noqa: E402
import server  # noqa: E402

server.SEARXNG = os.path.join(ROOT, "searxng")


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def start_engine():
    """server.start_engine, with SearXNG under a guard (see guard above) and on a fresh free port at
    each start, so a port taken in the meantime costs one failed search, not all of them."""
    with server.engine_lock:
        if server.engine is None or server.engine.poll() is not None:
            if server.engine is not None:
                kill_group(server.engine.pid)  # what a guard killed outright left of SearXNG
            server.SEARXNG_PORT = free_port()
            env = {**os.environ, "GRANIAN_HOST": "127.0.0.1", "GRANIAN_PORT": str(server.SEARXNG_PORT), "SEARXNG_SECRET": secrets.token_hex(32)}
            command = [sys.executable, os.path.realpath(__file__), "--guard", str(os.getpid()), f"{server.SEARXNG}/.venv/bin/granian", "searx.webapp:app"]
            server.engine = subprocess.Popen(command, cwd=server.SEARXNG, env=env, stdin=subprocess.DEVNULL, start_new_session=True)


server.start_engine = start_engine


def kill_group(guard_pid):
    """SIGKILLs a guard's process group: the guard and its SearXNG. The group outlives its leader."""
    try:
        os.killpg(guard_pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


# The container capped the sandbox with `ulimit -d` (RLIMIT_DATA), which macOS refuses. In its place:
# - A CPU-time limit (`ulimit -t`, which macOS enforces) ends a sandbox that outlives its server
#   (kill -9, a crash).
# - V8's heap is capped at build (--max-old-space-size=400), but typed arrays live outside it, so the
#   sandbox's physical footprint is watched and it is killed past CHALLENGE_FOOTPRINT. A heavy real
#   page peaks near 420 MB (the heap cap and the runtime), so this lets real pages through.
CHALLENGE_FOOTPRINT = 512 << 20
libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
RUSAGE_INFO_V0 = 0
PHYS_FOOTPRINT = 9  # struct rusage_info_v0: a 16-byte uuid, then uint64s; ri_phys_footprint is at byte 72
sandboxes = set()
sandboxes_lock = threading.Lock()


def footprint(pid):
    info = (ctypes.c_uint64 * 32)()
    if libproc.proc_pid_rusage(pid, RUSAGE_INFO_V0, info) != 0:
        return 0
    return info[PHYS_FOOTPRINT]


def run_scripts(address, html):
    """fetch.run_scripts without `ulimit -d`, which macOS refuses: same result, same time limit."""
    data = json.dumps({"url": address, "html": html}).encode()
    try:
        # As upstream, a shell sets the limit and becomes the sandbox, so its pid is the sandbox's.
        # CPU time counts V8's garbage-collector threads too (measured up to 1.4 times the wall time),
        # so the CPU limit is loose; the wall-clock deadline below governs normal runs.
        command = ["/bin/sh", "-c", f'ulimit -t {fetch.CHALLENGE_SECONDS * 3} && exec "$0"', fetch.CHALLENGE]
        child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except Exception:
        return None
    with sandboxes_lock:
        sandboxes.add(child)
    try:
        result = {}
        talker = threading.Thread(target=lambda: result.setdefault("out", child.communicate(data)[0]), daemon=True)
        talker.start()
        deadline = time.monotonic() + fetch.CHALLENGE_SECONDS
        stopped = False
        while talker.is_alive():
            if time.monotonic() > deadline or footprint(child.pid) > CHALLENGE_FOOTPRINT:
                child.kill()
                stopped = True
                break
            talker.join(0.02)
        talker.join(5)
    finally:
        with sandboxes_lock:
            sandboxes.discard(child)
    if stopped or child.returncode != 0 or "out" not in result:
        return None
    try:
        step = json.loads(result["out"])
    except Exception:
        return None
    return step if isinstance(step, dict) else None


fetch.run_scripts = run_scripts


def stop_engine():
    with sandboxes_lock:
        for child in sandboxes:
            child.kill()
    engine = server.engine
    if engine is not None and engine.poll() is None:
        engine.terminate()  # the guard, which stops SearXNG within GRANIAN_WORKERS_KILL_TIMEOUT
        try:
            engine.wait(10)
        except subprocess.TimeoutExpired:
            pass
    if engine is not None:
        kill_group(engine.pid)  # anything left, also when the guard itself was killed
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
