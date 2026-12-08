"""Checks a native macOS build of sharp-search against this checkout, offline and then on the live web.

    ~/.local/share/sharp-search/current/searxng/.venv/bin/python macos/check.py [prefix]

prefix defaults to ~/.local/share/sharp-search. Servers are started as Claude starts them, through
<prefix>/current. Takes about a minute and a half. Exits 1 if anything fails.

1. The build: its server.py, fetch.py and run.py are this checkout's.
2. Offline: the repo's tests/test.py with run.py's changes applied. test_query_encoding is left out
   (it expects SearXNG on port 8888; here each start takes a free port), and test_memory_is_limited
   is replaced (it reads ru_maxrss as kilobytes, which macOS reports in bytes).
3. Live: three servers at once, as three Claude sessions run them. Search from each and fetch
   pages; SearXNG killed outright under one of them and started again; a server closed, one
   stopped, one killed outright; a sandbox whose server is killed; --http refused. At the end
   nothing these servers started is still running or on disk.
"""

import filecmp
import glob
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

prefix = os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/.local/share/sharp-search")
current = os.path.join(prefix, "current")
app = os.path.join(current, "app")
python = os.path.join(current, "searxng", ".venv", "bin", "python")
repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
failures = []


def report(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name}{f': {detail}' if detail else ''}", flush=True)
    if not ok:
        failures.append(name)


def processes(word):
    lines = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout.splitlines()
    found = {}
    for line in lines:
        pid, _, command = line.strip().partition(" ")
        if word in command:
            found[pid] = command
    return found


def temp_folders():
    return set(glob.glob(os.path.join(tempfile.gettempdir(), "sharp-search-*")))


sandbox_path = os.path.realpath(os.path.join(app, "challenge"))
searxng_before, sandbox_before, temp_before = processes("sharp-search-searxng"), processes(sandbox_path), temp_folders()

# 1. The build

pairs = [("src/server.py", "server.py"), ("src/fetch.py", "fetch.py"), ("macos/run.py", "run.py")]
different = [ours for ours, built in pairs if not filecmp.cmp(os.path.join(repo, ours), os.path.join(app, built), shallow=False)]
report(f"build {os.path.basename(os.path.realpath(current))} matches this checkout", not different, "" if not different else ", ".join(different) + " differ: run macos/build.sh")

# 2. Offline

own_tmp = os.environ.get("TMPDIR")
sys.path.insert(0, app)
sys.path.insert(0, os.path.join(repo, "tests"))
import run  # noqa: E402  (applies the launcher's changes without starting a server)
import fetch  # noqa: E402
import test  # noqa: E402


class MacMemory(unittest.TestCase):
    def test_memory_is_limited(self):
        # The first is stopped by V8's heap cap, the second (typed arrays, outside it) by run.py's watch.
        for script in ["const kept = []; for (;;) kept.push(new Array(1e6).fill(Math.random()))",
                       "const kept = []; for (;;) kept.push(new Uint8Array(5e7).fill(1))"]:
            with self.subTest(script):
                self.assertFalse(fetch.run_scripts("https://site.test/", f"<script>{script}</script>"))
        # macOS reports bytes. The watch looks every 20 ms, so allow a look's growth past the limit.
        self.assertLess(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, run.CHALLENGE_FOOTPRINT * 1.5)


suite = unittest.TestSuite()
for case in unittest.defaultTestLoader.loadTestsFromModule(test):
    for one in case:
        if one._testMethodName not in {"test_memory_is_limited", "test_query_encoding"}:
            suite.addTest(one)
suite.addTest(MacMemory("test_memory_is_limited"))
result = unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(suite)
report(f"offline tests ({result.testsRun} run)", result.wasSuccessful(), ", ".join(str(t[0]) for t in result.failures + result.errors))
run.stop_engine()
if own_tmp is None:  # the servers started below make their own temp folders
    os.environ.pop("TMPDIR", None)
else:
    os.environ["TMPDIR"] = own_tmp

# 3. Live


