"""Stands in for the ``gio`` program, with a folder playing the phone.

``$FAKE_PHONE/files`` is what the phone holds. Files in ``$FAKE_PHONE/is`` make it misbehave:
``unplugged``, ``locked``, ``unmounted``, ``forgetful`` (copies are slow until the folder is listed
again), ``slow`` (always), ``silent`` (copies hang), ``leaving`` (holds how many copies still work).
Files named ``*cut*`` arrive incomplete while ``cutting`` exists. Deleting fails for files named
``*stuck*``, does nothing while ``lying`` exists, and locks the phone while ``locks`` exists.
Every call is added to ``calls``.
"""

import os
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import quote, unquote

ROOT = Path(os.environ["FAKE_PHONE"])
URI = "mtp://Test_Phone_123/"


def is_(what: str) -> bool:
    return (ROOT / "is" / what).exists()


def fail(message: str) -> None:
    print(f"gio: {URI}: {message}", file=sys.stderr)
    sys.exit(2)


def local(uri: str) -> Path:
    return ROOT / "files" / unquote(uri[len(URI) :])


def main() -> None:
    command, *args = sys.argv[1:]
    with (ROOT / "calls").open("a") as f:
        f.write(f"{command} {unquote(args[-1] if command != 'copy' else args[0])}\n")
    if command == "mount" and "--list" in args:
        print("Drive(0): USB DISK\n  Volume(0): Photos\n    activation_root=file:///media/x")
        if not is_("unplugged"):
            print(f"Volume(1): Test phone\n  ids:\n  activation_root={URI}")
            if not is_("unmounted"):
                print(f"  Mount(0): Test phone -> {URI}\nMount(1): mtp -> {URI}")
        return
    if is_("unplugged"):
        fail("No such device")
    if command == "mount":
        (ROOT / "is" / "unmounted").unlink(missing_ok=True)
        return
    if is_("unmounted"):
        fail("The specified location is not mounted")
    if command == "list":
        (ROOT / "is" / "forgetful").unlink(missing_ok=True)
        if is_("locked"):
            return
        folder = local(args[-1])
        if not folder.is_dir():
            fail("No such file or directory")
        for entry in sorted(folder.iterdir()):
            stat = entry.stat()
            kind = "(directory)" if entry.is_dir() else "(regular)"
            address = URI + quote(entry.relative_to(ROOT / "files").as_posix())
            print(f"{address}\t{stat.st_size}\t{kind}\ttime::modified={int(stat.st_mtime)}")
        return
    if command == "remove":
        if is_("locks"):
            (ROOT / "is" / "locked").touch()
            fail("Object is locked")
        stuck = [a for a in args if "stuck" in a]
        for address in args:
            if address not in stuck and not is_("lying"):
                local(address).unlink()
        if stuck:
            fail("Permission denied")
        return
    source, dest = local(args[0]), Path(args[1])
    left = ROOT / "is" / "leaving"
    if left.exists():
        if (count := int(left.read_text())) == 0:
            left.unlink()
            (ROOT / "is" / "unplugged").touch()
            fail("No such device")
        left.write_text(str(count - 1))
    if is_("silent"):
        dest.write_bytes(b"x")
        time.sleep(60)
    if is_("forgetful") or is_("slow"):
        time.sleep(0.5)
    if "cut" in source.name and is_("cutting"):
        dest.write_bytes(source.read_bytes()[:3])
        return
    shutil.copyfile(source, dest)
    with (ROOT / "calls").open("a") as f:
        f.write(f"finished {source.name}\n")


if __name__ == "__main__":
    main()
