"""tools/anlz_edit_probe.py: byte edits to ANLZ grid and hot cue tags.

WHY: the probe overwrites real files on a user's stick. These tests pin that
only the targeted tags change, that the converter's own reader and
pyrekordbox's structs still parse the result, and that the edits land where the
manifest says (so the rekordbox observation is about the right change).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from pyrekordbox.anlz.tags import TAGS

from rb2engine.reader.anlz import read_anlz
from rb2engine.units import ms_to_samples
from tests.unit.test_anlz import (
    _pco2,
    _pcob,
    _pcp2,
    _pcpt,
    _pmai,
    _ppth,
    _pqt2_minimal,
    _pqtz,
    _unknown,
)

_TOOL = Path(__file__).resolve().parents[2] / "tools" / "anlz_edit_probe.py"
_spec = importlib.util.spec_from_file_location("anlz_edit_probe", _TOOL)
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
sys.modules["anlz_edit_probe"] = probe
_spec.loader.exec_module(probe)

SR = 44100
BEAT_MS = 500  # 120 BPM


def _beats(n: int = 400) -> list[tuple[int, int, int]]:
    return [((i % 4) + 1, 12000, 100 + i * BEAT_MS) for i in range(n)]


def _dat() -> bytes:
    return _pmai(
        [
            _ppth("/Contents/a.mp3"),
            _pqtz(_beats()),
            _pcob(1, [_pcpt(1, 10_000), _pcpt(3, 20_000, cue_type=2, loop_time=22_000)]),
            _pcob(0, [_pcpt(0, 5_000)]),
            _unknown("PWAV", 60),
        ]
    )


def _ext() -> bytes:
    return _pmai(
        [
            _ppth("/Contents/a.mp3"),
            _unknown("PWV3", 80),
            _pcob(1, []),
            _pcob(0, []),
            _pco2(
                1,
                [
                    _pcp2(1, 10_000, comment="Drop", rgb=(255, 0, 0)),
                    _pcp2(3, 20_000, cue_type=2, loop_time=22_000),
                ],
            ),
            _pco2(0, [_pcp2(0, 5_000)]),
            _pqt2_minimal(4),
        ]
    )


def _plan(files: dict[str, bytes]):
    return probe.make_plan(
        files, duration_ms=200_000, grid_shift_beats=0.5, cue_shift_beats=4, add_cue=True
    )


def test_plan_picks_point_cue_free_pad_and_on_grid_time() -> None:
    plan = _plan({"DAT": _dat(), "EXT": _ext()})
    assert plan.grid_shift_ms == 250
    assert (plan.move_slot, plan.move_from_ms, plan.move_to_ms) == (1, 10_000, 12_000)
    assert plan.add_slot == 2  # C holds a loop, B is the first free pad
    assert (plan.add_ms - 100) % BEAT_MS == 0
    assert abs(plan.add_ms - 100_000) <= BEAT_MS


def test_only_targeted_tags_change_and_files_still_parse(tmp_path: Path) -> None:
    files = {"DAT": _dat(), "EXT": _ext()}
    plan = _plan(files)
    edited = {k: probe.apply_plan(v, plan) for k, v in files.items()}

    assert probe.check_result(files["DAT"], edited["DAT"], plan, "DAT") == [
        "PQTZ",
        "PCOB(hot)",
    ]
    # The empty EXT PCOB hot list stays untouched: no source entry to clone.
    assert probe.check_result(files["EXT"], edited["EXT"], plan, "EXT") == [
        "PCO2(hot)",
        "PQT2",
    ]

    for data in edited.values():
        _, tags = probe.split_file(data)
        for tag in tags:
            if tag.fourcc in ("PQTZ", "PQT2", "PCO2", "PPTH"):
                TAGS[tag.fourcc](tag.blob)  # pyrekordbox's structs accept it

    dat = tmp_path / "ANLZ0000.DAT"
    ext = tmp_path / "ANLZ0000.EXT"
    dat.write_bytes(edited["DAT"])
    ext.write_bytes(edited["EXT"])
    grid, cues, warnings = read_anlz(dat, ext, SR)

    assert not [w for w in warnings if not w.startswith("unknown_tag")]
    assert grid is not None
    assert grid.beats[0].sample_offset == ms_to_samples(350.0, SR)
    assert [b.beat_in_bar for b in grid.beats[:4]] == [1, 2, 3, 4]

    hot = {c.hot_slot: c for c in cues if c.hot_slot}
    assert sorted(hot) == [1, 2, 3]
    assert hot[1].start_sample == ms_to_samples(12_000.0, SR)
    assert hot[1].name == "Drop"
    assert hot[2].start_sample == ms_to_samples(float(plan.add_ms), SR)
    assert hot[2].name == probe.PROBE_COMMENT
    assert hot[2].color == hot[1].color  # cloned layout keeps the colour bytes
    assert hot[3].end_sample == ms_to_samples(22_000.0, SR)  # loop untouched
    memory = [c for c in cues if c.hot_slot is None]
    assert [c.start_sample for c in memory] == [ms_to_samples(5_000.0, SR)]


def test_pqt2_anchor_beats_shift() -> None:
    _, tags = probe.split_file(_ext())
    pqt2 = next(t for t in tags if t.fourcc == "PQT2")
    shifted = probe.shift_pqt2(pqt2.blob, 250)
    parsed = TAGS["PQT2"](shifted).content
    assert [int(b.time) for b in parsed.bpm] == [250, 60_250]


def test_no_hot_cues_skips_cue_edits_with_notes() -> None:
    dat = _pmai([_pqtz(_beats()), _pcob(1, []), _pcob(0, [])])
    plan = _plan({"DAT": dat})
    assert plan.move_slot is None and plan.add_slot is None
    assert len(plan.notes) == 2
    edited = probe.apply_plan(dat, plan)
    assert probe.check_result(dat, edited, plan, "DAT") == ["PQTZ"]


def test_apply_and_restore_refuse_unknown_bytes(tmp_path: Path) -> None:
    stick = tmp_path / "stick"
    anlz = stick / "PIONEER" / "USBANLZ" / "P001" / "0001"
    anlz.mkdir(parents=True)
    (anlz / "ANLZ0000.DAT").write_bytes(_dat())

    files = {"DAT": _dat()}
    plan = _plan(files)
    edited = probe.apply_plan(files["DAT"], plan)
    pr = tmp_path / "probe"
    (pr / "original").mkdir(parents=True)
    (pr / "edited").mkdir()
    (pr / "original" / "ANLZ0000.DAT").write_bytes(files["DAT"])
    (pr / "edited" / "ANLZ0000.DAT").write_bytes(edited)
    import json

    (pr / "manifest.json").write_text(
        json.dumps(
            {
                "files": {
                    "DAT": {
                        "stick_path": "PIONEER/USBANLZ/P001/0001/ANLZ0000.DAT",
                        "name": "ANLZ0000.DAT",
                        "original_sha256": probe._sha(files["DAT"]),
                        "edited_sha256": probe._sha(edited),
                    }
                },
                "expect_in_rekordbox": [],
            }
        )
    )
    target = anlz / "ANLZ0000.DAT"

    probe.main(["apply", str(pr), str(stick)])
    assert target.read_bytes() == edited
    probe.main(["restore", str(pr), str(stick)])
    assert target.read_bytes() == files["DAT"]

    target.write_bytes(b"PMAI" + b"\x00" * 40)  # e.g. rekordbox re-exported
    try:
        probe.main(["apply", str(pr), str(stick)])
    except SystemExit as exc:
        assert "matches neither" in str(exc)
    else:
        raise AssertionError("apply overwrote unknown bytes")
    assert target.read_bytes() == b"PMAI" + b"\x00" * 40
