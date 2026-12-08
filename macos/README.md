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
Each build goes into a new `releases/<commit>-<time>`, and `current` switches to it in one step, so
sessions already running keep their own release. The newest three are kept: a session still running
on an older one loses search and fetch until it restarts. The build pins Python 3.14.8, as the
image has it, which needs a recent uv.

| File | What it is |
|---|---|
| `build.sh` | Takes the image's parts: SearXNG at the image's commit, its Python packages at the image's versions (`requirements.txt`), and the bot-check sandbox compiled for macOS with the Dockerfile's flags. |
| `run.py` | The launcher Claude starts instead of `server.py`. What it changes is listed at its top. |
| `check.py` | Checks the build matches the checkout, runs the repo's offline tests, then runs several servers at once on the live web. It kills SearXNG, a server and a sandbox outright, and checks nothing is left behind. |

## What differs from the container

- **No container wall.** The server runs as your user. Two limits from the container version still hold and are tested: page scripts run in the Deno sandbox with no file, process or network access, and fetch only reaches public IP addresses.
- **The sandbox's memory limit is watched, not set.** macOS refuses `ulimit -d`, which upstream uses, and the refusal would make every bot check fail without an error. JavaScript's heap is capped at 400 MB when the sandbox is built, and `run.py` kills the sandbox once its real memory passes 512 MB (a heavy real page peaks near 420 MB). It looks every 20 ms, so the peak can run a little over. A CPU-time limit ends a sandbox whose server died, though its memory is then unwatched until it does.
- **One SearXNG per Claude session,** each with its own port and temp folder, as each container had. A guard process stops SearXNG within a second if its session dies, even if the session was killed outright.
- **stdio only.** `--http` is refused: `server.py` would listen on every network interface, which the container's port publishing kept to localhost.

## Updating from upstream

`run.py` replaces `start_engine` and `run_scripts`, swaps `server.signal`, and sets and reads module globals of `server.py` and `fetch.py` (`SEARXNG`, `SEARXNG_PORT`, `engine`, `engine_lock`, `CHALLENGE`, `CHALLENGE_SECONDS`, `CHALLENGE_KB`).
After merging upstream, read their diff for changes to those, update `requirements.txt` and `SEARXNG_COMMIT` in `build.sh` from the new image, then build and run `check.py`.
