"""CLI: exit codes and messages that scripts and people rely on."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from photorganizer.cli.main import app
from photorganizer.cli.progress import RichProgressReporter
from photorganizer.core import index, organizer
from photorganizer.models import OperationResult

runner = CliRunner(env={"COLUMNS": "200"})


def _file(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _run(*args: object, code: int = 0) -> str:
    result = runner.invoke(app, [str(a) for a in args])
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


@pytest.fixture
def libs(tmp_path: Path) -> tuple[Path, Path]:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    return tmp_path / "a", tmp_path / "b"


# --- sync ------------------------------------------------------------------------------------


def test_sync_refuses_a_folder_with_itself(libs: tuple[Path, Path]) -> None:
    a, _b = libs
    for command in ("compare", "verify", "run"):
        assert "same folder" in _run("sync", command, a, a, code=1)


def test_sync_mirror_from_an_empty_folder_needs_force(libs: tuple[Path, Path]) -> None:
    a, b = libs
    _file(b / "x.jpg", b"x")
    args = ("sync", "run", a, b, "--mode", "mirror", "--allow-delete", "--yes", "--execute")
    out = _run(*args, code=1)
    assert "WARNING" in out and "Nothing was done" in out
    assert (b / "x.jpg").exists()
    _run(*args, "--force")
    assert not (b / "x.jpg").exists()


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores file permissions"
)
def test_sync_with_unreadable_files_does_not_exit_zero(libs: tuple[Path, Path]) -> None:
    a, b = libs
    _file(a / "x.jpg", b"x")
    _file(b / "x.jpg", b"x")
    (a / "x.jpg").chmod(0)
    try:
        assert "1 unreadable" in _run("sync", "verify", a, b, code=1)
        assert "could not be read" in _run("sync", "run", a, b, "--execute", code=1)
        assert "(on A)" in _run("sync", "compare", a, b)
    finally:
        (a / "x.jpg").chmod(0o644)


def test_sync_layout_and_deleted_options(libs: tuple[Path, Path]) -> None:
    a, b = libs
    for i in range(3):
        _file(a / f"2024/{i}.jpg", bytes([i]))
        _file(b / f"{i}.jpg", bytes([i]))
    assert "different folders" in _run("sync", "run", a, b)
    _run("sync", "run", a, b, "--layout", "keep-a", "--execute")
    assert "IDENTICAL" in _run("sync", "verify", a, b)

    (a / "2024/0.dng").write_bytes(b"raw")
    _run("sync", "run", a, b, "--execute")
    _run("clean-pairs", a, "--delete")
    assert "deleted on one drive only" in _run("sync", "run", a, b)
    assert "Undo with" in _run("sync", "run", a, b, "--deleted", "apply", "--yes", "--execute")
    assert "IDENTICAL" in _run("sync", "verify", a, b)


def test_sync_undo_hint_is_a_command_that_works(tmp_path: Path) -> None:
    import re
    import shlex

    a, b = tmp_path / "TOSHIBA EXT", tmp_path / "TOSHIBA EXT1"
    _file(a / "x.jpg", b"new")
    _file(b / "x.jpg", b"old")
    out = _run("sync", "run", a, b, "--resolve", "keep-a", "--yes", "--execute")
    match = re.search(r"photorganizer (undo '.+?' \S+sync-overwrite)", out)
    assert match is not None, out
    _run(*shlex.split(match.group(1)))
    assert (b / "x (restored).jpg").read_bytes() == b"old"


# --- index -----------------------------------------------------------------------------------


def test_index_verify_fails_when_a_file_is_gone(tmp_path: Path) -> None:
    _file(tmp_path / "x.jpg", b"x")
    index.update(tmp_path)
    _run("index", "verify", tmp_path)
    (tmp_path / "x.jpg").unlink()
    assert "x.jpg" in _run("index", "verify", tmp_path, code=1)


# --- organize / import / convert -----------------------------------------------------------------


def test_organize_exits_nonzero_when_a_file_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _file(tmp_path / "src/a.jpg", b"a")

    def broken(*_a: object, **_k: object) -> bytes:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(organizer, "copy_verified", broken)
    monkeypatch.setattr(organizer.time, "sleep", lambda _s: None)
    assert "1 file(s) failed" in _run("organize", tmp_path / "src", tmp_path / "dst", code=1)


def test_organize_mentions_what_it_leaves_behind(tmp_path: Path) -> None:
    _file(tmp_path / "src/a.jpg", b"a")
    _file(tmp_path / "src/b.txt", b"b")
    out = _run("organize", tmp_path / "src", tmp_path / "dst", "--dry-run")
    assert "1 file(s) are not photos or videos" in out and "1 .txt" in out


def test_import_only_promises_what_it_verified(tmp_path: Path) -> None:
    card, lib = tmp_path / "card", tmp_path / "lib"
    lib.mkdir()
    _file(card / "a.jpg", b"a")
    assert "Everything on the source is in the library" in _run("import", card, lib, "--execute")

    _file(card / "memo.m4a", b"voice")
    out = _run("import", card, lib, "--execute")
    assert "Do NOT format" in out and "1 .m4a" in out and "safe" not in out.lower()


def test_dedupe_checks_everything_by_default(tmp_path: Path) -> None:
    for i in range(5):
        for side in "ab":
            _file(tmp_path / f"{i}{side}.jpg", bytes([i]) * (2000 + i))
    assert "Found 5 duplicate" in _run("dedupe", tmp_path)
    assert "6 possible duplicate(s) were not checked" in _run("dedupe", tmp_path, "--max-verify", 4)


# --- Clear answers -------------------------------------------------------------------------


def test_index_verify_without_checksums_is_not_a_pass(tmp_path: Path) -> None:
    _file(tmp_path / "x.jpg", b"x")
    assert "Nothing was checked" in _run("index", "verify", tmp_path, code=1)
    _run("index", "update", tmp_path)
    _run("index", "verify", tmp_path)


@pytest.mark.parametrize(
    "command", [("index", "update"), ("index", "verify"), ("stats",), ("dedupe", "--delete")]
)
def test_damaged_index_is_explained_not_dumped(tmp_path: Path, command: tuple[str, ...]) -> None:
    _file(tmp_path / "x.jpg", b"x" * 2000)
    _run("index", "update", tmp_path)
    (tmp_path / ".photorganizer/index.sqlite3").write_bytes(b"garbage" * 500)
    result = runner.invoke(app, [*command, str(tmp_path)])
    assert "Traceback" not in result.output
    if command[0] != "dedupe":  # which can do without the index
        assert result.exit_code == 1
        assert "is damaged" in " ".join(result.output.split())


def test_square_brackets_in_names_are_shown(libs: tuple[Path, Path]) -> None:
    """Rich reads "[final]" as formatting: it vanished, and "[/x]" crashed the command."""
    a, b = libs
    _file(a / "trip [final].jpg", b"1")
    _file(a / "sub [/x].jpg", b"2")

    def stdout(*args: object) -> str:  # without the log lines, which name the files too
        result = runner.invoke(app, [str(arg) for arg in args])
        assert result.exit_code == 0, result.output
        return result.stdout

    assert "trip [final].jpg" in stdout("import", a, b)
    compared = stdout("sync", "compare", a, b)
    assert "trip [final].jpg" in compared
    assert "sub [/x].jpg" in compared  # a file "x].jpg" in a folder "sub ["
    _file(b / "TRIP [final].jpg", b"1")
    assert "TRIP [final].jpg / trip [final].jpg" in stdout("sync", "compare", a, b)


def test_json_output_stays_json_when_also_writing_a_file(tmp_path: Path) -> None:
    _file(tmp_path / "lib/x.jpg", b"x")
    args = ["stats", str(tmp_path / "lib"), "--json", "--output", str(tmp_path / "r.md")]
    result = runner.invoke(app, args)
    assert json.loads(result.stdout)["inventory"]["total_files"] == 1
    assert (tmp_path / "r.md").exists()


def test_stats_accepts_the_folder_template(tmp_path: Path) -> None:
    _file(tmp_path / "2021/July/IMG_20210704_101010.jpg", b"x")
    assert "1 misplaced" in _run("stats", tmp_path)
    assert "0 misplaced" in _run("stats", tmp_path, "--template", "{year}/{month_name}")
    assert "unknown field" in _run("stats", tmp_path, "--template", "{nope}", code=1)


def test_progress_bar_of_a_second_step_uses_its_own_total() -> None:
    with RichProgressReporter() as reporter:
        reporter.on_start(10, 0)
        reporter.on_done(OperationResult())
        reporter.on_start(3, 0)
        reporter.on_done(OperationResult())
        assert [(t.completed, t.total) for t in reporter._progress.tasks] == [(10, 10), (3, 3)]
