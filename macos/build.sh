#!/bin/bash
# Builds sharp-search to run natively on macOS (Apple silicon), without Docker.
#
#   macos/build.sh [prefix]        default prefix: ~/.local/share/sharp-search
#
# Each build goes into <prefix>/releases/<commit> and <prefix>/current then points at it, so a
# server that is already running keeps its own files. It takes the same parts as the Docker image:
# SearXNG at the image's commit, its Python packages at the image's versions (requirements.txt),
# and the bot-check sandbox compiled from challenge/ with the Dockerfile's flags, for macOS.
# Needs uv, deno and git. Prints the line that registers it with Claude Code.
set -euo pipefail

SEARXNG_COMMIT=a7163d091037cae586c444b05f22ecca162bb492   # the image's searxng/searxng:2026.11.23-a7163d091
PYTHON_VERSION=3.14                                       # the image's SearXNG runs Python 3.14
DENO_VERSION=2.9.8                                        # the Dockerfile's denoland/deno tag

repo=$(cd "$(dirname "$0")/.." && pwd)
prefix=${1:-$HOME/.local/share/sharp-search}

[ "$(uname -s)-$(uname -m)" = "Darwin-arm64" ] || { echo "build.sh: for macOS on Apple silicon only" >&2; exit 1; }
for tool in uv deno git; do
  command -v "$tool" >/dev/null || { echo "build.sh: $tool is missing (brew install $tool)" >&2; exit 1; }
done
deno_now=$(deno --version | awk 'NR==1 {print $2}')
[ "$deno_now" = "$DENO_VERSION" ] || echo "build.sh: note: deno $deno_now here, the image uses $DENO_VERSION" >&2

commit=$(git -C "$repo" rev-parse --short HEAD)
[ -z "$(git -C "$repo" status --porcelain)" ] || commit="$commit-dirty"
release="$prefix/releases/$commit"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
rm -rf "$release"
mkdir -p "$release/app" "$release/searxng"

echo "1/4 SearXNG at ${SEARXNG_COMMIT:0:9}"
git -C "$work" init -q searxng
git -C "$work/searxng" fetch -q --depth 1 https://github.com/searxng/searxng "$SEARXNG_COMMIT"
git -C "$work/searxng" checkout -q FETCH_HEAD
cp -R "$work/searxng/searx" "$release/searxng/searx"
cp "$repo/searxng/settings.yml" "$release/searxng/settings.yml"

echo "2/4 Python $PYTHON_VERSION and SearXNG's packages"
uv venv -q --python "$PYTHON_VERSION" "$release/searxng/.venv"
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
ln -sfn "$release" "$prefix/current"

echo "Built $release, now $prefix/current."
echo "Register it with Claude Code:"
echo "  claude mcp add -s user sharp-search -- $prefix/current/searxng/.venv/bin/python $prefix/current/app/run.py"
