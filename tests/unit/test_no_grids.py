"""convert --no-grids: beatgrids are left to Engine DJ.

Tracks are written without a grid and with isAnalyzed = 0, so Engine builds
its own. An incremental run keeps a grid Engine made or edited, as long as the
audio file is unchanged; rekordbox's grid is never written.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
from pathlib import Path

import pytest
from click.testing import CliRunner

from rb2engine.cli import main
from rb2engine.ir import SourceBeat, SourceBeatgrid, SourceLibrary, SourceTrack
from rb2engine.report import ConversionReport
from rb2engine.verify import _verify_against_open_db
from rb2engine.writer.blobs import (
    BeatData,
    BeatGrid,
    BeatMarker,
    decode_beat_data,
    encode_beat_data,
)
from rb2engine.writer.build import build_library
from tests.unit.test_analysis_playlist import _cli_drive, _members
from tests.unit.test_incremental import _db, _library, _publish_fake_waveform, _track

NAME = "~converted"


@pytest.fixture()
def drive(tmp_path: Path) -> Path:
    d = tmp_path / "stick"
    (d / "Contents").mkdir(parents=True)
    (d / "PIONEER").mkdir()
    (d / "PIONEER" / "export.pdb").write_bytes(b"export")
    return d


def _grid(first: int = 1000, bpm: float = 120.0, beats: int = 64) -> SourceBeatgrid:
    step = round(44100 * 60 / bpm)
    return SourceBeatgrid(
        beats=[
            SourceBeat(beat_in_bar=i % 4 + 1, sample_offset=first + i * step, bpm=bpm)
            for i in range(beats)
        ],
        is_adjusted=False,
    )


def _gridded(rb_id: int, drive: Path) -> SourceTrack:
    return _track(rb_id, drive, beatgrid=_grid())


def _build(
    drive: Path,
    lib: SourceLibrary,
    *,
    no_grids: bool = True,
    incremental: bool = False,
    name: str | None = None,
) -> ConversionReport:
    report = ConversionReport()
    build_library(
        lib,
        drive_root=drive,
        report=report,
        with_artwork=False,
        incremental=incremental,
        analysis_playlist_name=name,
        no_grids=no_grids,
    )
    return report


def _row(drive: Path, track_id: int) -> tuple[int, bytes]:
    with _db(drive) as conn:
        analyzed, beat = conn.execute(
            "SELECT t.isAnalyzed, p.beatData FROM Track t "
            "JOIN PerformanceData p ON p.trackId = t.id WHERE t.id = ?",
            (track_id,),
        ).fetchone()
    return int(analyzed), bytes(beat)


_ENGINE_GRID = BeatData(
    sample_rate=44100.0,
    samples=44100.0 * 60,
    is_beatgrid_set=1,
    default_beat_grid=BeatGrid(
        [BeatMarker(-80000.0, -4, 140, 0), BeatMarker(2_700_000.0, 136, 0, 0)]
    ),
    adjusted_beat_grid=BeatGrid(
        [BeatMarker(-79000.0, -4, 140, 0), BeatMarker(2_701_000.0, 136, 0, 0)]
    ),
    extra_data=b"\x00" * 9,
)


def _engine_analyses(drive: Path, track_id: int, beat_data: BeatData = _ENGINE_GRID) -> bytes:
    """Stand in for Engine DJ's Analyze: it stores its grid and marks the track."""
    blob = encode_beat_data(beat_data)
    conn = sqlite3.connect(drive / "Engine Library" / "Database2" / "m.db")
    try:
        conn.execute("UPDATE PerformanceData SET beatData = ? WHERE trackId = ?", (blob, track_id))
        conn.execute("UPDATE Track SET isAnalyzed = 1 WHERE id = ?", (track_id,))
        conn.commit()
    finally:
        conn.close()
    return blob


