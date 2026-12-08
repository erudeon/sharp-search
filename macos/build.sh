#!/bin/bash
# Builds sharp-search to run natively on macOS (Apple silicon), without Docker.
#
#   macos/build.sh [prefix]        default prefix: ~/.local/share/sharp-search
#
# Each build goes into a new <prefix>/releases/<commit>-<time>, and <prefix>/current then points at
# it in one step, so a server that is already running keeps its own release. A build that stops
# halfway is removed and leaves `current` as it was. The newest three releases are kept.
# It takes the same parts as the Docker image: SearXNG at the image's commit, its Python packages at the image's versions (requirements.txt),
# and the bot-check sandbox compiled from challenge/ with the Dockerfile's flags, for macOS.
# Needs uv, deno and git. Prints the line that registers it with Claude Code.
set -euo pipefail

SEARXNG_COMMIT=a7163d091037cae586c444b05f22ecca162bb492   # the image's searxng/searxng:2026.11.23-a7163d091
PYTHON_VERSION=3.14.8                                     # the image's SearXNG runs Python 3.14.8
DENO_VERSION=2.9.8                                        # the Dockerfile's denoland/deno tag

repo=$(cd "$(dirname "$0")/.." && pwd)
prefix=${1:-$HOME/.local/share/sharp-search}
mkdir -p "$prefix/releases"
prefix=$(cd "$prefix" && pwd -P)

[ "$(uname -s)-$(uname -m)" = "Darwin-arm64" ] || { echo "build.sh: for macOS on Apple silicon only" >&2; exit 1; }
for tool in uv deno git; do
  command -v "$tool" >/dev/null || { echo "build.sh: $tool is missing (brew install $tool)" >&2; exit 1; }
done
deno_now=$(deno --version | awk 'NR==1 {print $2}')
[ "$deno_now" = "$DENO_VERSION" ] || echo "build.sh: note: deno $deno_now here, the image uses $DENO_VERSION" >&2

name=$(git -C "$repo" rev-parse --short HEAD)
[ -z "$(git -C "$repo" status --porcelain)" ] || name="$name-dirty"
name="$name-$(date +%Y%m%d-%H%M%S)"
# A venv can't be moved, so the release is built where it stays. Its name is new for every build,
# so it is never the one `current` points at; if the build stops, the trap removes it.
release="$prefix/releases/$name"
work=$(mktemp -d)
done=no
trap 'rm -rf "$work"; [ "$done" = yes ] || rm -rf "$release"' EXIT
mkdir -p "$release/app" "$release/searxng"

echo "1/4 SearXNG at ${SEARXNG_COMMIT:0:9}"
git -C "$work" init -q searxng
git -C "$work/searxng" fetch -q --depth 1 https://github.com/searxng/searxng "$SEARXNG_COMMIT"
git -C "$work/searxng" checkout -q FETCH_HEAD
cp -R "$work/searxng/searx" "$release/searxng/searx"
cp "$repo/searxng/settings.yml" "$release/searxng/settings.yml"

echo "2/4 Python $PYTHON_VERSION and SearXNG's packages"
uv venv -q --managed-python --python "$PYTHON_VERSION" "$release/searxng/.venv" \
  || { echo "build.sh: this uv ($(uv --version)) can't install Python $PYTHON_VERSION: update it (uv self update, or brew upgrade uv)" >&2; exit 1; }
uv pip install -q --python "$release/searxng/.venv/bin/python" -r "$repo/macos/requirements.txt"

echo "3/4 Bot-check sandbox"
mkdir "$work/challenge"
cp "$repo/challenge/package.json" "$repo/challenge/deno.lock" "$repo/challenge/challenge.mjs" "$work/challenge/"
# The Dockerfile's flags, which are the sandbox: no file, process or network access. The V8 heap
# cap stands in for part of `ulimit -d`; run.py watches the rest of the memory.
(cd "$work/challenge" && deno install --frozen -q && deno compile -q --frozen --no-prompt \
  --target aarch64-apple-darwin --allow-env=WS_NO_BUFFER_UTIL,WS_NO_UTF_8_VALIDATE \
  --v8-flags=--max-old-space-size=400 --output "$release/app/challenge" challenge.mjs)

echo "4/4 Server"
cp "$repo/src/server.py" "$repo/src/fetch.py" "$repo/macos/run.py" "$release/app/"
# rename(2) over the old link, so `current` is never missing.
ln -s "releases/$name" "$prefix/.current-$name"
"$release/searxng/.venv/bin/python" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$prefix/.current-$name" "$prefix/current"
done=yes

# Keep the newest three releases. An older one may still serve a long-running session; that session
# loses search and fetch until it restarts.
ls -1t "$prefix/releases" | tail -n +4 | while read -r old; do rm -rf "${prefix:?}/releases/$old"; done

echo "Built $release, now $prefix/current."
echo "Register it with Claude Code:"
echo "  claude mcp add -s user sharp-search -- $prefix/current/searxng/.venv/bin/python $prefix/current/app/run.py"
