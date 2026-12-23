#!/bin/zsh
set -e
cd "$(dirname "$0")"

if [ -x .venv/bin/python ]; then
  PY=.venv/bin/python
else
  if [ -x /usr/bin/python3 ]; then
    SYSTEM_PY=/usr/bin/python3
  else
    SYSTEM_PY=$(command -v python3)
  fi
  "$SYSTEM_PY" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  PY=.venv/bin/python
fi

if ! "$PY" -c 'import iterm2' >/dev/null 2>&1; then
  "$PY" -m pip install -r requirements.txt
fi

exec "$PY" server.py "$@"
