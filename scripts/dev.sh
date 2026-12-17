#!/usr/bin/env bash
set -e
# Refuse unsafe storage before starting either server or installing the group trap.
uv run python -m api.config
trap 'kill 0' EXIT

echo "Starting API server on http://localhost:8000..."
uv run uvicorn api.main:app --reload &

echo "Open http://sw-replay.localhost:5173 for the web UI and local replay sign-in."
cd frontend && npm run dev &

wait
