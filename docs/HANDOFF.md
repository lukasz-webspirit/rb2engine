# Handoff: rating fix, `convert --incremental` and the `~converted` playlist

Status as of 2026-12-19. Branch `feature/ratings-incremental` on
`lukasz-webspirit/rb2engine`, based on shizuon/rb2engine v0.8.0 (`cf5eec2`),
pushed. Open PR: https://github.com/lukasz-webspirit/rb2engine/pull/1 (into the
fork's `main`; description covers all commits and has the pre-merge checklist).
Nothing has been sent to shizuon/rb2engine.

## TL;DR

| Item | State |
| --- | --- |
| Ratings written on Engine's 0–100 scale | Done, unit-tested, **not yet checked on hardware** |
| `Track.pdbImportKey` = rekordbox track id | Done, unit-tested |
| `verify` checks rating + pdbImportKey | Done |
| `convert --incremental` (stable ids, carried waveforms, reused artwork) | Done, unit + end-to-end tested on a synthetic stick, **not yet checked on hardware** |
| `~converted` "needs analysis" playlist (`--incremental` only) | Done, unit + CLI tested, **not yet checked on hardware** |
| Desktop app: "Update existing library" + "Create ~converted playlist" checkboxes | Done, service + render tested; app launched once for a visual check, **user feedback pending** |
| Automatic analysis after conversion (`convert --waveforms`) | Researched only, not started (see *Next steps*) |

Test suite: 1105 passed, 15 skipped, 1 failed (`test_grid_repair.py::
test_runtime_assets_spectrogram_peaks_and_silence`, which also fails without
this branch's changes; see *Known pre-existing failures*).

## Commits

1. `3530f2f` fix: write ratings on Engine's 0-100 scale and store rekordbox ids
2. `909a5b5` feat: add convert --incremental (stable ids, carried waveforms and artwork)
3. `ac5b17b` docs: add handoff for the rating fix and --incremental
4. `ea192bf` feat: add ~converted "needs analysis" playlist to convert --incremental
5. `ee1ed40` feat(desktop): add library update and ~converted playlist options

## 1. Rating fix

**Bug.** `export.pdb` stores a track's rating as 0–5 stars in byte `0x59` of the
track row. Engine's `Track.rating` is 0–100 (20 per star; libdjinterop clamps to
that range, 0 = unrated). The reader, mapper and writer passed the raw star
count through, so a 3-star track was written as 3 and showed as unrated in
Engine. The unit tests fed `rating=100` into the mapper, so they never saw the
real 0–5 input, and `verify` did not compare ratings.

**Fix.**
- `mapper/track.py`: `rating_to_engine()`: 1–5 → ×20; ≤0/None → 0; values
  above 5 are treated as already on Engine's scale (clamped to 100).
- `ir_engine.py`: `EngineTrack.rb_id` (defaulted, last field). The writer
  already read `getattr(track, "rb_id")` for `pdbImportKey` and for the key of
  `insert_tracks`' id map, but the field never existed, so both fell back.
- `verify.py`: compares `Track.rating` and `Track.pdbImportKey`.
- Tests: `tests/unit/test_map_track.py::TestRatingScale`, rating byte in
  `tests/unit/test_pdb.py::test_track_row_maps_fields_and_resolves_path`.

Note: a stick converted with an older build now reports rating/pdbImportKey
discrepancies in `verify` until it is re-converted. That is intended.

## 2. `convert --incremental`

### Why

A full rebuild allocates Track ids densely (1..N) in rekordbox-id order:
- removing one track renumbers every later one, so files keyed by Track id
  (`OverviewData/<uuid>/<id>.rgb`) and Engine history (`originTrackId`) point
  at the wrong track;
- `overviewWaveFormData` is never written by the converter, so every re-run
  wipes waveforms published with `rb2engine waveforms`;
- every run re-opens every audio file to extract artwork (the slowest phase).

### Design

Keeps the existing build-locally-then-`os.replace()` safety model. Only what
goes *into* the new database changes. rekordbox stays the source of truth for
tags, BPM, key, grid, cues, loops, rating and playlists.

