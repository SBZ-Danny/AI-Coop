#!/bin/sh
# AI-Coop portable launcher (Linux/macOS). Public mode needs caddy on PATH.
cd "$(dirname "$0")" || exit 1
exec python3 launcher.py "$@"
