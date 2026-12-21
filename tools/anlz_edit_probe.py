"""Phase-0 probe: does rekordbox pick up grid and cue changes made on the stick?

Edits ONE track's ANLZ files (``.DAT`` / ``.EXT``) in a recognisable way, so
you can plug the stick into rekordbox and see whether the change reaches your
collection. See ``docs/plans/engine-edits-to-pdb.md`` (phase 0) for the test
procedure and what to record.

Nothing on the stick is touched until ``apply``:

    python tools/anlz_edit_probe.py list    <stick> [--search TEXT]
    python tools/anlz_edit_probe.py make    <stick> --track ID [--out DIR]
    python tools/anlz_edit_probe.py apply   <probe-dir> <stick>
    python tools/anlz_edit_probe.py restore <probe-dir> <stick>

``make`` copies the track's original files into ``<probe-dir>/original/``,
writes edited copies into ``<probe-dir>/edited/`` and a ``manifest.json``
describing what to look for in rekordbox. ``apply`` only overwrites stick files
whose bytes still equal the saved originals; ``restore`` puts them back.
Both keep each file's modification time unless ``--touch`` is given (rekordbox
may use timestamps to notice changes; the test tries both).

Edits (each can be switched off):

* grid: every PQTZ beat (and the two PQT2 anchor beats) moves later by
  ``--grid-shift-beats`` (default 0.5 beat), so lines fall between the beats.
* cue move: the lowest-lettered hot *point* cue moves by ``--cue-shift-beats``
  (default 4 beats = one bar).
* cue add: a new hot cue in the first free pad, on the beat nearest the middle
  of the track, cloned from the moved cue and named ``PROBE`` in PCO2.

Only the edited tags change; every other tag is checked byte-identical, and
the result is re-read with rb2engine's own ANLZ reader before anything is
written. ``export.pdb`` and ``.2EX`` are never modified.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

from rb2engine.reader.anlz import read_anlz
from rb2engine.reader.pdb import parse_export_pdb
from rb2engine.reader.scan import resolve_anlz_paths

LOOP_UNSET = 0xFFFFFFFF
CUE_TAGS = ("PCOB", "PCO2")
HOT_LIST = 1
PROBE_COMMENT = "PROBE"


# ---------------------------------------------------------------------------
# Tag envelope
# ---------------------------------------------------------------------------


@dataclass
class Tag:
    fourcc: str
    len_header: int
    blob: bytes  # whole tag, envelope included


def split_file(data: bytes) -> tuple[bytes, list[Tag]]:
    """Split an ANLZ file into its PMAI header and tags (no body parsing)."""
    if data[:4] != b"PMAI":
        raise ValueError("not an ANLZ file (missing PMAI)")
    len_header, len_file = struct.unpack_from(">II", data, 4)
    if len_file != len(data):
        raise ValueError(f"PMAI len_file={len_file} but file has {len(data)} bytes")
    tags: list[Tag] = []
    offset = len_header
    while offset < len(data):
        fourcc = data[offset : offset + 4].decode("ascii")
        tag_len_header, len_tag = struct.unpack_from(">II", data, offset + 4)
        if len_tag < 12 or offset + len_tag > len(data):
            raise ValueError(f"{fourcc}: bad len_tag={len_tag} at {offset}")
        tags.append(Tag(fourcc, tag_len_header, data[offset : offset + len_tag]))
        offset += len_tag
    return data[:len_header], tags


def join_file(header: bytes, tags: list[Tag]) -> bytes:
    body = b"".join(t.blob for t in tags)
    out = bytearray(header + body)
    struct.pack_into(">I", out, 8, len(out))  # PMAI len_file
    return bytes(out)


# ---------------------------------------------------------------------------
# Grid
# ---------------------------------------------------------------------------


def pqtz_times(blob: bytes) -> list[tuple[int, int, int]]:
    """(beat_in_bar, tempo_centi, time_ms) for each PQTZ entry."""
    count = struct.unpack_from(">I", blob, 20)[0]
    return [struct.unpack_from(">HHI", blob, 24 + 8 * i) for i in range(count)]


def shift_pqtz(blob: bytes, shift_ms: int) -> bytes:
    out = bytearray(blob)
    for i, (_beat, _tempo, time_ms) in enumerate(pqtz_times(blob)):
        struct.pack_into(">I", out, 24 + 8 * i + 4, time_ms + shift_ms)
    return bytes(out)


def pqt2_anchor_times(blob: bytes) -> list[int]:
    """The two explicit beats in the PQT2 header (tag offsets 24 and 32)."""
    return [struct.unpack_from(">I", blob, off + 4)[0] for off in (24, 32)]


def shift_pqt2(blob: bytes, shift_ms: int) -> bytes:
    out = bytearray(blob)
    for off in (24, 32):
        t = struct.unpack_from(">I", blob, off + 4)[0]
        struct.pack_into(">I", out, off + 4, t + shift_ms)
    return bytes(out)


# ---------------------------------------------------------------------------
# Cues (PCOB → PCPT entries, PCO2 → PCP2 entries)
# ---------------------------------------------------------------------------


@dataclass
class CueList:
    fourcc: str
    head: bytes  # envelope + list header, before the first entry
    list_type: int
    entries: list[bytes]


def _entries_start(fourcc: str) -> int:
    return 24 if fourcc == "PCOB" else 20  # 12 envelope + list header


def parse_cue_list(tag: Tag) -> CueList:
    blob = tag.blob
    start = _entries_start(tag.fourcc)
    if len(blob) < start:  # empty list tag
        return CueList(tag.fourcc, blob, struct.unpack_from(">I", blob, 12)[0], [])
    list_type = struct.unpack_from(">I", blob, 12)[0]
    count_off = 18 if tag.fourcc == "PCOB" else 16
    count = struct.unpack_from(">H", blob, count_off)[0]
    entries: list[bytes] = []
    offset = start
    for _ in range(count):
        len_entry = struct.unpack_from(">I", blob, offset + 8)[0]
        entries.append(blob[offset : offset + len_entry])
        offset += len_entry
    if offset != len(blob):
        raise ValueError(f"{tag.fourcc}: {len(blob) - offset} trailing bytes after entries")
    return CueList(tag.fourcc, blob[:start], list_type, entries)


def build_cue_list(cl: CueList) -> bytes:
    head = bytearray(cl.head)
    count_off = 18 if cl.fourcc == "PCOB" else 16
    struct.pack_into(">H", head, count_off, len(cl.entries))
    blob = head + b"".join(cl.entries)
    struct.pack_into(">I", blob, 8, len(blob))  # len_tag
    return bytes(blob)


def _time_off(fourcc: str) -> int:
    return 32 if fourcc == "PCOB" else 20


def _type_off(fourcc: str) -> int:
    return 28 if fourcc == "PCOB" else 16


def cue_slot(entry: bytes) -> int:
    return struct.unpack_from(">I", entry, 12)[0]


def cue_time(fourcc: str, entry: bytes) -> int:
    return struct.unpack_from(">I", entry, _time_off(fourcc))[0]


def cue_is_point(fourcc: str, entry: bytes) -> bool:
    loop = struct.unpack_from(">I", entry, _time_off(fourcc) + 4)[0]
    return entry[_type_off(fourcc)] == 1 and loop in (LOOP_UNSET, 0)


def with_time(fourcc: str, entry: bytes, time_ms: int) -> bytes:
    out = bytearray(entry)
    struct.pack_into(">I", out, _time_off(fourcc), time_ms)
    return bytes(out)


def with_slot(entry: bytes, slot: int) -> bytes:
    out = bytearray(entry)
    struct.pack_into(">I", out, 12, slot)
    return bytes(out)


def with_comment(entry: bytes, text: str) -> bytes:
    """PCP2 only: replace the UTF-16BE comment (null-terminated), keep colour bytes."""
    if len(entry) < 44:
        return entry
    old_len = struct.unpack_from(">I", entry, 40)[0]
    raw = (text + "\x00").encode("utf-16-be")
    out = bytearray(entry[:40] + struct.pack(">I", len(raw)) + raw + entry[44 + old_len :])
    struct.pack_into(">I", out, 8, len(out))  # len_entry
    return bytes(out)


def slot_letter(slot: int) -> str:
    return "ABCDEFGH"[slot - 1] if 1 <= slot <= 8 else f"#{slot}"


def fmt_ms(ms: int) -> str:
    return f"{ms // 60000}:{(ms % 60000) / 1000:06.3f}"


# ---------------------------------------------------------------------------
# Planning and applying the edits
# ---------------------------------------------------------------------------


@dataclass
class Plan:
    grid_shift_ms: int | None
    move_slot: int | None
    move_from_ms: int | None
    move_to_ms: int | None
    add_slot: int | None
    add_ms: int | None
    notes: list[str]


def hot_cues(files: dict[str, bytes]) -> dict[int, tuple[bool, int]]:
    """slot → (is_point, time_ms), from PCO2 if present else PCOB."""
    found: dict[str, dict[int, tuple[bool, int]]] = {"PCO2": {}, "PCOB": {}}
    for data in files.values():
        _, tags = split_file(data)
        for tag in tags:
            if tag.fourcc in CUE_TAGS:
                cl = parse_cue_list(tag)
                if cl.list_type != HOT_LIST:
                    continue
                for e in cl.entries:
                    found[tag.fourcc][cue_slot(e)] = (
                        cue_is_point(tag.fourcc, e),
                        cue_time(tag.fourcc, e),
                    )
    return found["PCO2"] or found["PCOB"]


def make_plan(
    files: dict[str, bytes],
    *,
    duration_ms: int,
    grid_shift_beats: float | None,
    cue_shift_beats: float | None,
    add_cue: bool,
) -> Plan:
    notes: list[str] = []
    beats: list[tuple[int, int, int]] = []
    for data in files.values():
        _, tags = split_file(data)
        for tag in tags:
            if tag.fourcc == "PQTZ" and not beats:
                beats = pqtz_times(tag.blob)
    if not beats:
        raise SystemExit("track has no PQTZ grid; pick an analysed track")
    beat_ms = 60000.0 / (beats[0][1] / 100.0)

    grid_shift = round(grid_shift_beats * beat_ms) if grid_shift_beats else None

    hot = hot_cues(files)
    used = set(hot)
    move_slot = move_from = move_to = None
    if cue_shift_beats:
        points = sorted(s for s, (is_point, _) in hot.items() if is_point)
        if points:
            move_slot = points[0]
            move_from = hot[move_slot][1]
            delta = round(cue_shift_beats * beat_ms)
            move_to = move_from + delta
            if move_to > duration_ms - 1000 or move_to < 0:
                move_to = move_from - delta
        else:
            notes.append("cue move skipped: no hot point cue on this track")

    add_slot = add_ms = None
    if add_cue:
        free = [s for s in range(1, 9) if s not in used]
        hot_points = sorted(s for s, (p, _) in hot.items() if p)
        clone_from = move_slot or (hot_points[0] if hot_points else None)
        if not free:
            notes.append("cue add skipped: all 8 hot cue pads are used")
        elif clone_from is None:
            notes.append("cue add skipped: no hot point cue to copy the layout from")
        else:
            add_slot = free[0]
            mid = duration_ms / 2
            add_ms = min((b[2] for b in beats), key=lambda t: abs(t - mid))
    return Plan(grid_shift, move_slot, move_from, move_to, add_slot, add_ms, notes)


def apply_plan(data: bytes, plan: Plan) -> bytes:
    header, tags = split_file(data)
    out: list[Tag] = []
    for tag in tags:
        blob = tag.blob
        if tag.fourcc == "PQTZ" and plan.grid_shift_ms:
            blob = shift_pqtz(blob, plan.grid_shift_ms)
        elif tag.fourcc == "PQT2" and plan.grid_shift_ms:
            blob = shift_pqt2(blob, plan.grid_shift_ms)
        elif tag.fourcc in CUE_TAGS:
            cl = parse_cue_list(tag)
            if cl.list_type == HOT_LIST and cl.entries:
                blob = _edit_hot_list(cl, plan)
        out.append(Tag(tag.fourcc, tag.len_header, blob))
    return join_file(header, out)


def _edit_hot_list(cl: CueList, plan: Plan) -> bytes:
    entries = list(cl.entries)
    by_slot = {cue_slot(e): i for i, e in enumerate(entries)}
    source = None
    if plan.move_slot is not None and plan.move_slot in by_slot:
        i = by_slot[plan.move_slot]
        source = entries[i]
        entries[i] = with_time(cl.fourcc, entries[i], plan.move_to_ms or 0)
    if plan.add_slot is not None:
        if source is None:
            points = [e for e in cl.entries if cue_is_point(cl.fourcc, e)]
            source = points[0] if points else None
        if source is not None:
            new = with_slot(with_time(cl.fourcc, source, plan.add_ms or 0), plan.add_slot)
            if cl.fourcc == "PCO2":
                new = with_comment(new, PROBE_COMMENT)
            entries.append(new)
            entries.sort(key=cue_slot)
    return build_cue_list(CueList(cl.fourcc, cl.head, cl.list_type, entries))


def check_result(
    before: bytes, after: bytes, plan: Plan, name: str
) -> list[str]:
    """Every tag the plan does not target must be byte-identical."""
    _, tb = split_file(before)
    _, ta = split_file(after)
    if [t.fourcc for t in tb] != [t.fourcc for t in ta]:
        raise AssertionError(f"{name}: tag order changed")
    changed = []
    for b, a in zip(tb, ta, strict=True):
        if b.blob == a.blob:
            continue
        if b.fourcc in ("PQTZ", "PQT2") and plan.grid_shift_ms:
            changed.append(b.fourcc)
            continue
        if b.fourcc in CUE_TAGS and parse_cue_list(b).list_type == HOT_LIST:
            changed.append(f"{b.fourcc}(hot)")
            continue
        raise AssertionError(f"{name}: {b.fourcc} changed but was not meant to")
    return changed


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _library(stick: Path):
    pdb = stick / "PIONEER" / "rekordbox" / "export.pdb"
    if not pdb.is_file():
        raise SystemExit(f"no export.pdb at {pdb}")
    return parse_export_pdb(pdb, stick)


def _anlz_files(stick: Path, track) -> dict[str, Path]:
    if not track.analyze_path:
        raise SystemExit(f"track {track.rb_id} has no analysis path in export.pdb")
    paths = resolve_anlz_paths(stick, track.analyze_path)
    files = {k: p for k, p in (("DAT", paths.dat), ("EXT", paths.ext)) if p is not None}
    if "DAT" not in files:
        raise SystemExit(f"track {track.rb_id}: ANLZ .DAT not found for {track.analyze_path}")
    return files


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def cmd_list(args: argparse.Namespace) -> None:
    lib = _library(args.stick)
    needle = (args.search or "").lower()
    shown = 0
    for tid, t in sorted(lib.tracks.items()):
        if needle and needle not in f"{t.title} {t.artist}".lower():
            continue
        try:
            files = {k: p.read_bytes() for k, p in _anlz_files(args.stick, t).items()}
            hot = hot_cues(files)
            pads = " ".join(
                f"{slot_letter(s)}{'' if p else '(loop)'}" for s, (p, _) in sorted(hot.items())
            )
        except SystemExit as exc:
            pads = f"-- {exc}"
        name = f"{t.artist[:24]:<24}  {t.title[:40]:<40}"
        print(f"{tid:>6}  {t.bpm:6.2f}  {name}  hot: {pads or '-'}")
        shown += 1
        if shown >= args.limit:
            print("... (more; narrow with --search or raise --limit)")
            break


def cmd_make(args: argparse.Namespace) -> None:
    lib = _library(args.stick)
    track = lib.tracks.get(args.track)
    if track is None:
        raise SystemExit(f"no track with id {args.track} in export.pdb")
    paths = _anlz_files(args.stick, track)
    originals = {k: p.read_bytes() for k, p in paths.items()}

    plan = make_plan(
        originals,
        duration_ms=track.duration_s * 1000,
        grid_shift_beats=None if args.no_grid else args.grid_shift_beats,
        cue_shift_beats=None if args.no_cues else args.cue_shift_beats,
        add_cue=not args.no_cues,
    )
    edited = {k: apply_plan(d, plan) for k, d in originals.items()}
    changed = {k: check_result(originals[k], edited[k], plan, k) for k in originals}

    out = args.out or Path.cwd() / f"anlz-probe-{track.rb_id}"
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; pass another --out")
    (out / "original").mkdir(parents=True, exist_ok=True)
    (out / "edited").mkdir(parents=True, exist_ok=True)
    for k, p in paths.items():
        (out / "original" / p.name).write_bytes(originals[k])
        (out / "edited" / p.name).write_bytes(edited[k])

    # Re-read the edited copies with the converter's own reader.
    sr = track.sample_rate
    g0, c0, _ = read_anlz(
        out / "original" / paths["DAT"].name,
        out / "original" / paths["EXT"].name if "EXT" in paths else None,
        sr,
    )
    g1, c1, w1 = read_anlz(
        out / "edited" / paths["DAT"].name,
        out / "edited" / paths["EXT"].name if "EXT" in paths else None,
        sr,
    )
    if plan.grid_shift_ms and g0 and g1:
        assert len(g0.beats) == len(g1.beats)
    hot0 = sorted((c.hot_slot, c.start_sample) for c in c0 if c.hot_slot)
    hot1 = sorted((c.hot_slot, c.start_sample) for c in c1 if c.hot_slot)

    expect: list[str] = []
    if plan.grid_shift_ms:
        expect.append(
            f"Beat grid moved {plan.grid_shift_ms} ms later "
            f"({args.grid_shift_beats} beat): lines sit between the kicks."
        )
    if plan.move_slot is not None:
        expect.append(
            f"Hot cue {slot_letter(plan.move_slot)} moved from "
            f"{fmt_ms(plan.move_from_ms or 0)} to {fmt_ms(plan.move_to_ms or 0)}."
        )
    if plan.add_slot is not None:
        expect.append(
            f"New hot cue {slot_letter(plan.add_slot)} at {fmt_ms(plan.add_ms or 0)}"
            f" (comment '{PROBE_COMMENT}' where rekordbox shows cue comments)."
        )

    manifest = {
        "track": {
            "pdb_id": track.rb_id,
            "title": track.title,
            "artist": track.artist,
            "analyze_path": track.analyze_path,
        },
        "files": {
            k: {
                "stick_path": str(p.relative_to(args.stick)),
                "name": p.name,
                "original_sha256": _sha(originals[k]),
                "edited_sha256": _sha(edited[k]),
                "changed_tags": changed[k],
            }
            for k, p in paths.items()
        },
        "plan": plan.__dict__,
        "expect_in_rekordbox": expect,
        "reader_check": {
            "hot_cues_before": hot0,
            "hot_cues_after": hot1,
            "warnings_after": w1,
        },
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))

    print(f"Track {track.rb_id}: {track.artist} - {track.title}")
    for k in paths:
        print(f"  {k}: changed {', '.join(changed[k]) or 'nothing'}")
    for n in plan.notes:
        print(f"  note: {n}")
    print("What rekordbox should show if it imports the change:")
    for line in expect:
        print(f"  - {line}")
    print(f"\nProbe written to {out}. Nothing on the stick changed yet.")
    print(f"Next: python tools/anlz_edit_probe.py apply {out} {args.stick}")


def _load_manifest(probe: Path) -> dict:
    path = probe / "manifest.json"
    if not path.is_file():
        raise SystemExit(f"no manifest.json in {probe}")
    return json.loads(path.read_text())


def _replace(target: Path, data: bytes, *, keep_mtime: bool) -> None:
    tmp = target.with_name(target.name + ".probe-tmp")
    with tmp.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    if keep_mtime:
        shutil.copystat(target, tmp)
    os.replace(tmp, target)


def _swap(args: argparse.Namespace, *, frm: str, to: str) -> None:
    manifest = _load_manifest(args.probe)
    jobs = []
    for k, f in manifest["files"].items():
        target = args.stick / f["stick_path"]
        if not target.is_file():
            raise SystemExit(f"{target} not found on the stick")
        current = _sha(target.read_bytes())
        if current == f[f"{to}_sha256"]:
            print(f"  {k}: already {to}")
            continue
        if current != f[f"{frm}_sha256"] and not args.force:
            raise SystemExit(
                f"{target} matches neither copy (rekordbox re-exported?). "
                "Nothing written. Use --force to overwrite anyway."
            )
        jobs.append((k, target, (args.probe / to / f["name"]).read_bytes(), f[f"{to}_sha256"]))
    for k, target, data, sha in jobs:
        if _sha(data) != sha:
            raise SystemExit(f"{k}: probe copy does not match its manifest hash")
        _replace(target, data, keep_mtime=not getattr(args, "touch", False))
        print(f"  {k}: wrote {to} copy to {target}")


def cmd_apply(args: argparse.Namespace) -> None:
    _swap(args, frm="original", to="edited")
    m = _load_manifest(args.probe)
    print("Now eject the stick, plug it into rekordbox and check:")
    for line in m["expect_in_rekordbox"]:
        print(f"  - {line}")


def cmd_restore(args: argparse.Namespace) -> None:
    _swap(args, frm="edited", to="original")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("list", help="list tracks with their hot cue pads")
    s.add_argument("stick", type=Path)
    s.add_argument("--search")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("make", help="write edited copies of one track's ANLZ files")
    s.add_argument("stick", type=Path)
    s.add_argument("--track", type=int, required=True, help="export.pdb track id (see list)")
    s.add_argument("--out", type=Path)
    s.add_argument("--grid-shift-beats", type=float, default=0.5)
    s.add_argument("--cue-shift-beats", type=float, default=4.0)
    s.add_argument("--no-grid", action="store_true")
    s.add_argument("--no-cues", action="store_true")
    s.set_defaults(func=cmd_make)

    for name, fn, text in (
        ("apply", cmd_apply, "put the edited copies on the stick"),
        ("restore", cmd_restore, "put the original copies back"),
    ):
        s = sub.add_parser(name, help=text)
        s.add_argument("probe", type=Path)
        s.add_argument("stick", type=Path)
        s.add_argument("--force", action="store_true")
        s.add_argument(
            "--touch",
            action="store_true",
            help="give the files a new modification time (default: keep the old one)",
        )
        s.set_defaults(func=fn)

    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
