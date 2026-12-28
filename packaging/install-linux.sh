#!/bin/sh
# Install Photo Organizer for the current user, with an icon in the applications menu.
# Run it again to update. "install-linux.sh --remove" takes it off again.
#
# The app gets its own copy in ~/.local/share/photorganizer, so it also starts when the drive with
# this project is not connected. Photos and settings are never touched.
set -eu

project=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
home=${XDG_DATA_HOME:-$HOME/.local/share}/photorganizer
venv=$home/app

if command -v pgrep >/dev/null 2>&1 && pgrep -u "$(id -u)" -f "$venv/bin/photorganizer" >/dev/null; then
    echo "Photo Organizer is running. Close it first, then run this again." >&2
    exit 1
fi

if [ "${1:-}" = "--remove" ]; then
    if [ -x "$venv/bin/photorganizer" ]; then
        "$venv/bin/photorganizer" menu-icon --remove
    fi
    rm -rf -- "$venv" "$venv.old"
    echo "Photo Organizer was removed. Your photos and settings are still there."
    exit 0
fi

# If anything goes wrong (no internet, Ctrl+C), the version that worked comes back.
put_back() {
    if [ -e "$venv.old" ]; then
        rm -rf -- "$venv"
        mv -- "$venv.old" "$venv"
        echo "The version from before is back." >&2
    fi
}

mkdir -p "$home"
put_back # from a run that was cut off, if there was one
trap 'exit 1' HUP INT TERM
trap put_back EXIT
if [ -e "$venv" ]; then
    mv -- "$venv" "$venv.old"
fi

if command -v uv >/dev/null 2>&1; then
    uv venv --quiet --python ">=3.11" "$venv"
    uv pip install --quiet --python "$venv/bin/python" "$project"
else
    python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || {
        echo "Python 3.11 or newer is needed." >&2
        exit 1
    }
    python3 -m venv "$venv"
    "$venv/bin/python" -m pip install --quiet --disable-pip-version-check "$project"
fi
"$venv/bin/python" -c 'import photorganizer.gui.app'
"$venv/bin/photorganizer" menu-icon

trap - EXIT
rm -rf -- "$venv.old"
echo "Installed. Open it from your applications menu."