def start():
    server = subprocess.Popen([python, os.path.join(app, "run.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    server.calls = 0
    call(server, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "check", "version": "1"}})
    server.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
    server.stdin.flush()
    return server


def call(server, method, params):
    server.calls += 1
    server.stdin.write(json.dumps({"jsonrpc": "2.0", "id": server.calls, "method": method, "params": params}) + "\n")
    server.stdin.flush()
    while True:
        message = json.loads(server.stdout.readline())
        if message.get("id") == server.calls:
            return message


def tool(server, label, name, arguments, expect):
    """Calls a tool and looks for expect in what it returned, past the title and URL lines that
    fetch echoes back."""
    started = time.monotonic()
    answer = call(server, "tools/call", {"name": name, "arguments": arguments}).get("result") or {}
    text = "".join(part.get("text", "") for part in answer.get("content", []))
    body = text.split("\n", 2)[-1] if name == "fetch" else text
    ok = not answer.get("isError") and expect.lower() in body.lower()
    report(label, ok, f"{time.monotonic() - started:.1f}s" if ok else text[:200])


a, b, c = start(), start(), start()
report("tools", [t["name"] for t in call(a, "tools/list", {})["result"]["tools"]] == ["search", "fetch"])
tool(a, "search from server 1", "search", {"query": "sqlite write ahead log"}, "sqlite.org")
tool(b, "search from server 2", "search", {"query": "python asyncio taskgroup"}, "docs.python.org")
tool(c, "search from server 3", "search", {"query": "rust borrow checker"}, "borrow")
tool(c, "fetch Reddit (bot-checked)", "fetch", {"url": "https://www.reddit.com/r/Python/"}, "python")
tool(c, "fetch Wikipedia", "fetch", {"url": "https://en.wikipedia.org/wiki/Amsterdam"}, "capital")

masters = [pid for pid, command in processes("sharp-search-searxng").items() if pid not in searxng_before and "worker" not in command]
report("one SearXNG per server", len(masters) == 3, f"{len(masters)} found")
for pid in masters[:1]:
    os.kill(int(pid), signal.SIGKILL)
time.sleep(2)
for name, server in (("1", a), ("2", b), ("3", c)):
    tool(server, f"search from server {name} after a SearXNG was killed", "search", {"query": "zig comptime"}, "comptime")

a.stdin.close()   # how Claude ends a session
b.terminate()
c.kill()          # a crash: the guard must stop its SearXNG
for server in (a, b, c):
    server.wait(15)

# A sandbox whose server dies mid-run must end by itself (its CPU limit), not run on.
sandbox_owner = subprocess.Popen([python, "-c", f"""
import sys; sys.path.insert(0, {app!r}); import run, fetch
fetch.run_scripts("https://site.test/", "<script>for (;;);</script>")
"""])
time.sleep(2)
sandbox_owner.kill()
sandbox_owner.wait()
time.sleep(fetch.CHALLENGE_SECONDS * 3 + 3)  # its CPU limit (see run.py), at one CPU a second

http = subprocess.run([python, os.path.join(app, "run.py"), "--http"], capture_output=True, text=True, timeout=30)
refused = http.returncode != 0 and "stdio only" in http.stderr
report("--http refused", refused, "" if refused else http.stderr.strip()[:120])

time.sleep(2)
searxng_left = {pid: cmd for pid, cmd in processes("sharp-search-searxng").items() if pid not in searxng_before}
sandbox_left = {pid: cmd for pid, cmd in processes(sandbox_path).items() if pid not in sandbox_before}
report("no SearXNG left running", not searxng_left, ", ".join(f"{p} {c}" for p, c in searxng_left.items()))
report("no sandbox left running", not sandbox_left, ", ".join(sandbox_left))
# The killed sandbox owner is not a server and never cleans its own temp folder: one is expected.
temp_left = temp_folders() - temp_before
report("no server temp folders left", len(temp_left) <= 1, "" if len(temp_left) <= 1 else ", ".join(sorted(temp_left)))
for folder in temp_left:  # the sandbox owner's, which holds the sandbox's code cache
    shutil.rmtree(folder, ignore_errors=True)

print("all passed" if not failures else f"{len(failures)} failed")
sys.exit(1 if failures else 0)