```
CLI convert --incremental
  └─ carry.artwork_cache(Engine Library)     # state file → {abs path: ((size, mtime_ns), art key)}
  └─ reader.read_library(artwork_cache=…)    # skips opening unchanged audio for artwork
  └─ build_library(incremental=True)
       ├─ carry.load_prior(m.db, state)      # read-only; raises PriorUnavailable → full rebuild
       ├─ carry.describe_prior_mismatch()    # schema / --database-uuid changed → full rebuild
       ├─ insert_artwork(prior_blobs=…)      # AlbumArt bytes from old m.db, read lazily
       ├─ carry.plan_track_ids()             # path match, then rb_id match, else new id > high-water
       ├─ insert_tracks(ids=…)               # explicit ids, strictly ascending
       ├─ _carry_waveforms()                 # overview + trackData sample clock if size+mtime unchanged
       ├─ _bump_sequence("Track", high-water)
       ├─ …publish as before (atomic replace)…
       └─ carry.write_state()                # after EVERY successful publish (full or incremental)
```

### Key rules (and why)

- **Id matching:** exact `Track.path` first; then `pdbImportKey` (rekordbox id)
  only if that prior track's path is not used by any incoming track (a moved or
  renamed file). Path wins because re-exports can renumber rekordbox ids while
  files stay put. Each prior track is claimed once; duplicate paths get a new id.
- **Never recycle ids:** new ids start above `high_water` = max(prior max
  Track.id, prior `sqlite_sequence` for Track, state `high_water`). Engine's
  `trigger_after_insert_Track_check_id` aborts any insert with
  `id <= sqlite_sequence.seq`, which is also why explicit ids must be inserted
  in strictly ascending order (`insert_tracks` enforces it).
- **Waveform carry:** only when the prior track has both `overviewWaveFormData`
  and `trackData`, the state has a stamp for it, and the current file's
  `(size, mtime_ns)` equals that stamp. The waveform publisher rewrites
  `trackData.samples` to the decoded frame count, so the carried waveform keeps
  that sample clock; key and sample rate come from the new build. A sample-rate
  mismatch skips the carry.
- **Artwork reuse:** `PriorArtwork` is a lazy `Mapping[str, bytes]` (only hashes
  in memory; blobs fetched by `hash` on demand) because album art can be
  hundreds of MB. It is closed before the new m.db replaces the old one
  (matters on Windows). A key missing from the old DB falls back to the normal
  read, so it is only an optimisation.
- **`--no-artwork` runs** write state entries without an `"art"` key
  (`art_known=False`), so the next run doesn't mistake "not extracted" for "no
  artwork".
- **Fallback:** no m.db, no/invalid state file, state UUID ≠ m.db UUID, schema
  or `--database-uuid` differs → full rebuild; `report.incremental.mode = "full"`
  with `reason`.

### State file

`Engine Library/rb2engine-state.json`, written atomically (tmp + fsync +
`os.replace`), sorted, no wall-clock time:

```json
{
 "database_uuid": "…",
 "high_water": 4,
 "tracks": {
  "../Contents/Bravo.mp3": {"art": null, "engine_id": 2, "mtime_ns": 1766050000000000000, "rb_id": 102, "size": 303}
 },
 "version": 1
}
```

