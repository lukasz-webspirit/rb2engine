#!/usr/bin/env python3
"""Read-only probe: how far apart are rekordbox's and Engine's time origins?

WHY THIS EXISTS
---------------
After ``convert --no-grids`` and Engine DJ's own analysis, rekordbox hot cues
looked about 50 ms off Engine's grid. Either Engine rewrote the cues, or the
two programs count time from different origins. This tells which, and by how
much per kind of file, so a correction can be based on measurements rather
than a guess.

For every track Engine DJ has analysed (isAnalyzed = 1, grid set), compare
Engine's grid with rekordbox's grid for the same audio. Both put beat lines on
the same transients, so the median phase difference is the offset between the
two time origins. Positive: rekordbox places beats (and so cues) later.

MP3s are grouped by what their first audio frame carries: a Xing/Info/VBRI
header, the encoder named in it, and the LAME encoder delay. The ID3 tag is
skipped first, so large embedded artwork does not hide the header.

Usage (from the repo root, with the stick mounted and some tracks analysed):

    .venv/bin/python tools/probe_cue_offset.py /Volumes/STICK
    .venv/bin/python tools/probe_cue_offset.py /Volumes/STICK --csv offsets.csv

Opens m.db read-only; writes nothing on the stick.
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import statistics
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

from rb2engine.mapper.track import map_track
from rb2engine.overviews.decoder import mpeg_header
from rb2engine.reader.library import read_library
from rb2engine.writer.blobs import decode_beat_data, decode_quick_cues

BIN_MS = 10
LOW_MS, HIGH_MS = -60, 110


def _id3_end(head: bytes) -> int:
    if head[:3] != b"ID3" or len(head) < 10:
        return 0
    size = 0
    for byte in head[6:10]:
        size = (size << 7) | (byte & 0x7F)
    return 10 + size + (10 if head[5] & 0x10 else 0)


def mp3_kind(path: Path) -> dict[str, object]:
    """Describe the first MPEG frame: header tag, encoder, LAME delay, junk."""
    info: dict[str, object] = {"tag": "?", "encoder": "", "delay": None, "junk": 0}
    try:
        with path.open("rb") as f:
            head = f.read(10)
            start = _id3_end(head)
            f.seek(start)
            data = f.read(65536)
    except OSError:
        return info
    for offset in range(len(data) - 4):
        header = mpeg_header(int.from_bytes(data[offset : offset + 4], "big"))
        if not header:
            continue
        follow = offset + int(header["frame_bytes"])
        if follow + 4 > len(data) or not mpeg_header(
            int.from_bytes(data[follow : follow + 4], "big")
        ):
            continue
        info["junk"] = offset
        at = offset + 4 + int(header["side_info_bytes"])
        tag = data[at : at + 4]
        if data[offset + 36 : offset + 40] == b"VBRI":
            info["tag"] = "VBRI"
            return info
        if tag not in (b"Xing", b"Info"):
            info["tag"] = "plain"
            return info
        info["tag"] = tag.decode()
        flags = int.from_bytes(data[at + 4 : at + 8], "big")
        cur = at + 8 + 4 * bool(flags & 1) + 4 * bool(flags & 2) + 100 * bool(flags & 4)
        cur += 4 * bool(flags & 8)
        encoder = data[cur : cur + 9].rstrip(b"\0").decode("ascii", "replace")
        info["encoder"] = encoder[:4] if encoder[:4].isalpha() else ""
        if info["encoder"] in ("LAME", "Lavc", "Lavf") and cur + 24 <= len(data):
            info["delay"] = int.from_bytes(data[cur + 21 : cur + 24], "big") >> 12
        return info
    info["tag"] = "no-frame"
    return info


def group_of(path: Path) -> tuple[str, dict[str, object]]:
    suffix = path.suffix.lower()
    if suffix != ".mp3":
        return suffix, {}
    kind = mp3_kind(path)
    label = f".mp3 {kind['tag']}"
    if kind["encoder"]:
        label += f"/{kind['encoder']}"
    if kind["delay"] is not None:
        label += f" delay={kind['delay']}"
    if kind["junk"]:
        label += " +junk"
    return label, kind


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


def histogram(values: list[float]) -> str:
    bins = Counter(
        "<" if v < LOW_MS else ">" if v >= HIGH_MS else int((v - LOW_MS) // BIN_MS) for v in values
    )
    parts = [f"<{LOW_MS}:{bins['<']}"] if bins["<"] else []
    for i in range((HIGH_MS - LOW_MS) // BIN_MS):
        if bins[i]:
            parts.append(f"{LOW_MS + i * BIN_MS:+d}..{LOW_MS + (i + 1) * BIN_MS:+d}:{bins[i]}")
    if bins[">"]:
        parts.append(f">={HIGH_MS}:{bins['>']}")
    return "  ".join(parts)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("drive", type=Path)
    parser.add_argument("--csv", type=Path, help="also write one row per track here")
    parser.add_argument("--tracks", action="store_true", help="print one line per track")
    args = parser.parse_args()

    drive: Path = args.drive
    engine_lib = drive / "Engine Library"
    lib = read_library(drive, with_anlz=True, with_artwork=False)
    uri = (engine_lib / "Database2" / "m.db").resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    rows = {
        path: (analyzed, beat, cues)
        for path, analyzed, beat, cues in conn.execute(
            "SELECT t.path, t.isAnalyzed, p.beatData, p.quickCues FROM Track t "
            "JOIN PerformanceData p ON p.trackId = t.id"
        )
    }
    groups: dict[str, list[float]] = defaultdict(list)
    records: list[dict[str, object]] = []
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
        markers = data.adjusted_beat_grid.markers or data.default_beat_grid.markers
        offset = phase_offset_ms(
            [b.sample_offset for b in src.beatgrid.beats], markers, src.sample_rate
        )
        cues_now = [round(c.sample_offset) for c in decode_quick_cues(row[2]).cues]
        cues_rb = [round(c.sample_offset) for c in expected.quick_cues]
        moved = cues_now != cues_rb
        moved_cues += moved
        label, kind = group_of(src.resolved_path)
        records.append(
            {
                "group": label,
                "offset_ms": None if offset is None else round(offset, 2),
                "sample_rate": src.sample_rate,
                "bpm": src.beatgrid.beats[0].bpm,
                "cues_rewritten": moved,
                "junk_bytes": kind.get("junk", ""),
                "title": src.title,
                "path": str(src.resolved_path),
            }
        )
        if args.tracks:
            shown = "n/a" if offset is None else f"{offset:+7.1f} ms"
            flag = "  CUES REWRITTEN BY ENGINE" if moved else ""
            print(f"{label:34} {shown}{flag}  {src.title}")
        if offset is not None:
            groups[label].append(offset)

    print("rekordbox-minus-Engine offset by kind of file (ms):\n")
    for label, values in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        print(f"{label}: {len(values)} tracks, median {statistics.median(values):+.1f}")
        print(f"    {histogram(values)}")
    print(f"\nTracks whose hot cues differ from rekordbox: {moved_cues}")

    if args.csv:
        with args.csv.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(records[0]) if records else ["group"])
            writer.writeheader()
            writer.writerows(records)
        print(f"Per-track rows: {args.csv}")


if __name__ == "__main__":
    main()
