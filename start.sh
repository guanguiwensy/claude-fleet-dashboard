#!/usr/bin/env bash
# Claude Fleet Dashboard launcher (macOS / Linux)
cd "$(dirname "$0")"
exec python3 fleet_dashboard.py "$@"
