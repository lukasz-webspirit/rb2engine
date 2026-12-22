"""convert --incremental's "needs analysis" playlist (~converted).

Holds every track the new database has no overview waveform for, placed last
among top-level playlists, so the user can select all and Analyze in Engine
DJ. Engine stores the waveform, the next incremental run carries it, and the
track drops out.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from rb2engine.cli import main
from rb2engine.ir import SourceLibrary, SourcePlaylist
from rb2engine.report import ConversionReport
from rb2engine.verify import _verify_against_open_db
from rb2engine.writer.build import build_library
from rb2engine.writer.playlists import GENERATED_LAST_EDIT_TIME, PINNED_LAST_EDIT_TIME
from tests.unit.test_exit_codes import _write_mini_export_pdb
from tests.unit.test_incremental import (
    _db,
    _library,
    _publish_fake_waveform,
    _track,
)

NAME = "~converted"


@pytest.fixture()
def drive(tmp_path: Path) -> Path:
    d = tmp_path / "stick"
    (d / "Contents").mkdir(parents=True)
    (d / "PIONEER").mkdir()
    (d / "PIONEER" / "export.pdb").write_bytes(b"export")
    return d


def _build(
    drive: Path,
    lib: SourceLibrary,
    *,
    incremental: bool = True,
    name: str | None = NAME,
) -> ConversionReport:
    report = ConversionReport()
    build_library(
        lib,
        drive_root=drive,
        report=report,
        incremental=incremental,
        analysis_playlist_name=name,
    )
    return report


def _top_level_order(drive: Path) -> list[str]:
    """Top-level titles in nextListId order."""
    with _db(drive) as conn:
        rows = conn.execute(
            "SELECT id, title, nextListId FROM Playlist WHERE parentListId = 0"
        ).fetchall()
    by_id = {r[0]: (r[1], r[2]) for r in rows}
    targets = {nxt for _, nxt in by_id.values()}
    cur = next(i for i in by_id if i not in targets)
    out = []
    while cur:
        title, cur = by_id[cur]
        out.append(title)
    return out


def _members(drive: Path, title: str) -> list[int] | None:
    with _db(drive) as conn:
        row = conn.execute(
            "SELECT id FROM Playlist WHERE title = ? AND parentListId = 0", (title,)
        ).fetchone()
        if row is None:
            return None
        rows = conn.execute(
            "SELECT id, trackId, nextEntityId FROM PlaylistEntity WHERE listId = ?", (row[0],)
        ).fetchall()
    by_id = {r[0]: (r[1], r[2]) for r in rows}
    targets = {nxt for _, nxt in by_id.values()}
    cur = next(i for i in by_id if i not in targets)
    out = []
    while cur:
        track_id, cur = by_id[cur]
        out.append(int(track_id))
    return out


def _with_playlists(lib: SourceLibrary, *extra: SourcePlaylist) -> SourceLibrary:
    return SourceLibrary(
        drive_root=lib.drive_root,
        tracks=lib.tracks,
        playlists=[*lib.playlists, *extra],
        warnings=lib.warnings,
    )


# ---------------------------------------------------------------------------


def test_full_conversion_never_creates_it(drive: Path) -> None:
    report = _build(drive, _library(drive, [_track(1, drive)]), incremental=False)
    assert _members(drive, NAME) is None
    assert report.analysis_playlist is None


def test_incremental_fallback_to_full_rebuild_skips_it(drive: Path) -> None:
    # Fresh drive: --incremental has no prior library and rebuilds in full.
    report = _build(drive, _library(drive, [_track(1, drive)]))
    assert _members(drive, NAME) is None
    assert report.analysis_playlist is not None
    assert report.analysis_playlist["created"] is False
    assert "full rebuild" in report.analysis_playlist["skipped_reason"]


def test_holds_tracks_without_waveform_and_sits_last(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    lib = _with_playlists(
        lib,
        SourcePlaylist(rb_id=20, parent_rb_id=0, name="Zebra", sort_order=5,
                       is_folder=False, track_rb_ids=[1]),
        SourcePlaylist(rb_id=21, parent_rb_id=0, name="Alpha", sort_order=7,
                       is_folder=True, track_rb_ids=[]),
    )
    _build(drive, lib, incremental=False)
    _publish_fake_waveform(drive, 1, samples=123)

    lib3 = _with_playlists(
        _library(drive, [_track(1, drive), _track(2, drive), _track(3, drive)]),
        *lib.playlists[1:],
    )
    report = _build(drive, lib3)

    # 1 kept its waveform; 2 never had one; 3 is new.
    assert _members(drive, NAME) == [2, 3]
    assert _top_level_order(drive) == ["Set", "Zebra", "Alpha", NAME]
    info = report.analysis_playlist
    assert info is not None and info["created"] is True
    assert [t["engine_id"] for t in info["tracks"]] == [2, 3]
    assert info["tracks"][1]["path"].endswith("3.mp3")
    # Counter still describes rekordbox's playlists only.
    assert report.counters.playlists_converted == 3
    with _db(drive) as conn:
        stamps = dict(conn.execute("SELECT title, lastEditTime FROM Playlist"))
    assert stamps[NAME] == GENERATED_LAST_EDIT_TIME
    assert stamps["Set"] == PINNED_LAST_EDIT_TIME


def test_tracks_drop_out_once_engine_has_analysed_them(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    _build(drive, lib, incremental=False)
    _build(drive, lib)
    assert _members(drive, NAME) == [1, 2]

    # Engine DJ's Analyze stores the overview waveform, like the publisher.
    _publish_fake_waveform(drive, 1, samples=111)
    _build(drive, lib)
    assert _members(drive, NAME) == [2]

    _publish_fake_waveform(drive, 2, samples=222)
    report = _build(drive, lib)
    assert _members(drive, NAME) is None
    assert report.analysis_playlist is not None
    assert report.analysis_playlist["skipped_reason"] == "no track needs analysis"


def test_changed_audio_goes_back_into_the_playlist(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive)])
    _build(drive, lib, incremental=False)
    _publish_fake_waveform(drive, 1, samples=111)
    (drive / "Contents" / "1.mp3").write_bytes(b"ID3re-encoded-audio-much-longer")
    _build(drive, _library(drive, [_track(1, drive)]))
    assert _members(drive, NAME) == [1]


def test_disabled_with_no_name(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive)])
    _build(drive, lib, incremental=False)
    report = _build(drive, lib, name=None)
    assert _members(drive, NAME) is None
    assert report.analysis_playlist is None


def test_custom_name(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive)])
    _build(drive, lib, incremental=False)
    _build(drive, lib, name="zz new")
    assert _members(drive, "zz new") == [1]


def test_rekordbox_playlist_with_same_name_wins(drive: Path) -> None:
    lib = _with_playlists(
        _library(drive, [_track(1, drive), _track(2, drive)]),
        SourcePlaylist(rb_id=30, parent_rb_id=0, name=NAME, sort_order=1,
                       is_folder=False, track_rb_ids=[2]),
    )
    _build(drive, lib, incremental=False)
    report = _build(drive, lib)
    assert _members(drive, NAME) == [2]  # the user's list, untouched
    info = report.analysis_playlist
    assert info is not None and info["created"] is False
    assert "already has" in info["skipped_reason"]


def test_same_input_gives_same_database(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    _build(drive, lib, incremental=False)
    _build(drive, lib)
    with _db(drive) as conn:
        first = "\n".join(conn.iterdump())
    _build(drive, lib)
    with _db(drive) as conn:
        second = "\n".join(conn.iterdump())
    assert first == second


def _verify(drive: Path, lib: SourceLibrary):  # type: ignore[no-untyped-def]
    with _db(drive) as conn:
        return _verify_against_open_db(
            lib,
            conn,
            drive_root=drive,
            engine_lib=drive / "Engine Library",
            with_artwork=False,
            sample=None,
        )


def test_verify_accepts_generated_playlist(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    _build(drive, lib, incremental=False)
    _build(drive, lib)
    result = _verify(drive, lib)
    assert result.discrepancies == []
    assert result.external_edits == []
    assert result.generated_playlists == [NAME]
    assert NAME in result.render_text()


def test_verify_reports_broken_chain_in_generated_playlist(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    _build(drive, lib, incremental=False)
    _build(drive, lib)
    path = drive / "Engine Library" / "Database2" / "m.db"
    conn = sqlite3.connect(path)
    try:
        (list_id,) = conn.execute(
            "SELECT id FROM Playlist WHERE title = ?", (NAME,)
        ).fetchone()
        conn.execute("DROP TRIGGER IF EXISTS trigger_before_delete_PlaylistEntity")
        conn.execute(
            "DELETE FROM PlaylistEntity WHERE listId = ? AND nextEntityId = 0", (list_id,)
        )
        conn.execute(
            "UPDATE PlaylistEntity SET nextEntityId = 999999 WHERE listId = ?", (list_id,)
        )
        conn.commit()
    finally:
        conn.close()
    result = _verify(drive, lib)
    assert any(d.field == f"playlist[{NAME}].chain" for d in result.discrepancies)
    assert result.exit_code == 1


# --- CLI ---------------------------------------------------------------------


def _cli_drive(tmp_path: Path) -> Path:
    stick = tmp_path / "stick"
    stick.mkdir()
    _write_mini_export_pdb(stick)
    audio = stick / "Contents" / "Artist" / "track.mp3"
    audio.parent.mkdir(parents=True, exist_ok=True)
    audio.write_bytes(b"ID3fake-audio")
    return stick


def test_cli_default_on_with_incremental_and_off_for_full(tmp_path: Path) -> None:
    stick = _cli_drive(tmp_path)
    runner = CliRunner()

    full = runner.invoke(main, ["convert", str(stick), "--no-artwork"])
    assert full.exit_code == 0, full.output
    assert _members(stick, NAME) is None

    inc = runner.invoke(main, ["convert", str(stick), "--no-artwork", "--incremental"])
    assert inc.exit_code == 0, inc.output
    assert _members(stick, NAME) == [1]
    assert "need analysis" in inc.output

    verify = runner.invoke(main, ["verify", str(stick), "--no-artwork"])
    assert verify.exit_code == 0, verify.output
    assert "Generated by rb2engine" in verify.output

    off = runner.invoke(
        main, ["convert", str(stick), "--no-artwork", "--incremental", "--no-analysis-playlist"]
    )
    assert off.exit_code == 0, off.output
    assert _members(stick, NAME) is None


def test_cli_rejects_empty_name(tmp_path: Path) -> None:
    stick = _cli_drive(tmp_path)
    result = CliRunner().invoke(
        main, ["convert", str(stick), "--incremental", "--analysis-playlist-name", " "]
    )
    assert result.exit_code == 2
    assert "must not be empty" in result.output
