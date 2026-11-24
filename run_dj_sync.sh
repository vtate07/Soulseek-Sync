#!/bin/sh
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
if [ -x "$SCRIPT_DIR/.venv/bin/python" ]; then
    PYTHON="$SCRIPT_DIR/.venv/bin/python"
else
    PYTHON=python3
fi
if ! "$PYTHON" -c 'import google_auth_oauthlib.flow' >/dev/null 2>&1; then
    echo "Installing the optional Google OAuth dependency for playlist copies..."
    if [ "$PYTHON" = "$SCRIPT_DIR/.venv/bin/python" ]; then
        "$PYTHON" -m pip install -r "$SCRIPT_DIR/requirements-youtube.txt" || exit $?
    else
        "$PYTHON" -m venv "$SCRIPT_DIR/.venv" || exit $?
        PYTHON="$SCRIPT_DIR/.venv/bin/python"
        "$PYTHON" -m pip install --upgrade pip || exit $?
        "$PYTHON" -m pip install -r "$SCRIPT_DIR/requirements-youtube.txt" || exit $?
    fi
fi
if ! "$PYTHON" -c 'import mutagen, tkinterdnd2' >/dev/null 2>&1; then
    echo "Installing artwork and image-drop support…"
    if [ "$PYTHON" != "$SCRIPT_DIR/.venv/bin/python" ]; then
        "$PYTHON" -m venv "$SCRIPT_DIR/.venv" || exit $?
        PYTHON="$SCRIPT_DIR/.venv/bin/python"
        "$PYTHON" -m pip install -r "$SCRIPT_DIR/requirements-youtube.txt" || exit $?
    fi
    "$PYTHON" -m pip install -r "$SCRIPT_DIR/requirements-artwork.txt" || exit $?
fi
exec "$PYTHON" "$SCRIPT_DIR/soulseek_dj_gui.py" "$@"
