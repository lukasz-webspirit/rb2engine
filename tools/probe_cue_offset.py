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

For lossy files, the CSV also records what might separate files with the same
group but different offsets: the full encoder string, the LAME tag CRC and end
padding, the header frame's size and bitrate, the ID3 tag, and what ffprobe
reports (stream encoder tag, start_pts, the first packet's skip_samples), plus
decoder.py's model of Engine's reader start offset and AAC origin. For every
file it records rekordbox's side too: track id, the PDB's date_added and
analyze_date strings, whether the grid was adjusted by hand, and whether an
.2EX analysis file exists.

To tell whether rekordbox decoded an Info/Xing header frame as audio, it also
records the header's declared frame and byte counts against the real audio
bytes (after trailing ID3v1/APE tags), and the entry count of rekordbox's
detailed waveform (PWV5, else PWV3: 150 entries per second of decoded audio).

Usage (from the repo root, with the stick mounted and some tracks analysed):

    .venv/bin/python tools/probe_cue_offset.py /Volumes/STICK
    .venv/bin/python tools/probe_cue_offset.py /Volumes/STICK --csv offsets.csv

origin_ms is the correction convert now applies (reader.origin); residual_ms
is what would remain after it, and should sit near 0 for every group.

Opens m.db read-only; writes nothing on the stick.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import sqlite3
import statistics
import struct
from collections import Counter, defaultdict
from itertools import pairwise
from pathlib import Path

from rb2engine.mapper.track import map_track
from rb2engine.overviews.decoder import UnsupportedAudio, mpeg_header, probe, timing_plan
from rb2engine.reader import pdb as pdb_module
from rb2engine.reader.anlz import _iter_raw_tags
from rb2engine.reader.library import read_library
from rb2engine.reader.scan import resolve_anlz_paths
from rb2engine.writer.blobs import decode_beat_data, decode_quick_cues

FFPROBE_COLUMNS = (
    "stream_encoder",
    "start_pts",
    "skip_samples",
    "first_packet_pts",
    "reader_start_offset",
    "rgb_timestamp_offset",
    "ffprobe_error",
)
BIN_MS = 10
LOW_MS, HIGH_MS = -60, 110


def _id3_end(head: bytes) -> int:
    if head[:3] != b"ID3" or len(head) < 10:
        return 0
    size = 0
    for byte in head[6:10]:
        size = (size << 7) | (byte & 0x7F)
    return 10 + size + (10 if head[5] & 0x10 else 0)


def _crc16(data: bytes) -> int:
    """CRC-16/ARC, as LAME computes over the first 190 bytes of its frame."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


PDB_DATES: dict[int, tuple[str, str]] = {}
_parse_track_row = pdb_module._parse_track_row


def _parse_track_row_with_dates(page: bytes, row_base: int) -> dict:
    """pdb.py's row parser, also keeping strings 10 (date_added) and 15 (analyze_date)."""
    raw = _parse_track_row(page, row_base)
    try:
        offsets = struct.unpack_from("<21H", page, row_base + pdb_module._TRACK_FIXED_SIZE)
        PDB_DATES[raw["id"]] = (
            pdb_module._string_at(page, row_base, offsets[10]),
            pdb_module._string_at(page, row_base, offsets[15]),
        )
    except Exception:  # noqa: BLE001 - a probe column, never fatal
        PDB_DATES[raw["id"]] = ("", "")
    return raw


def _audio_bytes(path: Path, first_frame: int) -> dict[str, object]:
    """Bytes from the first MPEG frame to the end, less trailing ID3v1/APE tags."""
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - 160))
            tail = f.read()
    except OSError:
        return {}
    end, id3v1, ape = size, False, False
    if tail[-128:-125] == b"TAG":
        end, id3v1 = end - 128, True
    footer = tail[len(tail) - (size - end) - 32 : len(tail) - (size - end)]
    if footer[:8] == b"APETAGEX":
        ape = True
        end -= int.from_bytes(footer[12:16], "little") + (32 if footer[23] & 0x80 else 0)
    return {"file_audio_bytes": end - first_frame, "id3v1": id3v1, "ape": ape}


def waveform_entries(drive: Path, analyze_path: str | None) -> int | str:
    """Entry count of rekordbox's detailed waveform: 150 per second it decoded."""
    if not analyze_path:
        return ""
    try:
        ext = resolve_anlz_paths(drive, analyze_path).ext
        if ext is None:
            return ""
        found = {
            fourcc: struct.unpack_from(">I", blob, 16)[0]
            for fourcc, _lh, _lt, blob in _iter_raw_tags(ext.read_bytes())
            if fourcc in ("PWV3", "PWV5") and len(blob) >= 20
        }
    except Exception:  # noqa: BLE001 - a probe column, never fatal
        return ""
    return found.get("PWV5", found.get("PWV3", ""))


def has_2ex(drive: Path, analyze_path: str | None) -> bool:
    if not analyze_path:
        return False
    try:
        return resolve_anlz_paths(drive, analyze_path).two_ex is not None
    except Exception:  # noqa: BLE001 - a probe column, never fatal
        return False


