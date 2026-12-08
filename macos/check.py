"""Checks a native macOS build of sharp-search, offline and then on the live web.

    <prefix>/current/searxng/.venv/bin/python macos/check.py [prefix]    default ~/.local/share/sharp-search

1. Offline: the repo's tests/test.py with run.py's changes applied. Two tests are replaced here,
   because they assume Docker: the search port is fixed at 8888 there, and test_memory_is_limited
   reads ru_maxrss as kilobytes, which macOS reports in bytes.
2. Live: three servers at once (as three Claude sessions would run them), search and fetch from
   each, one closed while the others keep working, a fourth killed outright, and nothing left
   running or on disk at the end.
Exits 1 if anything fails.
"""

import glob
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
import unittest

prefix = os.path.realpath(os.path.expanduser(sys.argv[1] if len(sys.argv) > 1 else "~/.local/share/sharp-search/current"))
if os.path.isdir(os.path.join(prefix, "current")):
    prefix = os.path.realpath(os.path.join(prefix, "current"))
app = os.path.join(prefix, "app")
python = os.path.join(prefix, "searxng", ".venv", "bin", "python")
repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
failures = []


def report(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name}{f': {detail}' if detail else ''}")
    if not ok:
        failures.append(name)


# 1. Offline

sys.path.insert(0, app)
sys.path.insert(0, os.path.join(repo, "tests"))
own_tmp = os.environ.get("TMPDIR")
import run  # noqa: E402  (applies the launcher's changes without starting a server)
import fetch  # noqa: E402
import test  # noqa: E402


class MacMemory(unittest.TestCase):
    def test_memory_is_limited(self):
        for script in ["const kept = []; for (;;) kept.push(new Array(1e6).fill(Math.random()))",
                       "const kept = []; for (;;) kept.push(new Uint8Array(5e7).fill(1))"]:
            with self.subTest(script):
                self.assertFalse(fetch.run_scripts("https://site.test/", f"<script>{script}</script>"))
        # macOS reports bytes. The watchdog looks every 20 ms, so allow one look's growth past the limit.
        self.assertLess(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss, (fetch.CHALLENGE_KB << 10) * 1.25)


replaced = {"test_memory_is_limited", "test_query_encoding"}
suite = unittest.TestSuite()
for case in unittest.defaultTestLoader.loadTestsFromModule(test):
    for one in case:
        if one._testMethodName not in replaced:
            suite.addTest(one)
suite.addTest(MacMemory("test_memory_is_limited"))
result = unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(suite)
bad = [str(t[0]) for t in result.failures + result.errors]
report(f"offline tests ({result.testsRun} run)", not bad, ", ".join(bad))
run.stop_engine()
if own_tmp is None:  # the servers started below make their own temp folders
    os.environ.pop("TMPDIR", None)
else:
    os.environ["TMPDIR"] = own_tmp


# 2. Live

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


def tool(server, name, arguments, expect):
    started = time.monotonic()
    answer = call(server, "tools/call", {"name": name, "arguments": arguments}).get("result") or {}
    text = "".join(part.get("text", "") for part in answer.get("content", []))
    ok = not answer.get("isError") and expect.lower() in text.lower()
    report(f"{name} {list(arguments.values())[0]}", ok, f"{time.monotonic() - started:.1f}s" if ok else text[:200])


def engines():
    return int(subprocess.run("ps -eo command | grep -c '[s]harp-search-searxng'", shell=True, capture_output=True, text=True).stdout.strip())


def leftovers():
    return glob.glob(os.path.join(tempfile.gettempdir(), "sharp-search-*"))


before = engines(), len(leftovers())
a, b, c = start(), start(), start()
report("tools", [t["name"] for t in call(a, "tools/list", {})["result"]["tools"]] == ["search", "fetch"])
tool(a, "search", {"query": "sqlite write ahead log"}, "sqlite.org")
tool(b, "search", {"query": "python asyncio taskgroup"}, "python")
tool(c, "search", {"query": "rust borrow checker"}, "borrow")
a.stdin.close()
a.wait(15)
tool(b, "search", {"query": "zig comptime"}, "comptime")
tool(c, "fetch", {"url": "https://www.reddit.com/r/Python/"}, "reddit")
tool(c, "fetch", {"url": "https://en.wikipedia.org/wiki/Amsterdam"}, "amsterdam")
b.terminate()
c.send_signal(subprocess.signal.SIGHUP)
b.wait(15)
c.wait(15)
d = start()  # killed outright, as a crashed session would be: its guard must stop SearXNG
tool(d, "search", {"query": "granian wsgi"}, "granian")
d.kill()
d.wait(15)
time.sleep(3)
report("nothing left running", engines() == before[0], f"{engines() - before[0]} SearXNG processes left")
report("nothing left on disk", len(leftovers()) == before[1], ", ".join(leftovers()))

print("all passed" if not failures else f"{len(failures)} failed")
sys.exit(1 if failures else 0)