def _touch(track: SourceTrack) -> None:
    assert track.resolved_path is not None
    st = track.resolved_path.stat()
    os.utime(track.resolved_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


# ---------------------------------------------------------------------------


def test_default_conversion_still_writes_the_rekordbox_grid(drive: Path) -> None:
    report = _build(drive, _library(drive, [_gridded(1, drive)]), no_grids=False)
    analyzed, beat = _row(drive, 1)
    data = decode_beat_data(beat)
    assert analyzed == 1
    assert data.is_beatgrid_set == 1 and data.default_beat_grid.markers
    assert report.grids is None


def test_full_build_writes_no_grid_and_marks_tracks_unanalysed(drive: Path) -> None:
    report = _build(drive, _library(drive, [_gridded(1, drive), _gridded(2, drive)]))
    for track_id in (1, 2):
        analyzed, beat = _row(drive, track_id)
        data = decode_beat_data(beat)
        assert analyzed == 0
        assert data.is_beatgrid_set == 0
        assert data.default_beat_grid.markers == [] == data.adjusted_beat_grid.markers
        assert data.sample_rate == 44100.0
    assert report.grids is not None
    assert (report.grids["kept"], report.grids["empty"]) == (0, 2)
    assert "--incremental" in report.grids["note"]
    assert "left to Engine DJ" in report.render_text()


def test_incremental_keeps_the_grid_engine_made_verbatim(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive), _gridded(2, drive)])
    _build(drive, lib)
    blob = _engine_analyses(drive, 1)

    report = _build(drive, lib, incremental=True)

    assert _row(drive, 1) == (1, blob)
    analyzed, beat = _row(drive, 2)
    assert analyzed == 0 and decode_beat_data(beat).is_beatgrid_set == 0
    assert report.grids is not None
    assert (report.grids["kept"], report.grids["empty"], report.grids["note"]) == (1, 1, None)


def test_engine_grid_dropped_when_audio_changed(drive: Path) -> None:
    track = _gridded(1, drive)
    lib = _library(drive, [track])
    _build(drive, lib)
    _engine_analyses(drive, 1)
    _touch(track)

    _build(drive, lib, incremental=True)

    analyzed, beat = _row(drive, 1)
    assert analyzed == 0 and decode_beat_data(beat).is_beatgrid_set == 0


def test_engine_grid_dropped_by_a_full_rebuild(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib)
    _engine_analyses(drive, 1)

    _build(drive, lib)  # not incremental

    assert _row(drive, 1)[0] == 0


def test_switching_on_drops_the_rekordbox_grid_written_earlier(drive: Path) -> None:
    # The previous run wrote rekordbox's grid; that grid is ours, not Engine's.
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib, no_grids=False)

    report = _build(drive, lib, incremental=True)

    analyzed, beat = _row(drive, 1)
    assert analyzed == 0 and decode_beat_data(beat).is_beatgrid_set == 0
    assert report.grids is not None and report.grids["kept"] == 0


def test_switching_on_drops_a_rekordbox_grid_written_before_the_origin_fix(
    drive: Path,
) -> None:
    # An older converter wrote rekordbox's grid without moving it to Engine's
    # time origin. It differs from today's grid by that origin only, and is
    # still ours, not Engine's.
    track = _gridded(1, drive)
    _build(drive, _library(drive, [track]), no_grids=False)

    moved = dataclasses.replace(track, origin_samples=2257)
    report = _build(drive, _library(drive, [moved]), incremental=True)

    analyzed, beat = _row(drive, 1)
    assert analyzed == 0 and decode_beat_data(beat).is_beatgrid_set == 0
    assert report.grids is not None and report.grids["kept"] == 0


def test_switching_on_keeps_a_grid_edited_in_engine(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib, no_grids=False)
    blob = _engine_analyses(drive, 1)

    _build(drive, lib, incremental=True)

    assert _row(drive, 1) == (1, blob)


def test_switching_off_restores_rekordbox_grids(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib)
    _engine_analyses(drive, 1)

    _build(drive, lib, no_grids=False, incremental=True)

    analyzed, beat = _row(drive, 1)
    data = decode_beat_data(beat)
    assert analyzed == 1
    assert data.default_beat_grid.markers != _ENGINE_GRID.default_beat_grid.markers
    assert data.default_beat_grid.markers[0].beat_number == -4


