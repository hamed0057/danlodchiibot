#!/usr/bin/env bash
# ==============================================================================
#  Direct Launch Script for Ubuntu / Debian / Linux
# ==============================================================================

set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

if [[ ! -f ".env" ]]; then
    echo "[ERROR] .env file not found!"
    echo "Run 'sudo ./install.sh' for guided setup, or copy .env.example to .env and fill in BOT_TOKEN."
    exit 1
fi

if [[ ! -d "venv" ]]; then
    echo "Creating virtual environment..."
    python3 -m venv venv
    "$DIR/venv/bin/python" -m pip install --upgrade pip -q
    "$DIR/venv/bin/pip" install -r requirements.txt
fi

echo "Starting Danlodchii Bot..."
export PYTHONUNBUFFERED=1
exec "$DIR/venv/bin/python" -m bot.main
