"""--incremental: stable Engine ids, carried waveforms and artwork, safe fallback.

WHY: a full rebuild renumbers Track ids densely, so deleting one track in
rekordbox shifts every later id. OverviewData/<uuid>/<id>.rgb files and Engine
history are keyed by those ids, and published overview waveforms are wiped on
every run. Incremental mode must fix that without ever trading away the
rekordbox-is-truth contract: tags, grids and cues still come from the source.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from rb2engine.ir import SourceArtwork, SourceLibrary, SourcePlaylist, SourceTrack
from rb2engine.ir_engine import artwork_content_hash
from rb2engine.reader.library import _cached_artwork
from rb2engine.report import ConversionReport
from rb2engine.writer import carry
from rb2engine.writer.blobs import TrackData, decode_track_data, encode_track_data
from rb2engine.writer.build import build_library

_PNG_A = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c6360f8cfc0000000030001f9c4e2c50000000049454e44ae426082"
)
_PNG_B = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c49444154789c6368f8ffc0000000030001fbcdc28d0000000049454e44ae426082"
)
_FAKE_OVERVIEW = b"\x00\x00\x00\x10overview-bytes!!"


def _track(rb_id: int, drive: Path, *, name: str | None = None, **kw: object) -> SourceTrack:
    filename = name or f"{rb_id}.mp3"
    audio = drive / "Contents" / filename
    audio.parent.mkdir(parents=True, exist_ok=True)
    if not audio.is_file():
        audio.write_bytes(b"ID3fake-audio-" + str(rb_id).encode())
    base = dict(  # noqa: C408 - kwargs form keeps this fixture readable
        rb_id=rb_id,
        title=f"Track {rb_id}",
        artist="Artist",
        album="Album",
        genre="Genre",
        label="",
        comment="",
        composer="",
        remixer="",
        year=2020,
        track_number=1,
        disc_number=None,
        bpm=128.0,
        key_name="Am",
        rating=0,
        play_count=0,
        bitrate=320,
        file_size=audio.stat().st_size,
        file_type="mp3",
        sample_rate=44100,
        duration_s=60,
        total_samples=44100 * 60,
        raw_path=f"/Contents/{filename}",
        resolved_path=audio,
        beatgrid=None,
        cues=[],
        artwork=None,
    )
    base.update(kw)
    return SourceTrack(**base)  # type: ignore[arg-type]


def _library(drive: Path, tracks: list[SourceTrack]) -> SourceLibrary:
    return SourceLibrary(
        drive_root=drive,
        tracks={t.rb_id: t for t in tracks},
        playlists=[
            SourcePlaylist(
                rb_id=10,
                parent_rb_id=0,
                name="Set",
                sort_order=0,
                is_folder=False,
                track_rb_ids=[t.rb_id for t in tracks],
            )
        ],
        warnings=[],
    )


@pytest.fixture()
def drive(tmp_path: Path) -> Path:
    d = tmp_path / "stick"
    (d / "Contents").mkdir(parents=True)
    (d / "PIONEER").mkdir()
    (d / "PIONEER" / "export.pdb").write_bytes(b"export")
    return d


def _build(drive: Path, lib: SourceLibrary, *, incremental: bool = False) -> ConversionReport:
    report = ConversionReport()
    build_library(lib, drive_root=drive, report=report, incremental=incremental)
    return report


def _db(drive: Path) -> sqlite3.Connection:
    path = drive / "Engine Library" / "Database2" / "m.db"
    return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)


def _ids_by_title(drive: Path) -> dict[str, int]:
    with _db(drive) as conn:
        return {t: int(i) for i, t in conn.execute("SELECT id, title FROM Track")}


def _playlist_track_ids(drive: Path) -> list[int]:
    with _db(drive) as conn:
        rows = conn.execute(
            "SELECT id, trackId, nextEntityId FROM PlaylistEntity"
        ).fetchall()
    by_id = {r[0]: (r[1], r[2]) for r in rows}
    targets = {nxt for _, nxt in by_id.values()}
    head = next(i for i in by_id if i not in targets)
    out = []
    cur = head
    while cur:
        track_id, nxt = by_id[cur]
        out.append(int(track_id))
        cur = nxt
    return out


def _publish_fake_waveform(drive: Path, track_id: int, samples: int) -> None:
    """Stand in for `rb2engine waveforms` publication: overview + sample clock."""
    path = drive / "Engine Library" / "Database2" / "m.db"
    conn = sqlite3.connect(path)
    try:
        (blob,) = conn.execute(
            "SELECT trackData FROM PerformanceData WHERE trackId = ?", (track_id,)
        ).fetchone()
        td = decode_track_data(blob)
        conn.execute(
            "UPDATE PerformanceData SET overviewWaveFormData = ?, trackData = ? "
            "WHERE trackId = ?",
            (_FAKE_OVERVIEW, encode_track_data(replace(td, samples=samples)), track_id),
        )
        conn.commit()
    finally:
        conn.close()


def _perf(drive: Path, track_id: int) -> tuple[bytes | None, TrackData]:
    with _db(drive) as conn:
        overview, td = conn.execute(
            "SELECT overviewWaveFormData, trackData FROM PerformanceData WHERE trackId = ?",
            (track_id,),
        ).fetchone()
    return overview, decode_track_data(td)


# ---------------------------------------------------------------------------


def test_full_build_writes_state_file(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive)]))
    state = json.loads((drive / "Engine Library" / carry.STATE_FILENAME).read_text())
    assert state["version"] == carry.STATE_VERSION
    assert state["high_water"] == 2
    entries = state["tracks"]
    assert {e["engine_id"] for e in entries.values()} == {1, 2}
    assert {e["rb_id"] for e in entries.values()} == {1, 2}
    assert all(isinstance(e["size"], int) and isinstance(e["mtime_ns"], int)
               for e in entries.values())


def test_unchanged_source_incremental_equals_full_rebuild(drive: Path) -> None:
    lib = _library(drive, [_track(1, drive), _track(2, drive)])
    _build(drive, lib)
    with _db(drive) as conn:
        before = "\n".join(conn.iterdump())
    report = _build(drive, lib, incremental=True)
    with _db(drive) as conn:
        after = "\n".join(conn.iterdump())
    assert report.incremental is not None
    assert report.incremental["mode"] == "incremental"
    assert report.incremental["tracks_kept_id"] == 2
    assert report.incremental["tracks_new"] == 0
    assert before == after


def test_removed_track_does_not_shift_ids_and_new_ids_are_never_recycled(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive), _track(3, drive)]))
    assert _ids_by_title(drive) == {"Track 1": 1, "Track 2": 2, "Track 3": 3}

    report = _build(
        drive, _library(drive, [_track(2, drive), _track(3, drive), _track(4, drive)]),
        incremental=True,
    )
    ids = _ids_by_title(drive)
    # A full rebuild would renumber 2→1, 3→2, 4→3.
    assert ids == {"Track 2": 2, "Track 3": 3, "Track 4": 4}
    assert _playlist_track_ids(drive) == [2, 3, 4]
    assert report.incremental is not None
    assert report.incremental["tracks_removed"] == 1
    assert report.incremental["tracks_new"] == 1

    # Re-adding rb 1 later must not reuse its old id 1 either: Engine forbids
    # recycling, and history keyed on id 1 belongs to the old track.
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive)]), incremental=True)
    assert _ids_by_title(drive) == {"Track 1": 5, "Track 2": 2}
    _build(drive, _library(drive, [_track(2, drive)]), incremental=True)
    _build(drive, _library(drive, [_track(2, drive), _track(6, drive)]), incremental=True)
    assert _ids_by_title(drive)["Track 6"] == 6
    with _db(drive) as conn:
        (seq,) = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='Track'").fetchone()
    assert seq >= 6


def test_moved_file_keeps_id_via_rekordbox_id(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive)]))
    moved = _track(2, drive, name="renamed.mp3")
    _build(drive, _library(drive, [_track(1, drive), moved]), incremental=True)
    with _db(drive) as conn:
        row = conn.execute("SELECT id, path FROM Track WHERE pdbImportKey = 2").fetchone()
    assert row[0] == 2
    assert row[1].endswith("renamed.mp3")


def test_waveform_carried_when_audio_unchanged_and_tags_still_from_rekordbox(
    drive: Path,
) -> None:
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive)]))
    _publish_fake_waveform(drive, 1, samples=2_646_123)

    retagged = _track(1, drive, title="New Title", key_name="Gm", rating=4)
    report = _build(drive, _library(drive, [retagged, _track(2, drive)]), incremental=True)

    overview, td = _perf(drive, 1)
    assert overview == _FAKE_OVERVIEW
    assert td.samples == 2_646_123  # waveform clock travels with the waveform
    with _db(drive) as conn:
        title, key, rating = conn.execute(
            "SELECT title, key, rating FROM Track WHERE id = 1"
        ).fetchone()
    assert title == "New Title"
    assert rating == 80
    assert td.key == key  # key comes from this build, not the carried blob
    assert report.incremental is not None
    assert report.incremental["waveforms_carried"] == 1


def test_waveform_dropped_when_audio_file_changed(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive)]))
    _publish_fake_waveform(drive, 1, samples=123)
    (drive / "Contents" / "1.mp3").write_bytes(b"ID3re-encoded-audio-much-longer")
    _build(drive, _library(drive, [_track(1, drive)]), incremental=True)
    overview, td = _perf(drive, 1)
    assert overview is None
    assert td.samples == 44100 * 60


def test_full_rebuild_still_wipes_waveforms(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive)]))
    _publish_fake_waveform(drive, 1, samples=123)
    _build(drive, _library(drive, [_track(1, drive)]))
    assert _perf(drive, 1)[0] is None


def test_artwork_bytes_reused_from_previous_database(drive: Path) -> None:
    art_path = drive / "cover.png"
    art_path.write_bytes(_PNG_A)
    key = artwork_content_hash(_PNG_A)
    art = SourceArtwork(content_key=key, path=art_path, source="pdb")
    _build(drive, _library(drive, [_track(1, drive, artwork=art)]))

    art_path.unlink()  # a re-read would now fail: the bytes must come from m.db
    report = _build(drive, _library(drive, [_track(1, drive, artwork=art)]), incremental=True)
    with _db(drive) as conn:
        rows = conn.execute(
            "SELECT a.hash, a.albumArt FROM Track t JOIN AlbumArt a ON a.id = t.albumArtId"
        ).fetchall()
    assert rows == [(key, _PNG_A)]
    assert report.incremental is not None
    assert report.incremental["artwork_reused"] == 1


def test_falls_back_to_full_rebuild_without_state(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive), _track(2, drive)]))
    (drive / "Engine Library" / carry.STATE_FILENAME).unlink()
    report = _build(drive, _library(drive, [_track(2, drive)]), incremental=True)
    assert report.incremental is not None
    assert report.incremental["mode"] == "full"
    assert "rb2engine-state.json" in report.incremental["reason"]
    assert _ids_by_title(drive) == {"Track 2": 1}  # dense, as a full rebuild


def test_falls_back_when_state_belongs_to_another_library(drive: Path) -> None:
    _build(drive, _library(drive, [_track(1, drive)]))
    state_file = drive / "Engine Library" / carry.STATE_FILENAME
    state = json.loads(state_file.read_text())
    state["database_uuid"] = "00000000-0000-0000-0000-000000000000"
    state_file.write_text(json.dumps(state))
    report = _build(drive, _library(drive, [_track(1, drive)]), incremental=True)
    assert report.incremental is not None
    assert report.incremental["mode"] == "full"
    assert "different Engine library" in report.incremental["reason"]


def test_incremental_on_fresh_drive_is_a_full_build(drive: Path) -> None:
    report = _build(drive, _library(drive, [_track(1, drive)]), incremental=True)
    assert report.incremental is not None
    assert report.incremental["mode"] == "full"
    assert _ids_by_title(drive) == {"Track 1": 1}


def test_full_build_report_has_no_incremental_section(drive: Path) -> None:
    report = _build(drive, _library(drive, [_track(1, drive)]))
    assert report.incremental is None
    assert report.to_json_obj()["incremental"] is None


# --- planning and reader cache, without a database ---------------------------


def _prior(tracks: list[carry.PriorTrack], high_water: int) -> carry.PriorLibrary:
    prior = carry.PriorLibrary(uuid="u", schema=(3, 0, 2), high_water=high_water)
    for t in tracks:
        prior.by_path[t.path] = t
        if t.rb_id is not None:
            prior.by_rb_id[t.rb_id] = t
    return prior


def _pt(engine_id: int, path: str, rb_id: int | None) -> carry.PriorTrack:
    return carry.PriorTrack(engine_id, path, rb_id, None, None, None, None)


def test_plan_path_match_wins_over_rekordbox_id() -> None:
    prior = _prior([_pt(1, "a", 10), _pt(2, "b", 20)], high_water=2)
    # rekordbox renumbered: the files are what stay put, so path decides.
    plans, removed = carry.plan_track_ids([("a", 20), ("b", 10)], prior)
    assert [p.engine_id for p in plans] == [1, 2]
    assert removed == 0


def test_plan_duplicate_paths_get_distinct_ids() -> None:
    prior = _prior([_pt(1, "a", 10)], high_water=7)
    plans, _ = carry.plan_track_ids([("a", 10), ("a", 11)], prior)
    assert [p.engine_id for p in plans] == [1, 8]


def test_explicit_ids_must_ascend(drive: Path) -> None:
    from rb2engine.mapper.track import map_track
    from rb2engine.writer.database import create_m_db
    from rb2engine.writer.tracks import insert_tracks

    conn = create_m_db(drive / "t.db", schema=(3, 0, 2), uuid=None)
    eng = drive / "Engine Library"
    eng.mkdir(exist_ok=True)
    tracks = [
        map_track(_track(i, drive), drive_root=drive, engine_library_dir=eng) for i in (1, 2)
    ]
    with pytest.raises(ValueError, match="ascending"):
        insert_tracks(conn, tracks, ids=[5, 3])
    conn.close()


def test_reader_artwork_cache_hit_miss_and_unknown(drive: Path) -> None:
    audio = drive / "Contents" / "x.mp3"
    audio.write_bytes(b"ID3audio")
    st = audio.stat()
    key = carry.normalise_audio_path(audio)

    hit = _cached_artwork(audio, {key: ((st.st_size, st.st_mtime_ns), "abc")})
    assert hit is not None and hit[0] is not None and hit[0].content_key == "abc"

    no_art = _cached_artwork(audio, {key: ((st.st_size, st.st_mtime_ns), None)})
    assert no_art == (None,)

    stale = _cached_artwork(audio, {key: ((st.st_size + 1, st.st_mtime_ns), "abc")})
    assert stale is None


def test_state_without_artwork_is_not_trusted_as_no_artwork(drive: Path) -> None:
    eng = drive / "Engine Library"
    eng.mkdir()
    carry.write_state(
        eng,
        database_uuid="u",
        high_water=1,
        entries=[
            carry.StateEntry("../Contents/1.mp3", 1, 1, carry.FileStamp(1, 2), None,
                             art_known=False),
            carry.StateEntry("../Contents/2.mp3", 2, 2, carry.FileStamp(1, 2), None),
        ],
    )
    cache = carry.artwork_cache(eng)
    assert carry.absolute_audio_key(eng, "../Contents/1.mp3") not in cache
    assert cache[carry.absolute_audio_key(eng, "../Contents/2.mp3")] == ((1, 2), None)