def test_unset_or_other_rate_engine_grid_is_not_kept(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive), _gridded(2, drive)])
    _build(drive, lib)
    _engine_analyses(drive, 1, BeatData(44100.0, 0.0, 0, BeatGrid(), BeatGrid()))
    _engine_analyses(
        drive,
        2,
        BeatData(48000.0, 0.0, 1, _ENGINE_GRID.default_beat_grid, _ENGINE_GRID.adjusted_beat_grid),
    )

    report = _build(drive, lib, incremental=True)

    assert _row(drive, 1)[0] == 0
    assert _row(drive, 2)[0] == 0
    assert report.grids is not None and report.grids["kept"] == 0


def test_analysis_playlist_lists_tracks_without_a_grid(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive), _gridded(2, drive), _gridded(3, drive)])
    _build(drive, lib)
    # Track 1: waveform only (filled by rb2engine), still no grid.
    _publish_fake_waveform(drive, 1, 44100 * 60)
    # Track 2: analysed by Engine, so it has both.
    _publish_fake_waveform(drive, 2, 44100 * 60)
    _engine_analyses(drive, 2)

    report = _build(drive, lib, incremental=True, name=NAME)

    assert _members(drive, NAME) == [1, 3]
    assert report.analysis_playlist is not None
    assert [t["engine_id"] for t in report.analysis_playlist["tracks"]] == [1, 3]


def test_analysis_playlist_ignores_grids_without_no_grids(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib, no_grids=False)
    _publish_fake_waveform(drive, 1, 44100 * 60)

    _build(drive, lib, no_grids=False, incremental=True, name=NAME)

    assert _members(drive, NAME) is None


def _verify(drive: Path, lib: SourceLibrary, *, engine_grids: bool):  # type: ignore[no-untyped-def]
    with _db(drive) as conn:
        return _verify_against_open_db(
            lib,
            conn,
            drive_root=drive,
            engine_lib=drive / "Engine Library",
            with_artwork=False,
            sample=None,
            engine_grids=engine_grids,
        )


def test_verify_skips_grid_diff_only_for_engine_grids(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib)

    assert _verify(drive, lib, engine_grids=True).discrepancies == []
    fields = {d.field for d in _verify(drive, lib, engine_grids=False).discrepancies}
    assert fields == {"beatgrid.default_markers", "beatgrid.adjusted_markers"}


def test_verify_still_rejects_an_undecodable_engine_grid(drive: Path) -> None:
    lib = _library(drive, [_gridded(1, drive)])
    _build(drive, lib)
    conn = sqlite3.connect(drive / "Engine Library" / "Database2" / "m.db")
    try:
        conn.execute("UPDATE PerformanceData SET beatData = ? WHERE trackId = 1", (b"junk",))
        conn.commit()
    finally:
        conn.close()

    fields = {d.field for d in _verify(drive, lib, engine_grids=True).discrepancies}
    assert fields == {"beat_data"}


# --- CLI ---------------------------------------------------------------------


def test_cli_no_grids_records_provenance_and_verifies(tmp_path: Path) -> None:
    stick = _cli_drive(tmp_path)
    runner = CliRunner()

    result = runner.invoke(main, ["convert", str(stick), "--no-artwork", "--no-grids"])
    assert result.exit_code == 0, result.output
    assert "beatgrids left to Engine DJ" in result.output

    engine = stick / "Engine Library"
    lines = (engine / "rb2engine-journal.jsonl").read_text().splitlines()
    journal = [json.loads(line) for line in lines]
    assert journal[-1]["grid_source"] == "engine"
    report = json.loads((engine / "rb2engine-report.json").read_text())
    assert report["grids"]["source"] == "engine"

    verify = runner.invoke(main, ["verify", str(stick), "--no-artwork"])
    assert verify.exit_code == 0, verify.output


def test_cli_rejects_no_grids_with_repair_grid(tmp_path: Path) -> None:
    stick = _cli_drive(tmp_path)
    result = CliRunner().invoke(main, ["convert", str(stick), "--no-grids", "--repair-grid"])
    assert result.exit_code == 2
    assert "--no-grids" in result.output
