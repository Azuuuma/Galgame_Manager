#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/Galgame_Manager"
VENV_PY="$APP_HOME/venv/bin/python"

export PYTHONPATH="$SCRIPT_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

if [[ -x "$VENV_PY" ]]; then
  exec "$VENV_PY" -m galgame_manager.main "$@"
fi

exec python3 -m galgame_manager.main "$@"
