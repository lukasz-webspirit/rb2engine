"""Where rekordbox's sample 0 falls in Engine DJ's clock, per audio file.

rekordbox and Engine DJ count samples from different points in lossy files:

- MP3 with an Info/Xing frame carrying a LAME, Lavc or Lavf tag: Engine
  starts after the encoder delay stored in the tag plus the decoder's 529
  samples. rekordbox starts before both, and for some files it also decodes
  the Info frame itself as one frame of audio. rekordbox's waveform length
  shows which: it is one frame longer than the header's frame count when the
  Info frame was decoded.
- MP4/M4A: Engine starts after the edit list's priming (media_time);
  rekordbox starts before it.
- Plain MP3 (no Info/Xing frame), an unreadable tag, WAV, AIFF, FLAC: same
  origin, no offset.

Measured on a 3,500-track library after Engine DJ analysed it itself; see
``docs/grid-alignment.md``. Positions from rekordbox minus ``origin_samples``
are positions in Engine's clock.

Every failure (missing file, unknown layout) gives 0: the positions stay as
rekordbox wrote them, as before this correction existed.
"""

from __future__ import annotations

import struct
from pathlib import Path

DECODER_DELAY = 529
"""MP3 decoder delay that FFmpeg (and so Engine DJ) adds to the stored encoder delay."""

WAVEFORM_ENTRIES_PER_SECOND = 150
"""rekordbox's detailed waveforms (PWV3, PWV5) hold 150 entries per second."""

_HEADER_SCAN_BYTES = 65536
_MP4_SUFFIXES = (".m4a", ".mp4", ".m4v", ".aac")
_DELAY_ENCODERS = (b"LAME", b"Lavc", b"Lavf")


def origin_samples(path: Path | None, sample_rate: int, waveform_entries: int | None) -> int:
    """Samples to subtract from rekordbox positions to get Engine DJ positions.

    *waveform_entries* is the entry count of rekordbox's detailed waveform for
    this file, or None when it is unknown.
    """
    if path is None or sample_rate <= 0:
        return 0
    suffix = Path(path).suffix.lower()
    try:
        if suffix == ".mp3":
            return _mp3_origin(Path(path), sample_rate, waveform_entries)
        if suffix in _MP4_SUFFIXES:
            return _mp4_origin(Path(path), sample_rate)
    except (OSError, ValueError, struct.error):
        return 0
    return 0


# ---------------------------------------------------------------------------
# MP3
# ---------------------------------------------------------------------------


