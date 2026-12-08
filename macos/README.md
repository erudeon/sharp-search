# sharp-search on macOS, without Docker

erudeon's fork. Upstream ships sharp-search as a Linux container, which on a Mac needs a VM (Docker
Desktop or OrbStack) running all the time. This folder runs the same parts natively on Apple
silicon, without changing `src/server.py` or `src/fetch.py`.

```sh
macos/build.sh                                   # builds into ~/.local/share/sharp-search
~/.local/share/sharp-search/current/searxng/.venv/bin/python macos/check.py
claude mcp add -s user sharp-search -- ~/.local/share/sharp-search/current/searxng/.venv/bin/python ~/.local/share/sharp-search/current/app/run.py
```

Needs `uv`, `deno` and `git` (`brew install uv deno`). A build takes about a minute the first time.
Each build goes into `releases/<commit>`, and `current` points at the newest one.

| File | What it is |
|---|---|
| `build.sh` | Takes the image's parts: SearXNG at the image's commit, its Python packages at the image's versions (`requirements.txt`), and the bot-check sandbox compiled for macOS with the Dockerfile's flags. |
| `run.py` | The launcher Claude starts instead of `server.py`. It changes five things at start, listed at its top. |
| `check.py` | The repo's offline tests, plus a live run of several servers at once. It also kills one outright and checks nothing is left behind. |

## What differs from the container

- **No container wall.** The server runs as your user. Two limits from the container version still hold and are tested: page scripts run in the Deno sandbox with no file, process or network access, and fetch only reaches public IP addresses.
- **The sandbox's memory limit is watched, not set.** macOS refuses `ulimit -d`, which upstream uses, and the refusal would make every bot check fail without an error. `run.py` kills the sandbox once it passes the same 768 MB instead. It looks every 20 ms, so the peak can run a little over.
- **One SearXNG per Claude session,** each with its own port and temp folder, as each container had. A guard process stops SearXNG within a second if its session dies, even if the session was killed outright.

## Updating from upstream

`run.py` replaces `start_engine` and `run_scripts` and reads module globals of `server.py` and `fetch.py`.
After merging upstream, read their diff for changes to those, update `requirements.txt` and `SEARXNG_COMMIT` in `build.sh` from the new image, then build and run `check.py`.
