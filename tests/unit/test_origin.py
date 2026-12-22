"""Time origin of rekordbox positions relative to Engine DJ's.

WHY: rekordbox and Engine DJ count samples from different points in lossy
files. Engine skips an MP3's Info/Xing frame and the encoder plus decoder delay
(and an MP4's edit-list priming); rekordbox counts the delay, and for some MP3s
the Info frame too. Measured on a 3,500-track library after Engine analysed it
itself: cues sat 1105 or 2257 samples late on MP3s, about 2112 on M4A, and 0 on
plain MP3, WAV and FLAC. rekordbox's waveform length shows per track whether it
decoded the Info frame. A wrong origin puts every cue and grid line off the
music by up to 51 ms.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from rb2engine.reader.anlz import waveform_entry_count
from rb2engine.reader.origin import origin_samples

# MPEG-1 Layer III, no CRC, 128 kbit/s, stereo. Frame: 417 bytes at 44.1 kHz.
_RATE_BITS = {44100: 0, 48000: 1}


def _frame_header(rate: int) -> bytes:
    return bytes([0xFF, 0xFB, 0x90 | (_RATE_BITS[rate] << 2), 0x00])


def _frame_bytes(rate: int) -> int:
    return 144000 * 128 // rate


def _mp3(
    path: Path,
    *,
    rate: int = 44100,
    tag: bytes | None = b"Info",
    encoder: bytes = b"LAME3.100",
    delay: int = 576,
    frames: int = 1000,
    id3: bytes = b"",
) -> Path:
    size = _frame_bytes(rate)
    header = _frame_header(rate)
    first = bytearray(header + bytes(size - 4))
    if tag is not None:
        at = 4 + 32
        body = tag + struct.pack(">II", 0x0F, frames) + struct.pack(">I", frames * size)
        body += bytes(100) + struct.pack(">I", 0)
        lame = encoder.ljust(9, b"\0") + bytes(12)
        lame += ((delay << 12) | 1000).to_bytes(3, "big")
        first[at : at + len(body) + len(lame)] = body + lame
    audio = (header + bytes(size - 4)) * 4
    path.write_bytes(id3 + bytes(first) + audio)
    return path


def _id3(payload: int = 3000) -> bytes:
    size = bytes((payload >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x04\x00\x00" + size + bytes(payload)


def _entries(frames: int, rate: int, extra: float) -> int:
    return round(frames * 1152 / rate * 150 + extra)


# --- MP3 -------------------------------------------------------------------


@pytest.mark.parametrize("encoder", [b"LAME3.100", b"Lavc58.35", b"Lavf"])
def test_info_frame_decoded_by_rekordbox_adds_a_frame(tmp_path: Path, encoder: bytes) -> None:
    # Waveform about 4 entries (one 1152-sample frame) longer than the header's count.
    path = _mp3(tmp_path / "a.mp3", encoder=encoder)
    assert origin_samples(path, 44100, _entries(1000, 44100, 4)) == 1152 + 576 + 529


@pytest.mark.parametrize("encoder", [b"LAME3.100", b"Lavc58.35"])
def test_info_frame_skipped_by_rekordbox_leaves_the_delays(tmp_path: Path, encoder: bytes) -> None:
    path = _mp3(tmp_path / "a.mp3", encoder=encoder)
    assert origin_samples(path, 44100, _entries(1000, 44100, 0.5)) == 576 + 529


def test_without_a_waveform_lame_counts_the_frame_and_ffmpeg_does_not(tmp_path: Path) -> None:
    # Measured majorities: LAME 1539 of 1555 counted, Lavc/Lavf 117 of 489.
    lame = _mp3(tmp_path / "lame.mp3", encoder=b"LAME3.100")
    lavc = _mp3(tmp_path / "lavc.mp3", encoder=b"Lavc61.19")
    assert origin_samples(lame, 44100, None) == 2257
    assert origin_samples(lavc, 44100, None) == 1105


def test_48k_and_other_delays_use_the_stored_delay(tmp_path: Path) -> None:
    path = _mp3(tmp_path / "a.mp3", rate=48000, delay=1105)
    assert origin_samples(path, 48000, _entries(1000, 48000, 4)) == 1152 + 1105 + 529


def test_id3_tag_before_the_first_frame_is_skipped(tmp_path: Path) -> None:
    path = _mp3(tmp_path / "a.mp3", id3=_id3())
    assert origin_samples(path, 44100, None) == 2257


@pytest.mark.parametrize(
    ("tag", "encoder"),
    [
        (None, b""),  # plain: no Info/Xing frame
        (b"Info", b"Lame3.99"),  # Engine does not read this tag: measured at 0
        (b"Xing", b"\0" * 9),  # no encoder tag, no delay
    ],
)
def test_mp3_without_a_readable_delay_has_no_offset(
    tmp_path: Path, tag: bytes | None, encoder: bytes
) -> None:
    path = _mp3(tmp_path / "a.mp3", tag=tag, encoder=encoder)
    assert origin_samples(path, 44100, 9999) == 0


def test_xing_header_counts_like_info(tmp_path: Path) -> None:
    path = _mp3(tmp_path / "a.mp3", tag=b"Xing")
    assert origin_samples(path, 44100, None) == 2257


# --- other formats and failures ---------------------------------------------


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _itunsmpb(priming: int) -> bytes:
    text = f" 00000000 {priming:08X} 00000360 0000000000A6A1E0".encode()
    item = _box(b"mean", bytes(4) + b"com.apple.iTunes") + _box(b"name", bytes(4) + b"iTunSMPB")
    item += _box(b"data", struct.pack(">II", 1, 0) + text)
    ilst = _box(b"ilst", _box(b"----", item))
    return _box(b"udta", _box(b"meta", bytes(4) + ilst))


def _m4a(
    path: Path,
    *,
    media_time: int | None = 2112,
    timescale: int = 44100,
    smpb: int | None = None,
) -> Path:
    mdhd = _box(b"mdhd", bytes(4) + bytes(8) + struct.pack(">II", timescale, 0) + bytes(4))
    hdlr = _box(b"hdlr", bytes(8) + b"soun" + bytes(12))
    mdia = _box(b"mdia", mdhd + hdlr)
    trak_parts = mdia
    if media_time is not None:
        # An empty edit (media_time -1) first, as some encoders write.
        entries = struct.pack(">IiI", 100, -1, 0x10000) + struct.pack(
            ">IiI", 441000, media_time, 0x10000
        )
        elst = _box(b"elst", bytes(4) + struct.pack(">I", 2) + entries)
        trak_parts = _box(b"edts", elst) + mdia
    moov = _box(b"moov", _box(b"trak", trak_parts) + (_itunsmpb(smpb) if smpb else b""))
    path.write_bytes(_box(b"ftyp", b"M4A " + bytes(4)) + _box(b"mdat", bytes(64)) + moov)
    return path


def test_m4a_origin_is_the_edit_list_priming(tmp_path: Path) -> None:
    assert origin_samples(_m4a(tmp_path / "a.m4a"), 44100, None) == 2112


def test_m4a_priming_is_converted_from_the_media_timescale(tmp_path: Path) -> None:
    path = _m4a(tmp_path / "a.m4a", media_time=4224, timescale=88200)
    assert origin_samples(path, 44100, None) == 2112


def test_itunes_m4a_priming_comes_from_itunsmpb(tmp_path: Path) -> None:
    # iTunes/store files carry no edit list; FFmpeg (and Engine) skip the
    # iTunSMPB priming instead. Measured: about 47 ms on such M4As.
    path = _m4a(tmp_path / "a.m4a", media_time=None, smpb=2112)
    assert origin_samples(path, 44100, None) == 2112


def test_m4a_without_an_edit_list_has_no_offset(tmp_path: Path) -> None:
    assert origin_samples(_m4a(tmp_path / "a.m4a", media_time=None), 44100, None) == 0


def test_lossless_missing_and_garbage_files_have_no_offset(tmp_path: Path) -> None:
    (tmp_path / "a.flac").write_bytes(b"fLaC" + bytes(100))
    (tmp_path / "b.wav").write_bytes(b"RIFF" + bytes(100))
    (tmp_path / "c.mp3").write_bytes(bytes(5000))
    (tmp_path / "d.m4a").write_bytes(b"\xff" * 50)
    for name in ("a.flac", "b.wav", "c.mp3", "d.m4a", "missing.mp3"):
        assert origin_samples(tmp_path / name, 44100, None) == 0
    assert origin_samples(None, 44100, None) == 0


# --- rekordbox waveform length ----------------------------------------------


def _tag(fourcc: bytes, entries: int, entry_bytes: int) -> bytes:
    head = fourcc + struct.pack(">III", 24, 24 + entries * entry_bytes, entry_bytes)
    return head + struct.pack(">II", entries, 0) + bytes(entries * entry_bytes)


def _anlz(path: Path, *tags: bytes) -> Path:
    body = b"".join(tags)
    path.write_bytes(b"PMAI" + struct.pack(">II", 28, 28 + len(body)) + bytes(16) + body)
    return path


def test_waveform_entry_count_prefers_pwv5_then_pwv3(tmp_path: Path) -> None:
    both = _anlz(tmp_path / "a.EXT", _tag(b"PWV3", 900, 1), _tag(b"PWV5", 901, 2))
    only3 = _anlz(tmp_path / "b.EXT", _tag(b"PQT2", 10, 1), _tag(b"PWV3", 900, 1))
    none = _anlz(tmp_path / "c.EXT", _tag(b"PQT2", 10, 1))
    assert waveform_entry_count(both) == 901
    assert waveform_entry_count(only3) == 900
    assert waveform_entry_count(none) is None
    assert waveform_entry_count(tmp_path / "missing.EXT") is None
    assert waveform_entry_count(None) is None


# --- end to end ---------------------------------------------------------------


@pytest.mark.parametrize(("extra", "origin"), [(4, 2257), (0.5, 1105)])
def test_convert_writes_and_verify_accepts_engine_positions(
    tmp_path: Path, extra: float, origin: int
) -> None:
    import sqlite3

    from click.testing import CliRunner

    from rb2engine.cli import main
    from rb2engine.writer.blobs import decode_beat_data, decode_quick_cues
    from tests.desktop_fixture import make_drive

    mp3 = _mp3(tmp_path / "source.mp3").read_bytes()
    stick = make_drive(
        tmp_path / "stick",
        analysis=True,
        mp3=mp3,
        waveform_entries=_entries(1000, 44100, extra),
    )
    runner = CliRunner()
    result = runner.invoke(main, ["convert", str(stick), "--no-artwork"])
    assert result.exit_code == 0, result.output

    db = stick / "Engine Library" / "Database2" / "m.db"
    conn = sqlite3.connect(db)
    try:
        beat_blob, cue_blob = conn.execute(
            "SELECT beatData, quickCues FROM PerformanceData"
        ).fetchone()
    finally:
        conn.close()
    # The fixture's hot cue and first downbeat are at 1.25 s in rekordbox.
    assert decode_quick_cues(cue_blob).cues[0].sample_offset == 55125 - origin
    first, last = decode_beat_data(beat_blob).default_beat_grid.markers[:2]
    spb = (last.sample_offset - first.sample_offset) / (last.beat_number - first.beat_number)
    assert first.sample_offset + (4 - first.beat_number) * spb == pytest.approx(55125 - origin)

    verify = runner.invoke(main, ["verify", str(stick), "--no-artwork"])
    assert verify.exit_code == 0, verify.output