Keys are Engine `Track.path` values (relative to `Engine Library/`), so the
file survives a different mount point (`/Volumes/RB64` vs `E:\`). A stray
`.tmp` is removed at startup. A failure to write it is logged, not fatal (m.db
is already published).

### Report

New top-level `incremental` (null for full runs without the flag):
`mode`, `reason`, `tracks_kept_id`, `tracks_new`, `tracks_removed`,
`waveforms_carried`, `artwork_reused`. Also shown in the text summary.

### Files touched

| File | Change |
| --- | --- |
| `src/rb2engine/writer/carry.py` | **New.** Prior loading, id planning, waveform-carry rule, state file, lazy artwork |
| `src/rb2engine/writer/build.py` | `incremental` flag, planning, `_carry_waveforms`, sequence bump, state write |
| `src/rb2engine/writer/tracks.py` | `insert_tracks(ids=…)`, explicit-id INSERT |
| `src/rb2engine/writer/artwork.py` | `insert_artwork(prior_blobs=…)` |
| `src/rb2engine/reader/library.py` | `read_library(artwork_cache=…)`, `_cached_artwork` |
| `src/rb2engine/cli.py` | `convert --incremental` |
| `src/rb2engine/report.py` | `incremental` section (JSON + text) |
| `tests/unit/test_incremental.py` | **New.** 17 tests |
| `README.md`, `CHANGELOG.md` | Docs |

`build_library` passes `ids=` to `insert_tracks` only when pinning, so the
existing test doubles with the old signature keep working.

## How to run

```bash
uv sync --all-extras --dev             # --all-extras pulls pywebview for the desktop app
uv run pytest -q                       # expect 1 pre-existing failure (grid repair)
uv run ruff check src tests
uv run mypy src
uv run rb2engine-gui                   # desktop app

# end user
uv tool install --force --python 3.12 \
  git+https://github.com/lukasz-webspirit/rb2engine.git@feature/ratings-incremental
rb2engine convert /Volumes/RB64                  # full build, writes state
rb2engine convert /Volumes/RB64 --incremental    # after rekordbox re-exports
rb2engine verify /Volumes/RB64
```

The project does **not** use `ruff format`; running it reformats unrelated code.

`uv` is not on the plain shell PATH on this machine; it comes from devbox
(`devbox shell`, which also syncs and activates `.venv`). Outside devbox, call
`.venv/bin/python -m pytest`, `.venv/bin/rb2engine-gui`, or
`.devbox/nix/profile/default/bin/uv` with `UV_PROJECT_ENVIRONMENT=$PWD/.venv`.

To see the desktop "Update" checkbox you need a drive that already has an
Engine library. A synthetic one-track stick:

```bash
.venv/bin/python -c "from pathlib import Path; from tests.desktop_fixture import make_drive; make_drive(Path('/tmp/test-stick'))"
.venv/bin/rb2engine convert /tmp/test-stick --no-artwork
```

## Verification done

- Unit tests: `tests/unit/test_incremental.py` covers state writing, unchanged
  source = byte-identical dump to a full build, removed tracks not shifting ids,
  no id recycling (including re-adding a removed track), moved files keeping
  their id via rekordbox id, waveform carried / dropped when audio changes /
  wiped by full rebuild, artwork reused after the source image is deleted, all
  fallbacks, planner edge cases, ascending-id guard, reader cache hit/miss.
- End to end via the CLI on a synthetic stick (export.pdb built with the
  `tests/unit/test_pdb.py` helpers): convert → fake waveform publish → remove
  one track, re-rate one, add one → `convert --incremental` → `verify` OK.
  Result: ids `[2, 3, 4]` (a full rebuild gives `[1, 2, 3]`), ratings 4★ → 80
  and 2★ → 40, waveform carried, only the new audio file opened for artwork.

## Not verified (needs the real SC Live 4)

1. A 3★ track shows 3 stars on Engine OS (5.x has on-device star ratings).
2. After `--incremental`, existing tracks, cues, playlists and history are
   intact on the player, and Engine accepts the explicit ids + bumped
   `sqlite_sequence` (Engine adding its own tracks later must not collide).
3. A real waveform-published stick keeps its waveforms through `--incremental`.
4. A real library at scale (thousands of tracks): run time vs full rebuild.

Back up the stick (`Engine Library/` + `PIONEER/`) before each test.

## 3. `~converted` "needs analysis" playlist

`convert --incremental` (default on; `--no-analysis-playlist` to skip,
`--analysis-playlist-name` to rename) adds a top-level playlist, placed last,
with every track the new m.db has no `overviewWaveFormData` for, ordered by
Engine `Track.id`. The user selects all and runs *Analyze* in Engine DJ; Engine
stores the waveform, the next incremental run carries it (state stamp +
unchanged size/mtime), so analysed tracks leave the list and it disappears.

- Only "no waveform" decides membership. Missing grid/key would never clear,
  because rekordbox values overwrite what Engine works out on every run.
- Not created for a full conversion, for `--incremental` that fell back to a
  full rebuild, when nothing needs analysis, or when rekordbox has a
  top-level playlist with the same name (logged, reported, user's list kept).
- Written through `insert_playlists` as an extra `SourcePlaylist` (negative
  `rb_id`, `sort_order` one past the top-level maximum), so the existing
  intent check covers it. Its row carries `GENERATED_LAST_EDIT_TIME`
  (`1970-01-01 00:00:01`); `verify` uses that marker to list it as generated,
  leaves it out of `playlist_count`, and still checks its chain and members.
- `counters.playlists_converted` excludes it; report section
  `analysis_playlist` = `{name, created, skipped_reason, tracks: [{engine_id, path}]}`.
- `build_library(analysis_playlist_name=None)` is the API default (off); the
  CLI passes `~converted` unless `--no-analysis-playlist`.
- Tests: `tests/unit/test_analysis_playlist.py` (13).
- Desktop app: "Update existing library" checkbox (off by default, only when
  the drive has an Engine library) → `build_library(incremental=True)` with the
  reader's artwork cache; "Create ~converted playlist" under it (on by
  default). The playlist is skipped when "Fill Engine overview waveforms" is
  on, since the fill runs after the build and would leave the list stale.
  `DesktopService.convert_drive(..., incremental=False, analysis_playlist=True)`;
  result gains `incremental` and `analysis_playlist`. Default name lives in
  `playlist_naming.DEFAULT_ANALYSIS_PLAYLIST_NAME`. Tests in
  `tests/unit/test_desktop.py`.

Hardware checks to add to the list above:
5. `~converted` shows last on the player and in Engine DJ Desktop, also when
   sorted alphabetically.
6. *Analyze* on it adds waveforms without changing rekordbox's grid or key.
7. After analysing, `convert --incremental` drops those tracks from it.

Desktop window checks (launched once on a test stick; the user closed it
without converting and has not reported back yet):
8. "Update existing library" is shown only for a drive with a library, unticked.
9. Ticking it reveals the playlist checkbox (ticked) and the *Analyze* hint;
   ticking "Fill Engine overview waveforms" greys it out and swaps the hint.
10. The confirm dialog says "backed up and updated" when Update is ticked.
11. The report shows the "Needs analysis" line; EN/中文 switch covers new text.

### Decisions made with the user

- Playlist over a `/*converted*/` comment marker: no edits to rekordbox data,
  one-click select-all in Engine DJ.
- Membership = "no overview waveform", not "imported in the last run", so a
  second convert before analysing loses nothing and the list empties itself.
- Name `~converted`, placed last via `nextListId` and sorting last by name.
- On by default with `--incremental`; never on full conversions (every track
  needs analysis then, so the list is pointless).
- Desktop: Update off by default until the hardware checks pass.

## 4. `convert --no-grids` (branch `feature/no-grids`, off `feature/ratings-incremental`)

Leaves beatgrids to Engine DJ. Full design in `docs/grid-alignment.md`.

- `build_library(no_grids=True)`: every track gets an empty grid
  (`is_beatgrid_set=0`) and `isAnalyzed=0`, except, on an incremental run,
  tracks whose previous `beatData` Engine made or edited
  (`carry.engine_grid_to_keep`: same audio stamp, set, has markers, same
  sample rate, differs from today's rekordbox grid). Those get the old bytes
  verbatim and `isAnalyzed=1`.
- `~converted` also lists `isAnalyzed = 0` tracks when `no_grids`; the desktop
  app creates it even with waveform filling on, in that mode.
- `ProvenanceRecord.grid_source = "engine"`; `verify` then only decodes
  `beatData`. Report section `grids` = `{source, kept, empty, note}`.
- CLI rejects `--no-grids --repair-grid`; the desktop service ignores repair
  when both are set. Checkbox `#no-grids` hides `#repair-option`.
- Tests: `tests/unit/test_no_grids.py` (15) + 2 in `test_desktop.py`.

Hardware checks:
8. Partly done (2026-12-22): Engine DJ Desktop, with automatic analysis
   enabled in its settings, starts analysing the `isAnalyzed=0` tracks by
   itself. Cues were kept but appeared about 50 ms late after analysis.
   Cause found and fixed (see "Time origin" below).
   Probe re-run (2026-12-22, 4,023 tracks, 484 more than the run the rule
   was derived from): median `residual_ms` under 1 ms in every group with
   more than two tracks (Info/LAME 1,973: -0.3; Info/Lavc 611: -0.3; plain
   1,332: -0.5; M4A 5: -0.6; WAV/AIFF/FLAC 38: about 0). 86% of all tracks
   within 10 ms of Engine's grid, against 30% uncorrected; the rest are
   mostly beat or half-beat disagreements between the two analyses. Engine
   rewrote no cues. Off: the two `Info/Lavf delay=0` tracks (+13 ms) and the
   one `Xing` without encoder (+34 ms); `plain +junk` (8) about -5 ms.
   The probe compares Engine's grid with rekordbox's raw beats, so it proves
   the correction amount, not that the stick holds converted positions.
   Still to do on hardware: after reconverting, check that hot cues land on
   the beat on the player. Loops and key not checked yet.

Time origin (fixes check 8; design and measurements in `docs/grid-alignment.md`):

- Engine never rewrote cues (`cues_rewritten` false on all 3,539 tracks). In
  lossy files rekordbox counts samples from earlier than Engine: MP3 Info
  frame and/or encoder+decoder delay, M4A priming.
- `reader/origin.py` `origin_samples(path, rate, waveform_entries)`; reader
  stores it on `SourceTrack.origin_samples`; `mapper.track.to_engine_origin`
  moves beats, cues and loops (cues/loops not below 0, loops keep length).
  `anlz.waveform_entry_count` reads PWV5/PWV3 headers only (seeks).
- `mpeg_header` moved from `overviews/decoder.py` to `reader/origin.py`
  (the reader must not need numpy); decoder re-imports it.
- Grid repair measures from Engine's origin; `POLICY` is now `...-v2` and rows
  store `origin_samples`, so older records are refused.
- `carry.engine_grid_to_keep(origin_samples=...)` drops pre-fix rekordbox
  grids (`_same_beats`: within 1 sample, end marker ignored).
- The deciding evidence: Lavc files split 24/51 ms with identical headers;
  only rekordbox's waveform length separated them (0-1 vs 4-5 entries over the
  header's frame count). Unexplained why rekordbox decodes the Info frame in
  some FFmpeg files. Two `Info/Lavf delay=0` tracks measured 24 ms where the
  rule gives 12 ms; one `Xing` file without encoder tag measured 34 ms (rule: 0).
- Tests: `tests/unit/test_origin.py` (incl. end-to-end convert+verify on an
  MP3), `TestTimeOrigin` in `test_map_track.py`, plus cases in
  `test_no_grids.py` and `test_grid_repair.py`.

9. Edit one grid in Engine DJ, run `convert --incremental --no-grids`, and
   confirm the edit survives on the player.
10. What the player does with an ungridded track that was never analysed.

## Known pre-existing failures (not caused by this branch)

Fail identically on `cf5eec2`. On this machine only
`test_runtime_assets_spectrogram_peaks_and_silence` still fails (grid-repair
runtime assets missing); the other two pass:
- `tests/unit/test_blobs.py::test_golden_byte_identity_roundtrip[beatData-…]`
  (golden beatData blob differs at byte 11)
- `tests/unit/test_grid_repair.py::test_runtime_assets_spectrogram_peaks_and_silence`
- `tests/unit/test_grid_repair.py::test_actual_audio_model_repairs_authored_grid`
  (grid-repair runtime/model environment)

## Known limitations / design decisions to revisit

- Edits made in Engine (on the player or Engine DJ) to tags, cues or ratings are
  still replaced by rekordbox's values in both modes.
- Change detection is `(size, mtime_ns)`. A re-tag that preserves both, or a
  filesystem that rewrites mtimes, would carry a stale waveform/artwork key.
  An audio hash would be stricter but needs reading every file.
- The determinism guarantee becomes "same previous library + same input →
  same output" in incremental mode; full builds are unchanged.
- Tracks Engine added to the stick's DB itself (not in rekordbox) are dropped,
  as before, and counted in `tracks_removed`.
- `verify` does not yet know which fields may legitimately differ for carried
  tracks; today only `trackData.samples` differs and it isn't compared.

## Next steps (suggested order)

1. **Hardware checks** above, then merge into `main`.
2. **Report the rating bug upstream** to shizuon/rb2engine and jrgutier/rb2engine
   (small, self-contained: commit `3530f2f`).
3. **Desktop window feedback** (checks 8–11 above); adjust layout/wording.
4. **`convert --waveforms`**: run `waveforms prepare` + publish after a
   successful convert, only for the tracks in `report.analysis_playlist`
   (no waveform after the carry). Automatic alternative to `~converted`:
   Engine DJ Desktop has no command line or API to trigger analysis, and
   Engine OS cannot bulk-analyse on device. The desktop app already does this
   for all empty waveforms via "Fill Engine overview waveforms".
5. Done: the "needs analysis" list became the `~converted` playlist and the
   `analysis_playlist` report section.
6. Optional `--keep-engine-ratings` (keep Engine's rating when rekordbox has 0)
   or a general `--keep-engine-edits` keyed on `lastEditTime` > last publish.
7. Optional experimental `--let-engine-analyse` (`isAnalyzed=0`,
   `isBeatGridLocked=1`) only for tracks with no rekordbox grid, after a
   hardware test shows Engine respects the lock.

## Related context

- The user hit `export.pdb artists table present but unparseable: … row offset
  3844 (slot 98) falls outside the row heap [40, 3844)` with the original
  jrgutier v0.5.0 on their stick (`/Volumes/RB64`). The shizuon fork has
  dedicated handling and tests for compact/padded final row groups
  (`tests/unit/test_pdb.py::test_compact_final_index_group_*`). Untested whether
  it fixes that stick; check it first when doing hardware tests.
- On macOS, Terminal needs *Privacy & Security → Files & Folders → Removable
  Volumes*, or the CLI fails with `Path '/Volumes/…' is not readable`.
- Research notes: Claude doc "rb2engine fork: feasibility research"; user guide:
  "rekordbox → Denon SC Live 4: USB Prep Guide".
