#!/usr/bin/env python3
"""Read-only probe: how far apart are rekordbox's and Engine's time origins?

For every track Engine DJ has analysed (isAnalyzed = 1, grid set), compare
Engine's grid with rekordbox's grid for the same audio. Both put beat lines on
the same transients, so the median phase difference is the offset between
the two time origins. Also reports whether Engine rewrote any hot cue.

WHY THIS EXISTS
---------------
After ``convert --no-grids`` and Engine DJ's own analysis, rekordbox hot cues
looked about 50 ms off Engine's grid. Either Engine rewrote the cues, or the
two programs count time from different origins (MP3 encoder delay is the first
suspect). This tells which, and by how much per file type, so a correction can
be based on measurements rather than a guess.

Usage (from the repo root, with the stick mounted and some tracks analysed):

    .venv/bin/python tools/probe_cue_offset.py /Volumes/STICK

Opens m.db read-only; writes nothing.
"""

from __future__ import annotations

import sqlite3
import statistics
import sys
from collections import defaultdict
from itertools import pairwise
from pathlib import Path

from rb2engine.mapper.track import map_track
from rb2engine.reader.library import read_library
from rb2engine.writer.blobs import decode_beat_data, decode_quick_cues


def encoder_tag(path: Path) -> str:
    head = path.read_bytes()[:8192] if path.is_file() else b""
    for tag in (b"LAME", b"Lavf", b"Lavc"):
        if tag in head:
            return tag.decode()
    return "none"


def phase_offset_ms(rb_samples: list[int], markers, rate: float) -> float | None:
    """Median (rekordbox - Engine) beat-phase difference in ms."""
    marks = [(m.sample_offset, m.beat_number) for m in markers]
    if len(marks) < 2:
        return None
    deltas = []
    for s in rb_samples:
        for (o0, n0), (o1, n1) in pairwise(marks):
            if o0 <= s <= o1 and n1 > n0:
                spb = (o1 - o0) / (n1 - n0)
                beat = (s - o0) / spb
                deltas.append((beat - round(beat)) * spb)
                break
    if len(deltas) < 16:
        return None
    return statistics.median(deltas) / rate * 1000


def main(drive: Path) -> None:
    engine_lib = drive / "Engine Library"
    lib = read_library(drive, with_anlz=True, with_artwork=False)
    conn = sqlite3.connect(
        (engine_lib / "Database2" / "m.db").resolve().as_uri() + "?mode=ro", uri=True
    )
    rows = {
        path: (analyzed, beat, cues)
        for path, analyzed, beat, cues in conn.execute(
            "SELECT t.path, t.isAnalyzed, p.beatData, p.quickCues FROM Track t "
            "JOIN PerformanceData p ON p.trackId = t.id"
        )
    }
    groups: dict[str, list[float]] = defaultdict(list)
    moved_cues = 0
    for src in lib.tracks.values():
        if src.resolved_path is None or not src.beatgrid or not src.sample_rate:
            continue
        expected = map_track(src, drive_root=drive, engine_library_dir=engine_lib)
        row = rows.get(expected.path)
        if row is None or not row[0] or not row[1]:
            continue
        data = decode_beat_data(row[1])
        if not data.is_beatgrid_set:
            continue
        beats = src.beatgrid.beats
        rb_period = (beats[-1].sample_offset - beats[0].sample_offset) / max(1, len(beats) - 1)
        markers = data.adjusted_beat_grid.markers or data.default_beat_grid.markers
        offset = phase_offset_ms(
            [b.sample_offset for b in src.beatgrid.beats], markers, src.sample_rate
        )
        cues_now = [round(c.sample_offset) for c in decode_quick_cues(row[2]).cues]
        cues_rb = [round(c.sample_offset) for c in expected.quick_cues]
        moved = cues_now != cues_rb
        moved_cues += moved
        kind = f"{src.resolved_path.suffix.lower()}/{encoder_tag(src.resolved_path)}"
        shown = "n/a" if offset is None else f"{offset:+7.1f} ms"
        print(
            f"{kind:12} {shown}  period {rb_period / src.sample_rate * 1000:6.1f} ms"
            f"{'  CUES REWRITTEN BY ENGINE' if moved else ''}  {src.title}"
        )
        if offset is not None:
            groups[kind].append(offset)
    print("\nMedian rekordbox-minus-Engine offset by file type:")
    for kind, values in sorted(groups.items()):
        print(
            f"  {kind:12} {statistics.median(values):+7.1f} ms  "
            f"(spread {min(values):+.1f}..{max(values):+.1f}, {len(values)} tracks)"
        )
    print(f"\nTracks whose hot cues differ from rekordbox: {moved_cues}")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