def mp3_kind(path: Path) -> dict[str, object]:
    """Describe the first MPEG frame: header tag, encoder, LAME delay, junk."""
    info: dict[str, object] = {"tag": "?", "encoder": "", "delay": None, "junk": 0}
    try:
        with path.open("rb") as f:
            head = f.read(10)
            start = _id3_end(head)
            info["id3"] = f"2.{head[3]}" if start else ""
            info["id3_bytes"] = start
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
        info["frame_bytes"] = header["frame_bytes"]
        word = int.from_bytes(data[offset : offset + 4], "big")
        info["frame_bitrate_index"] = (word >> 12) & 15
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
        field = at + 8
        if flags & 1:
            info["xing_frames"] = int.from_bytes(data[field : field + 4], "big")
            field += 4
        if flags & 2:
            info["xing_bytes"] = int.from_bytes(data[field : field + 4], "big")
        info.update(_audio_bytes(path, start + offset))
        cur = at + 8 + 4 * bool(flags & 1) + 4 * bool(flags & 2) + 100 * bool(flags & 4)
        cur += 4 * bool(flags & 8)
        encoder = data[cur : cur + 9].rstrip(b"\0").decode("ascii", "replace")
        info["encoder"] = encoder[:4] if encoder[:4].isalpha() else ""
        info["encoder_version"] = encoder
        if info["encoder"] in ("LAME", "Lavc", "Lavf") and cur + 24 <= len(data):
            pads = int.from_bytes(data[cur + 21 : cur + 24], "big")
            info["delay"], info["end_pad"] = pads >> 12, pads & 4095
            if offset + 190 <= len(data) and cur + 36 <= len(data):
                stored = int.from_bytes(data[cur + 34 : cur + 36], "big")
                info["lame_crc_ok"] = stored == _crc16(data[offset : offset + 190])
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


def ffprobe_facts(path: Path) -> dict[str, object]:
    """What ffprobe and decoder.py's model of Engine's reader say about the start."""
    try:
        metadata = probe(path)
        plan = timing_plan(path, metadata)
    except (UnsupportedAudio, ValueError, OSError, KeyError) as exc:
        return {"ffprobe_error": str(exc)[:80]}
    stream = metadata["streams"][0]
    packets = metadata.get("packets", [])
    skip = next(
        (
            int(s.get("skip_samples", 0))
            for s in (packets[0].get("side_data_list", []) if packets else [])
            if s.get("side_data_type") == "Skip Samples"
        ),
        "",
    )
    return {
        "stream_encoder": stream.get("tags", {}).get("encoder", ""),
        "start_pts": stream.get("start_pts", ""),
        "skip_samples": skip,
        "first_packet_pts": packets[0].get("pts", "") if packets else "",
        "reader_start_offset": plan["reader_start_offset"],
        "rgb_timestamp_offset": plan["rgb_timestamp_offset"],
    }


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
    parser.add_argument(
        "--no-ffprobe", action="store_true", help="skip the ffprobe columns (faster)"
    )
    args = parser.parse_args()

    drive: Path = args.drive
    engine_lib = drive / "Engine Library"
    pdb_module._parse_track_row = _parse_track_row_with_dates  # type: ignore[assignment]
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
    residuals: dict[str, list[float]] = defaultdict(list)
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
        # Written by this converter, or by one before the origin correction.
        unmoved = map_track(
            dataclasses.replace(src, origin_samples=0),
            drive_root=drive,
            engine_library_dir=engine_lib,
        )
        moved = all(
            cues_now != [round(c.sample_offset) for c in t.quick_cues] for t in (expected, unmoved)
        )
        moved_cues += moved
        label, kind = group_of(src.resolved_path)
        origin_ms = src.origin_samples / src.sample_rate * 1000
        lossy = src.resolved_path.suffix.lower() in (".mp3", ".m4a", ".mp4", ".aac")
        facts = ffprobe_facts(src.resolved_path) if lossy and not args.no_ffprobe else {}
        records.append(
            {
                "group": label,
                "offset_ms": None if offset is None else round(offset, 2),
                "origin_ms": round(origin_ms, 2),
                "residual_ms": None if offset is None else round(offset - origin_ms, 2),
                "sample_rate": src.sample_rate,
                "bpm": src.beatgrid.beats[0].bpm,
                "cues_rewritten": moved,
                "junk_bytes": kind.get("junk", ""),
                "encoder_version": kind.get("encoder_version", ""),
                "end_pad": kind.get("end_pad", ""),
                "lame_crc_ok": kind.get("lame_crc_ok", ""),
                "frame_bytes": kind.get("frame_bytes", ""),
                "frame_bitrate_index": kind.get("frame_bitrate_index", ""),
                "id3": kind.get("id3", ""),
                "id3_bytes": kind.get("id3_bytes", ""),
                "xing_frames": kind.get("xing_frames", ""),
                "xing_bytes": kind.get("xing_bytes", ""),
                "file_audio_bytes": kind.get("file_audio_bytes", ""),
                "id3v1": kind.get("id3v1", ""),
                "ape": kind.get("ape", ""),
                "waveform_entries": waveform_entries(drive, src.analyze_path),
                **{key: facts.get(key, "") for key in FFPROBE_COLUMNS},
                "rb_id": src.rb_id,
                "date_added": PDB_DATES.get(src.rb_id, ("", ""))[0],
                "analyze_date": PDB_DATES.get(src.rb_id, ("", ""))[1],
                "grid_adjusted": src.beatgrid.is_adjusted,
                "has_2ex": has_2ex(drive, src.analyze_path),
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
            residuals[label].append(offset - origin_ms)

    print("rekordbox-minus-Engine offset by kind of file (ms):\n")
    for label, values in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        print(
            f"{label}: {len(values)} tracks, median {statistics.median(values):+.1f}, "
            f"after origin correction {statistics.median(residuals[label]):+.1f}"
        )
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
