#!/bin/sh
# PR Review Agents launcher for Mac / Linux (START.bat is the Windows one).
cd "$(dirname "$0")" || exit 1
PORT=7811
PY=python3
command -v $PY >/dev/null 2>&1 || PY=python
BASEPY=$PY

if curl -s -o /dev/null "http://127.0.0.1:$PORT/api/config"; then
  echo "Already running. Opening the dashboard..."
  (open "http://127.0.0.1:$PORT/" || xdg-open "http://127.0.0.1:$PORT/") >/dev/null 2>&1
  exit 0
fi

command -v $PY >/dev/null 2>&1 || { echo "Python not found. Install Python 3.11+ from python.org"; exit 1; }
command -v git >/dev/null 2>&1 || { echo "Git not found. Install it from git-scm.com"; exit 1; }
[ -x .venv/bin/python ] || $BASEPY -m venv .venv || exit 1
PY=.venv/bin/python
$PY -c "import pytest" 2>/dev/null || { echo "Installing packages..."; $PY -m pip install -q -r requirements.txt || exit 1; }

if command -v ollama >/dev/null 2>&1; then
  if ! curl -s -o /dev/null http://127.0.0.1:11434/api/version; then
    echo "Starting Ollama..."
    (ollama serve >/dev/null 2>&1 &)
    sleep 4
  fi
  ollama list | grep -qi gemma || { echo "Pulling gemma4:26b-nvfp4 (about 16 GB, one time)..."; ollama pull gemma4:26b-nvfp4; }
else
  echo "Ollama not found - get it at ollama.com. (The Rules engine still works without it.)"
fi

echo "Dashboard: http://127.0.0.1:$PORT/   (Ctrl+C to stop)"
exec $PY -m pragents serve --port $PORT