def mpeg_header(word: int) -> dict[str, int] | None:
    """Decode a 32-bit MPEG audio Layer III frame header, or None."""
    if word >> 21 != 0x7FF:
        return None
    version = (word >> 19) & 3
    layer = (word >> 17) & 3
    rate_index = (word >> 10) & 3
    bitrate_index = (word >> 12) & 15
    if version == 1 or layer != 1 or rate_index == 3 or bitrate_index in (0, 15):
        return None
    base_rates = (44100, 48000, 32000)
    rate = base_rates[rate_index] // (1 if version == 3 else 2 if version == 2 else 4)
    bitrates = (
        (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
        if version == 3
        else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
    )
    mono = (word >> 6) & 3 == 3
    return {
        "rate": rate,
        "samples_per_frame": 1152 if version == 3 else 576,
        "frame_bytes": (144000 if version == 3 else 72000) * bitrates[bitrate_index] // rate
        + ((word >> 9) & 1),
        "side_info_bytes": (17 if mono else 32) if version == 3 else (9 if mono else 17),
    }


def _id3_end(head: bytes) -> int:
    if len(head) < 10 or head[:3] != b"ID3":
        return 0
    size = 0
    for byte in head[6:10]:
        size = (size << 7) | (byte & 0x7F)
    return 10 + size + (10 if head[5] & 0x10 else 0)


def _mp3_origin(path: Path, sample_rate: int, waveform_entries: int | None) -> int:
    with path.open("rb") as f:
        start = _id3_end(f.read(10))
        f.seek(start)
        data = f.read(_HEADER_SCAN_BYTES)
    for offset in range(len(data) - 4):
        header = mpeg_header(int.from_bytes(data[offset : offset + 4], "big"))
        if header is None:
            continue
        follow = offset + header["frame_bytes"]
        if follow + 4 > len(data):
            continue
        if mpeg_header(int.from_bytes(data[follow : follow + 4], "big")) is None:
            continue
        return _info_frame_origin(data, offset, header, sample_rate, waveform_entries)
    return 0


def _info_frame_origin(
    data: bytes,
    offset: int,
    header: dict[str, int],
    sample_rate: int,
    waveform_entries: int | None,
) -> int:
    at = offset + 4 + header["side_info_bytes"]
    if data[at : at + 4] not in (b"Info", b"Xing"):
        return 0
    flags = int.from_bytes(data[at + 4 : at + 8], "big")
    cur = at + 8
    frames = None
    if flags & 1:
        frames = int.from_bytes(data[cur : cur + 4], "big")
        cur += 4
    cur += 4 * bool(flags & 2) + 100 * bool(flags & 4) + 4 * bool(flags & 8)
    encoder = data[cur : cur + 4]
    if encoder not in _DELAY_ENCODERS or cur + 24 > len(data):
        return 0
    delay = int.from_bytes(data[cur + 21 : cur + 24], "big") >> 12
    frame = header["samples_per_frame"]
    if _rekordbox_decoded_info_frame(encoder, frames, frame, sample_rate, waveform_entries):
        return frame + delay + DECODER_DELAY
    return delay + DECODER_DELAY


def _rekordbox_decoded_info_frame(
    encoder: bytes,
    frames: int | None,
    samples_per_frame: int,
    sample_rate: int,
    waveform_entries: int | None,
) -> bool:
    """Whether rekordbox counted the Info frame as audio.

    Its waveform is then one frame (about 4 entries at 44.1 kHz) longer than
    the header's frame count; otherwise it matches within an entry. Without a
    waveform, follow what most such files did: LAME yes, FFmpeg (Lavc/Lavf) no.
    """
    if waveform_entries is None or not frames:
        return encoder == b"LAME"
    expected = frames * samples_per_frame / sample_rate * WAVEFORM_ENTRIES_PER_SECOND
    one_frame = samples_per_frame / sample_rate * WAVEFORM_ENTRIES_PER_SECOND
    return waveform_entries - expected >= one_frame * 0.64


# ---------------------------------------------------------------------------
# MP4
# ---------------------------------------------------------------------------


def _boxes(data: bytes, start: int = 0, end: int | None = None):  # type: ignore[no-untyped-def]
    """Yield (type, payload_start, box_end) for the boxes in data[start:end]."""
    end = len(data) if end is None else end
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        pos += size


def _read_moov(path: Path) -> bytes | None:
    """The top-level moov box, found by seeking past the others (mdat is large)."""
    with path.open("rb") as f:
        while True:
            head = f.read(8)
            if len(head) < 8:
                return None
            size, kind = struct.unpack(">I4s", head)
            consumed = 8
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
                consumed = 16
            if kind == b"moov":
                if size == 0:
                    return f.read()
                return f.read(size - consumed) if size >= consumed else None
            if size == 0 or size < consumed:
                return None
            f.seek(size - consumed, 1)


def _child(data: bytes, start: int, end: int, kind: bytes) -> tuple[int, int] | None:
    for found, payload, box_end in _boxes(data, start, end):
        if found == kind:
            return payload, box_end
    return None


def _mp4_origin(path: Path, sample_rate: int) -> int:
    moov = _read_moov(path)
    if moov is None:
        return 0
    for kind, payload, end in _boxes(moov):
        if kind != b"trak":
            continue
        mdia = _child(moov, payload, end, b"mdia")
        if mdia is None:
            continue
        hdlr = _child(moov, *mdia, b"hdlr")
        if hdlr is None or moov[hdlr[0] + 8 : hdlr[0] + 12] != b"soun":
            continue
        mdhd = _child(moov, *mdia, b"mdhd")
        edts = _child(moov, payload, end, b"edts")
        elst = _child(moov, *edts, b"elst") if edts else None
        if mdhd is None or elst is None:
            return _itunsmpb_priming(moov)
        version = moov[mdhd[0]]
        timescale = struct.unpack_from(">I", moov, mdhd[0] + (20 if version == 1 else 12))[0]
        media_time = _first_media_time(moov, elst[0])
        if not timescale or media_time is None or media_time <= 0:
            return _itunsmpb_priming(moov)
        return round(media_time * sample_rate / timescale)
    return 0


def _itunsmpb_priming(moov: bytes) -> int:
    """Priming from the iTunes gapless tag, which store-bought M4As carry instead
    of an edit list: " 00000000 PPPPPPPP ..." with the priming in hex, in samples."""
    at = moov.find(b"iTunSMPB")
    data = moov.find(b"data", at) if at >= 0 else -1
    if data < 0:
        return 0
    size = struct.unpack_from(">I", moov, data - 4)[0]
    fields = moov[data + 12 : data - 4 + size].decode("ascii", "replace").split()
    try:
        return int(fields[1], 16) if len(fields) > 1 else 0
    except ValueError:
        return 0


def _first_media_time(data: bytes, payload: int) -> int | None:
    """media_time of the first non-empty edit (-1 marks an empty edit)."""
    version = data[payload]
    count = struct.unpack_from(">I", data, payload + 4)[0]
    pos = payload + 8
    for _ in range(count):
        if version == 1:
            media_time = struct.unpack_from(">q", data, pos + 8)[0]
            pos += 20
        else:
            media_time = struct.unpack_from(">i", data, pos + 4)[0]
            pos += 12
        if media_time >= 0:
            return media_time
    return None
