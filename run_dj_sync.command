#!/bin/zsh
# Double-click to open the desktop interface.
# Keep this launcher in the same folder as the Python scripts.
PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$PROJECT_DIR/soulseek_dj_gui.py"
PYTHON="$PROJECT_DIR/.venv/bin/python"
if [[ ! -f "$SCRIPT" ]]; then
  echo "Missing soulseek_dj_gui.py in $PROJECT_DIR"
  read -r "?Press Enter to close..."
  exit 1
fi
cd "$PROJECT_DIR" || exit 1
if [[ ! -x "$PYTHON" ]]; then
  PYTHON=python3
fi
if "$PYTHON" -c 'import google_auth_oauthlib.flow' >/dev/null 2>&1; then
  :
else
  echo "Installing the optional Google OAuth dependency for playlist copies..."
  if [[ "$PYTHON" == "$PROJECT_DIR/.venv/bin/python" ]]; then
    "$PYTHON" -m pip install -r "$PROJECT_DIR/requirements-youtube.txt" || exit $?
  else
    "$PYTHON" -m venv "$PROJECT_DIR/.venv" || exit $?
    PYTHON="$PROJECT_DIR/.venv/bin/python"
    "$PYTHON" -m pip install --upgrade pip || exit $?
    "$PYTHON" -m pip install -r "$PROJECT_DIR/requirements-youtube.txt" || exit $?
  fi
fi
if ! "$PYTHON" -c 'import mutagen, tkinterdnd2' >/dev/null 2>&1; then
    echo "Installing artwork and image-drop support…"
    if [ "$PYTHON" != "$PROJECT_DIR/.venv/bin/python" ]; then
        "$PYTHON" -m venv "$PROJECT_DIR/.venv" || exit $?
        PYTHON="$PROJECT_DIR/.venv/bin/python"
        "$PYTHON" -m pip install -r "$PROJECT_DIR/requirements-youtube.txt" || exit $?
    fi
    "$PYTHON" -m pip install -r "$PROJECT_DIR/requirements-artwork.txt" || exit $?
fi
"$PYTHON" "$SCRIPT"
exit_code=$?
if [[ "$exit_code" -ne 0 ]]; then
  echo "The interface could not start. Read the error above."
  read -r "?Press Enter to close Terminal..."
fi
exit "$exit_code"
