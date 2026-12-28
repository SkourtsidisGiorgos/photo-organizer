"""Pretends to be ``busctl`` talking to UDisks, see ``udisks_helpers.py``.

The state is ``state.json`` next to the program: the objects, and what should go wrong.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(sys.argv[1])
PREFIX = "org.freedesktop.UDisks2."


def fail(text: str) -> None:
    print(f"Call failed: {text}", file=sys.stderr)
    raise SystemExit(1)


def main() -> None:
    args = [a for a in sys.argv[2:] if not a.startswith("--")]
    assert args[:2] == ["call", "org.freedesktop.UDisks2"], args
    path, _interface, method, *rest = args[2:]
    with (ROOT / "calls").open("a") as calls:
        calls.write(f"{method} {path.rpartition('/')[2]} {' '.join(rest)}\n")
    state = json.loads((ROOT / "state.json").read_text())
    objects, wrong = state["objects"], state["wrong"]
    if method in wrong:
        times, text = wrong[method]
        wrong[method][0] = times - 1
        (ROOT / "state.json").write_text(json.dumps(state))
        if times > 0:
            fail(text)
    here = objects.get(path, {})
    answer: list[object] = []
    if method == "GetManagedObjects":
        found = {
            p: {
                PREFIX + name: {k: {"type": "x", "data": v} for k, v in values.items()}
                for name, values in interfaces.items()
            }
            for p, interfaces in objects.items()
        }
        answer = [found]
    elif method == "GetAll":
        wanted = rest[1].removeprefix(PREFIX)
        if wanted not in here:
            fail("No such interface")
        answer = [{k: {"type": "x", "data": v} for k, v in here[wanted].items()}]
    elif method == "SmartGetAttributes":
        answer = [state["attributes"]]
    elif method == "Unmount":
        here["Filesystem"]["MountPoints"] = []
    elif method == "Mount":
        if state["dirty"]:
            fail("Error mounting /dev/sdx1: wrong fs type, bad option, bad superblock")
        place = state["opens_at"]
        here["Filesystem"]["MountPoints"] = [[*place.encode(), 0]]
        answer = [place]
    elif method == "PowerOff":
        for p in [p for p, i in objects.items() if i.get("Block", {}).get("Drive") == path]:
            del objects[p]
        del objects[path]
    elif method == "Check":
        answer = [not state["dirty"]]
    elif method == "Repair":
        state["dirty"] = state["beyond_repair"]
        answer = [not state["dirty"]]
    elif method in ("CanCheck", "CanRepair"):
        answer = [[state["can_repair"], ""]]
    else:
        fail(f"No such method {method}")
    (ROOT / "state.json").write_text(json.dumps(state))
    if answer:
        print(json.dumps({"type": "x", "data": answer}))


if __name__ == "__main__":
    main()
