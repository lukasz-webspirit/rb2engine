"""Incremental conversion: carry Engine-side state forward from the previous m.db.

WHY THIS MODULE EXISTS
----------------------
A full ``convert`` rebuilds ``m.db`` from scratch and allocates Track ids densely
in rekordbox-id order. That has three costs on a real stick:

* every run re-opens every audio file to extract artwork (the slowest phase);
* Track ids shift when a track is removed in rekordbox, so files keyed by
  Track id (``OverviewData/<uuid>/<id>.rgb``) and Engine's play history stop
  pointing at the right track;
* overview waveforms published by ``rb2engine waveforms`` are wiped, because
  ``overviewWaveFormData`` is never written by the converter.

Incremental mode keeps the safe build-locally-then-swap design of
``writer.build`` and only changes what goes *into* the new database:

* tracks that already exist keep their Engine Track id (matched by Engine
  path, then by rekordbox id);
* new tracks get ids above every id this library has ever used, so a deleted
  track's id is never recycled (Engine's own trigger forbids it too);
* when the audio file is unchanged (same size and mtime as recorded at the
  previous publish), the previous overview waveform and its trackData sample
  clock are carried over, and artwork is reused from the previous AlbumArt
  rows instead of re-reading the audio.

Everything else (tags, beatgrid, cues, loops, rating, playlists) is mapped from
rekordbox exactly as a full rebuild would, so rekordbox stays the source of
truth. Edits made in Engine to those fields are still replaced.

The one exception is ``convert --no-grids``, which hands beatgrids to Engine:
there the grid Engine DJ built or edited is carried for unchanged audio (see
``engine_grid_to_keep``) instead of being replaced by an empty one.

The per-file stamps live in ``Engine Library/rb2engine-state.json``. The state
is advisory: if it is missing, unreadable or belongs to a different library,
the build falls back to a full rebuild and says so in the report.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STATE_FILENAME = "rb2engine-state.json"
STATE_VERSION = 1


@dataclass(frozen=True, slots=True)
class FileStamp:
    """Cheap change detector for an audio file: size + mtime (nanoseconds)."""

    size: int
    mtime_ns: int


@dataclass(frozen=True, slots=True)
class PriorTrack:
    engine_id: int
    path: str
    rb_id: int | None
    stamp: FileStamp | None
    art_key: str | None
    overview: bytes | None
    track_data: bytes | None
    beat_data: bytes | None = None


class PriorArtwork(Mapping[str, bytes]):
    """content_key -> AlbumArt bytes from the previous m.db, read on demand.

    Album art can run to hundreds of megabytes on a large library, so only the
    keys are held in memory; each blob is fetched when the writer asks for it.
    """

    def __init__(self, m_db_path: Path | None = None, keys: Iterable[str] = ()) -> None:
        self._path = m_db_path
        self._keys = set(keys)
        self._conn: sqlite3.Connection | None = None
        self._extra: dict[str, bytes] = {}

    @classmethod
    def from_bytes(cls, blobs: Mapping[str, bytes]) -> PriorArtwork:
        """In-memory variant (tests, callers without a database)."""
        art = cls()
        art._extra = dict(blobs)
        art._keys = set(blobs)
        return art

    def __contains__(self, key: object) -> bool:
        return key in self._keys

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self._keys))

    def __len__(self) -> int:
        return len(self._keys)

    def __getitem__(self, key: str) -> bytes:
        if key not in self._keys:
            raise KeyError(key)
        if key in self._extra:
            return self._extra[key]
        if self._path is None:
            raise KeyError(key)
        if self._conn is None:
            self._conn = sqlite3.connect(Path(self._path).resolve().as_uri() + "?mode=ro", uri=True)
        row = self._conn.execute(
            "SELECT albumArt FROM AlbumArt WHERE hash = ? AND albumArt IS NOT NULL "
            "ORDER BY id LIMIT 1",
            (key,),
        ).fetchone()
        if row is None or not row[0]:
            raise KeyError(key)
        return bytes(row[0])

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


@dataclass
class PriorLibrary:
    """What the previous publish left behind, as far as incremental mode needs."""

    uuid: str
    schema: tuple[int, int, int]
    high_water: int
    by_path: dict[str, PriorTrack] = field(default_factory=dict)
    by_rb_id: dict[int, PriorTrack] = field(default_factory=dict)
    art_blobs: PriorArtwork = field(default_factory=PriorArtwork)

    def close(self) -> None:
        self.art_blobs.close()


@dataclass
class IncrementalStats:
    """Report section for an incremental run (``report.incremental``)."""

    mode: str = "full"  # "incremental" or "full"
    reason: str | None = None  # why a requested incremental run fell back
    tracks_kept_id: int = 0
    tracks_new: int = 0
    tracks_removed: int = 0
    waveforms_carried: int = 0
    artwork_reused: int = 0

    def to_json_obj(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "tracks_kept_id": self.tracks_kept_id,
            "tracks_new": self.tracks_new,
            "tracks_removed": self.tracks_removed,
            "waveforms_carried": self.waveforms_carried,
            "artwork_reused": self.artwork_reused,
        }


class PriorUnavailable(Exception):
    """The previous library cannot seed an incremental build; rebuild in full."""


# ---------------------------------------------------------------------------
# paths and stamps
# ---------------------------------------------------------------------------


def state_path(engine_lib: Path) -> Path:
    return Path(engine_lib) / STATE_FILENAME


def file_stamp(path: Path | str | None) -> FileStamp | None:
    if path is None:
        return None
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return FileStamp(size=int(st.st_size), mtime_ns=int(st.st_mtime_ns))


def absolute_audio_key(engine_lib: Path, engine_path: str) -> str:
    """Normalised absolute path of a Track.path (relative to Engine Library/)."""
    return os.path.normcase(os.path.normpath(Path(engine_lib).absolute() / engine_path))


def normalise_audio_path(path: Path | str) -> str:
    return os.path.normcase(os.path.normpath(Path(path).absolute()))


# ---------------------------------------------------------------------------
# loading the previous library
# ---------------------------------------------------------------------------


def _read_state(engine_lib: Path) -> dict[str, Any]:
    path = state_path(engine_lib)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise PriorUnavailable(f"no {STATE_FILENAME} from a previous conversion") from exc
    except OSError as exc:
        raise PriorUnavailable(f"cannot read {STATE_FILENAME}: {exc}") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise PriorUnavailable(f"{STATE_FILENAME} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
        raise PriorUnavailable(f"{STATE_FILENAME} has an unsupported version")
    if not isinstance(data.get("tracks"), dict):
        raise PriorUnavailable(f"{STATE_FILENAME} has no tracks table")
    return data


def _stamp_from_state(entry: Any) -> FileStamp | None:
    if not isinstance(entry, dict):
        return None
    size, mtime = entry.get("size"), entry.get("mtime_ns")
    if isinstance(size, int) and isinstance(mtime, int):
        return FileStamp(size=size, mtime_ns=mtime)
    return None


def load_prior(engine_lib: Path, m_db_path: Path) -> PriorLibrary:
    """Read the previous m.db (read-only) and the state file.

    Raises PriorUnavailable with a human-readable reason when incremental mode
    cannot be used; the caller then performs a normal full rebuild.
    """
    if not Path(m_db_path).is_file():
        raise PriorUnavailable("no existing Engine database on the drive")
    state = _read_state(engine_lib)
    tracks_state: dict[str, Any] = state["tracks"]

    uri = Path(m_db_path).resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise PriorUnavailable(f"cannot open existing m.db: {exc}") from exc
    try:
        info = conn.execute(
            "SELECT uuid, schemaVersionMajor, schemaVersionMinor, schemaVersionPatch "
            "FROM Information LIMIT 1"
        ).fetchone()
        if info is None or info[0] is None:
            raise PriorUnavailable("existing m.db has no Information row")
        uuid = str(info[0])
        schema = (int(info[1]), int(info[2]), int(info[3]))
        if state.get("database_uuid") != uuid:
            raise PriorUnavailable(f"{STATE_FILENAME} belongs to a different Engine library")

        art_by_id: dict[int, str] = {}
        for art_id, art_hash in conn.execute(
            "SELECT id, hash FROM AlbumArt WHERE albumArt IS NOT NULL AND length(albumArt) > 0"
        ):
            if art_hash:
                art_by_id[int(art_id)] = str(art_hash)

        prior = PriorLibrary(uuid=uuid, schema=schema, high_water=0)
        art_keys: set[str] = set()
        max_id = 0
        rows = conn.execute(
            "SELECT t.id, t.path, t.pdbImportKey, t.albumArtId, "
            "p.overviewWaveFormData, p.trackData, p.beatData "
            "FROM Track t LEFT JOIN PerformanceData p ON p.trackId = t.id "
            "ORDER BY t.id"
        )
        for raw_id, path, pdb_key, art_id, overview, track_data, beat_data in rows:
            track_id = int(raw_id)
            max_id = max(max_id, track_id)
            if not path:
                continue
            entry = tracks_state.get(path)
            art_key = None
            if art_id is not None and int(art_id) in art_by_id:
                art_key = art_by_id[int(art_id)]
                art_keys.add(art_key)
            rb_id = int(pdb_key) if pdb_key else None
            pt = PriorTrack(
                engine_id=track_id,
                path=str(path),
                rb_id=rb_id,
                stamp=_stamp_from_state(entry),
                art_key=art_key,
                overview=bytes(overview) if overview else None,
                track_data=bytes(track_data) if track_data else None,
                beat_data=bytes(beat_data) if beat_data else None,
            )
            prior.by_path.setdefault(pt.path, pt)
            if rb_id is not None:
                prior.by_rb_id.setdefault(rb_id, pt)
        seq_row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'Track'").fetchone()
    except sqlite3.Error as exc:
        raise PriorUnavailable(f"cannot read existing m.db: {exc}") from exc
    finally:
        conn.close()

    prior.art_blobs = PriorArtwork(Path(m_db_path), art_keys)
    state_hw = state.get("high_water")
    prior.high_water = max(
        max_id,
        int(seq_row[0]) if seq_row and seq_row[0] is not None else 0,
        state_hw if isinstance(state_hw, int) else 0,
    )
    return prior


def artwork_cache(engine_lib: Path) -> dict[str, tuple[tuple[int, int], str | None]]:
    """Map absolute audio path -> (stamp, artwork content key) from the state file.

    The stamp is a plain ``(size, mtime_ns)`` tuple so the reader does not
    depend on the writer. Used by the reader to skip opening audio files whose
    artwork is already known. Returns {} when there is no usable state (the
    reader then extracts artwork normally).
    """
    try:
        state = _read_state(engine_lib)
    except PriorUnavailable:
        return {}
    out: dict[str, tuple[tuple[int, int], str | None]] = {}
    for engine_path, entry in state["tracks"].items():
        stamp = _stamp_from_state(entry)
        if stamp is None or not isinstance(entry, dict) or "art" not in entry:
            continue
        art = entry["art"]
        out[absolute_audio_key(engine_lib, engine_path)] = (
            (stamp.size, stamp.mtime_ns),
            art if isinstance(art, str) and art else None,
        )
    return out


# ---------------------------------------------------------------------------
# planning ids
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TrackPlan:
    engine_id: int
    prior: PriorTrack | None  # None = new track


def plan_track_ids(
    tracks: Sequence[tuple[str, int | None]],
    prior: PriorLibrary,
) -> tuple[list[TrackPlan], int]:
    """Assign an Engine id to each (engine_path, rb_id), in input order.

    Match order: exact Engine path, then rekordbox id when that prior track's
    path is not used by any incoming track (a file moved or renamed in
    rekordbox). Each prior track is claimed at most once. Unmatched tracks get
    fresh ids above ``prior.high_water`` in input order, which is deterministic
    for a given input and prior library.

    Returns (plans, removed_count).
    """
    incoming_paths = {path for path, _ in tracks}
    claimed: set[int] = set()
    plans: list[TrackPlan | None] = [None] * len(tracks)

    for i, (path, _rb) in enumerate(tracks):
        pt = prior.by_path.get(path)
        if pt is not None and pt.engine_id not in claimed:
            claimed.add(pt.engine_id)
            plans[i] = TrackPlan(engine_id=pt.engine_id, prior=pt)

    for i, (_path, rb_id) in enumerate(tracks):
        if plans[i] is not None or rb_id is None:
            continue
        pt = prior.by_rb_id.get(rb_id)
        if pt is None or pt.engine_id in claimed or pt.path in incoming_paths:
            continue
        claimed.add(pt.engine_id)
        plans[i] = TrackPlan(engine_id=pt.engine_id, prior=pt)

    next_id = prior.high_water
    result: list[TrackPlan] = []
    for maybe_plan in plans:
        if maybe_plan is None:
            next_id += 1
            result.append(TrackPlan(engine_id=next_id, prior=None))
        else:
            result.append(maybe_plan)

    prior_ids = {pt.engine_id for pt in prior.by_path.values()}
    removed = len(prior_ids - claimed)
    return result, removed


def can_carry_waveform(plan: TrackPlan, stamp: FileStamp | None) -> bool:
    """Carry overview + sample clock only when the very same audio file is unchanged."""
    pt = plan.prior
    return (
        pt is not None
        and pt.overview is not None
        and pt.track_data is not None
        and pt.stamp is not None
        and stamp is not None
        and pt.stamp == stamp
    )


def _grid_signature(markers: Iterable[Any]) -> list[tuple[int, int, int]]:
    """Marker identity as verify compares it (whole samples, numbering)."""
    return [(int(m.sample_offset), int(m.beat_number), int(m.number_of_beats)) for m in markers]


def _same_beats(stored: Iterable[Any], today: Iterable[Any], origin: int) -> bool:
    """Whether *stored* is *today*'s grid moved *origin* samples later.

    The end marker is left out: it is extrapolated past the track's end, so
    moving the beats can move it by a whole beat. Offsets match within a
    sample (whole-sample truncation on either side).
    """
    old, new = list(stored), list(today)
    if len(old) < 2 or len(old) != len(new):
        return False
    return all(
        int(a.beat_number) == int(b.beat_number)
        and abs(float(a.sample_offset) - (float(b.sample_offset) + origin)) <= 1
        for a, b in zip(old[:-1], new[:-1], strict=True)
    )


def engine_grid_to_keep(
    plan: TrackPlan,
    stamp: FileStamp | None,
    *,
    sample_rate: float,
    rekordbox_grid: Any,
    origin_samples: int = 0,
) -> Any | None:
    """The previous database's grid for this track when Engine made or edited it.

    Used by ``convert --no-grids``. Returns an ``EngineBeatGrid`` or None.

    Kept only when the very same audio file is unchanged (size + mtime), the
    stored grid decodes, is set, has markers at the same sample rate, and is
    not simply the grid rekordbox gives today. The last rule keeps a library
    converted before ``--no-grids`` from holding on to rekordbox's grids: those
    were written by us, not by Engine, and are dropped like any other.
    Grids written before positions were moved to Engine's time origin are
    rekordbox's grid moved back by *origin_samples*, and are dropped too.
    """
    from rb2engine.ir_engine import EngineBeatGrid, EngineBeatMarker
    from rb2engine.writer.blobs import decode_beat_data

    pt = plan.prior
    if pt is None or pt.beat_data is None or pt.stamp is None or stamp != pt.stamp:
        return None
    try:
        data = decode_beat_data(pt.beat_data)
    except ValueError as exc:
        logger.warning("track %s: not keeping Engine grid: %s", plan.engine_id, exc)
        return None
    default = data.default_beat_grid.markers
    adjusted = data.adjusted_beat_grid.markers
    if not data.is_beatgrid_set or not (default or adjusted):
        return None
    if data.sample_rate != sample_rate:
        return None
    if rekordbox_grid is not None and (
        _grid_signature(default) == _grid_signature(rekordbox_grid.default_markers)
        and _grid_signature(adjusted) == _grid_signature(rekordbox_grid.adjusted_markers)
    ):
        return None
    if (
        rekordbox_grid is not None
        and origin_samples
        and _same_beats(default, rekordbox_grid.default_markers, origin_samples)
        and _same_beats(adjusted, rekordbox_grid.adjusted_markers, origin_samples)
    ):
        return None

    def markers(grid: Iterable[Any]) -> list[Any]:
        return [
            EngineBeatMarker(
                sample_offset=m.sample_offset,
                beat_number=m.beat_number,
                number_of_beats=m.number_of_beats,
                unknown=m.unknown,
            )
            for m in grid
        ]

    return EngineBeatGrid(
        default_markers=markers(default),
        adjusted_markers=markers(adjusted),
        is_beatgrid_set=True,
    )


# ---------------------------------------------------------------------------
# state file
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StateEntry:
    engine_path: str
    engine_id: int
    rb_id: int | None
    stamp: FileStamp | None
    art_key: str | None
    art_known: bool = True
    """False when artwork was not extracted this run (--no-artwork): the next
    run must not treat "no key" as "no artwork"."""


def write_state(
    engine_lib: Path,
    *,
    database_uuid: str,
    high_water: int,
    entries: Iterable[StateEntry],
) -> Path:
    """Atomically write the state file next to Database2/.

    Content is sorted and free of wall-clock time so identical runs produce an
    identical file.
    """
    tracks: dict[str, Any] = {}
    for e in sorted(entries, key=lambda x: x.engine_path):
        entry: dict[str, Any] = {
            "engine_id": e.engine_id,
            "rb_id": e.rb_id,
            "size": e.stamp.size if e.stamp else None,
            "mtime_ns": e.stamp.mtime_ns if e.stamp else None,
        }
        if e.art_known:
            entry["art"] = e.art_key
        tracks[e.engine_path] = entry
    payload = {
        "version": STATE_VERSION,
        "database_uuid": database_uuid,
        "high_water": int(high_water),
        "tracks": tracks,
    }
    target = state_path(engine_lib)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    with tmp.open("r+b") as stream:
        os.fsync(stream.fileno())
    os.replace(tmp, target)
    return target


def remove_stale_state_tmp(engine_lib: Path) -> None:
    tmp = state_path(engine_lib).with_name(STATE_FILENAME + ".tmp")
    if tmp.exists():
        try:
            tmp.unlink()
        except OSError as exc:
            logger.warning("could not remove stray %s: %s", tmp, exc)


def describe_prior_mismatch(
    prior: PriorLibrary,
    *,
    schema: tuple[int, int, int],
    db_uuid: str | None,
) -> str | None:
    """Reason the prior library cannot seed this build, or None if it can."""
    if prior.schema != schema:
        return (
            f"target schema {'.'.join(map(str, schema))} differs from the existing "
            f"database's {'.'.join(map(str, prior.schema))}"
        )
    if db_uuid is not None and db_uuid != prior.uuid:
        return "--database-uuid differs from the existing database"
    return None


__all__ = [
    "STATE_FILENAME",
    "FileStamp",
    "IncrementalStats",
    "PriorArtwork",
    "PriorLibrary",
    "PriorTrack",
    "PriorUnavailable",
    "StateEntry",
    "TrackPlan",
    "absolute_audio_key",
    "artwork_cache",
    "can_carry_waveform",
    "describe_prior_mismatch",
    "engine_grid_to_keep",
    "file_stamp",
    "load_prior",
    "normalise_audio_path",
    "plan_track_ids",
    "remove_stale_state_tmp",
    "state_path",
    "write_state",
]
