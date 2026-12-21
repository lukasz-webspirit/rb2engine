# Plan: Engine grid and cue edits → the stick's rekordbox export

Status: **plan only.** The phase 0 test tool exists (`tools/anlz_edit_probe.py`);
nothing else is implemented. Shares its foundations with
[engine-history-to-pdb.md](engine-history-to-pdb.md): exact track matching via
`pdbImportKey`, backup and atomic publish on the stick, a state file.

## Goal

After fixing beat grids or setting cues on Engine (hardware or Engine DJ
desktop), the user runs one command. It writes those changes into the stick's
rekordbox export, so that:

1. rekordbox picks them up into the collection when the stick is plugged in
   (**the point of the feature, and not yet known to be possible**, see E1);
2. CDJs play the stick with the corrected grids and cues;
3. the next `rb2engine convert --incremental` carries the edits forward instead
   of replacing them with the old rekordbox data.

Out of scope: writing to rekordbox's `master.db` or its own analysis files,
rekordbox XML, and `exportLibrary.db` (Device Library Plus). If E1 fails, the
XML route (generate `rekordbox.xml` with `TEMPO`/`POSITION_MARK` for "Import to
Collection") becomes the fallback and gets its own plan.

## Where the data lives

| | Engine (`Engine Library/Database2/m.db`) | rekordbox export on the stick |
| --- | --- | --- |
| Grid | `beatData`: *default* grid (what `convert` wrote from rekordbox) and *adjusted* grid (what Engine plays and edits). Sparse markers: sample offset + beat number | `ANLZ0000.DAT` `PQTZ`: one entry per beat (beat in bar 1–4, tempo ×100, time in ms). `ANLZ0000.EXT` `PQT2`: two anchor beats + 2 bytes per beat (layout only partly known) |
| BPM shown in lists | `Track.bpm` / `trackData` | `export.pdb` track row `tempo` (×100) |
| Hot cues | `quickCues`: 8 pads (label, sample offset, ARGB) + main cue | `PCOB` hot list in `.DAT` (positions); `PCO2` hot list in `.EXT` (positions, comment, colour) |
| Memory cues | none (`convert` puts them on free pads) | `PCOB` / `PCO2` memory lists |
| Loops | `loops`: 8 slots (label, start, end, colour) | hot loops and memory loops in the same lists, `cue_type = 2` |
| Track link | `Track.pdbImportKey` = PDB track id (since `3530f2f`) | track row id → `analyze_path` → ANLZ files |

`export.pdb` holds no grid or cue data, so most of this feature writes ANLZ
files, not the PDB. That makes it much less risky than the history plan's page
writer.

## The big unknowns (phase 0 settles these before any code)

| # | Question | Why it matters | How to answer |
| --- | --- | --- | --- |
| E1 | Does rekordbox copy grid/cue changes from the stick's ANLZ files into the **collection**, for a track that is already in it? | If not, goal 1 is impossible this way | Probe test below |
| E2 | If yes: what triggers it (plugging in, a preference, a prompt, loading the track from the device view, a sync) and does the file's modification time matter? | Decides the documented workflow | Probe test, with and without `--touch` |
| E3 | Are grids and cues treated differently (e.g. cues imported, grids not)? | Might ship cues only | Probe test edits both; record each |
| E4 | Does rekordbox's next export/sync overwrite the stick edits before they were imported? | Workflow order, as in the history plan | Probe test step 6 |
| E5 | `PQT2` per-beat entries: what are the 2 bytes per beat? Can a writer drop or regenerate `PQT2` when the beat count or tempo changes, and do rekordbox and CDJs accept a stale or missing `PQT2`? | Real grid edits change tempo and beat count; the probe only shifts, which keeps `PQT2` consistent | Compare `PQT2` across real tracks with constant/variable tempo; probe variant with `PQT2` removed |
| E6 | Do grid/cue edits made on Engine **hardware** land in the stick's `m.db`? Which blobs change (adjusted grid only? main cue)? | The reader's input | Copy `m.db` before and after editing one track on the player and in Engine DJ desktop |
| E7 | `PCPT` `order_first` / `order_last` (memory cue linked list) and the `PCOB` `memory_count` field | Needed only to add or remove memory cues/loops | Real samples with 0, 1 and several memory cues |

**Gate:** if E1 is "no" for both grids and cues, stop and decide between
(a) shipping the stick writer anyway for goals 2 and 3 only, and (b) the XML
route. Write the findings into this file either way.

### Phase 0 probe test

Run on a stick you have a backup of, with rekordbox closed. Pick a track that
is in your rekordbox collection, has its grid set, and has at least one hot
point cue (A–H) and a free pad.

```sh
# 0. Back up the whole PIONEER folder of the stick first.
python tools/anlz_edit_probe.py list /Volumes/STICK --search "artist or title"
python tools/anlz_edit_probe.py make /Volumes/STICK --track <id> --out ~/anlz-probe-<id>
#    → prints exactly what rekordbox should show; nothing on the stick changed yet
python tools/anlz_edit_probe.py apply ~/anlz-probe-<id> /Volumes/STICK
```

The probe makes three recognisable changes to that one track's `.DAT` and `.EXT`:
grid moved half a beat later (`PQTZ` and the `PQT2` anchors), the
lowest-lettered hot point cue moved one bar, and a new hot cue named `PROBE`
on the first free pad. Every other tag stays byte-identical and the result is
re-read with the converter's own ANLZ reader before anything is written.

Then:

1. Before plugging in: note the track's grid and hot cues in the rekordbox
   collection (screenshot).
2. Plug the stick into rekordbox. Note any prompt or import message.
3. Look at the track **in the device view** (the stick's own library): are the
   changes visible there? This shows whether rekordbox reads the ANLZ files at
   all.
4. Look at the track **in the collection**: grid, cue A, new cue `PROBE`?
   Also load it in a deck. → E1, E3.
5. If nothing changed: eject, `restore`, `apply --touch` (new modification
   times), and repeat 2–4. Also look through the rekordbox preferences for
   anything about importing from devices or DJ players, and try dragging the
   track from the device to the collection. → E2.
6. Export or sync any playlist to the stick, then check whether the probe
   edits are still in the stick's files (`apply` reports "matches neither copy"
   if rekordbox rewrote them). → E4.
7. Optional, if available: load the track on a CDJ and check that grid and cues
   match the probe's description.
8. `python tools/anlz_edit_probe.py restore ~/anlz-probe-<id> /Volumes/STICK`
   (if rekordbox already rewrote the files, there is nothing to restore).

Record: rekordbox version, macOS/Windows, the answers for each step, and
`manifest.json` from the probe folder. Put anonymised before/after ANLZ bytes
under `tests/fixtures/edits/`.

## Design (assuming phase 0 says "go")

```
rb2engine edits list   <stick>                     # read-only: tracks with Engine edits, and what changed
rb2engine edits to-rb  <stick> [--dry-run] [--grids/--no-grids] [--cues/--no-cues] [--track ID…]
  ├─ engine_edits.read(m.db)                       # read-only: beatData, quickCues, loops, pdbImportKey
  ├─ baseline: re-run the forward mapping on the stick's current ANLZ files
  │     (+ the grid-repair shifts recorded at convert time) → what convert wrote
  ├─ diff: Engine now vs baseline → per-track edits; conflicts if the stick changed since convert
  ├─ reverse-map edits onto the original rekordbox entries
  ├─ anlz_writer: rewrite PQTZ/PQT2/PCOB/PCO2 only, every other tag byte-identical
  ├─ optional: export.pdb track row tempo (same-size in-place edit)
  ├─ verify: re-read with reader/anlz.py; forward-map again → must equal Engine's adjusted data
  └─ publish: backup + temp file + os.replace per file; state file update
```

### Detecting edits (no guessing)

The forward mapping is deterministic, so the baseline is exactly what
`convert` wrote into Engine. Anything in Engine that differs from it is an
edit. Using the *default* grid alone is not enough: grid repair writes a
different adjusted grid on purpose, so the baseline must replay the recorded
repair shifts (as `verify` already does).

If the recomputed **default** grid differs from Engine's stored default grid,
the stick's rekordbox data changed after the last convert (re-export). Then
both sides changed: skip the track and report a conflict. Never merge.

### Grids

- Expand Engine's adjusted markers into one beat per beat number over the
  track's length: interpolate positions between markers, beat in bar =
  `beat_number mod 4 + 1`, tempo per beat from the local beat length. This
  reverses `mapper/beatgrid.py`, including the −4 normalisation.
- Round times to whole ms (`PQTZ` resolution). Round-trip test: reverse map →
  forward map must give Engine markers back within the mapper's existing
  interpolation tolerance.
- `PQTZ` length may change → rewrite the tag and the `PMAI` file length.
- `PQT2`: per E5, either regenerate it or drop it. Until E5 is answered, only
  write grid edits that keep the beat count and tempo (pure shifts and bar-phase
  changes), and report the rest as unsupported.
- If the BPM changed, update the `export.pdb` track row `tempo` in place
  (same size; every other byte of the file checked identical). Otherwise rekordbox
  and CDJ lists would show the old BPM.

### Cues and loops

`mapper/cues.py` merges rekordbox cues into Engine's slots (hot cues keep their
pad, memory cues fill free pads in time order, loops go to loop slots, extras
are dropped). Engine has no idea where a pad came from, so the reverse mapping
works only on differences, slot by slot, using the baseline to know each
slot's source entry:

| Engine change | rekordbox change |
| --- | --- |
| Pad moved | Move its source entry (hot cue or memory cue), in `PCOB` and `PCO2` |
| Pad renamed / recoloured | Update the source entry's `PCO2` comment / colour (colour via the reverse of `reader/colors.py`) |
| New pad (no source) | New hot cue on that letter |
| Pad cleared | Delete its source entry |
| Loop slot moved / changed length | Move its source loop |
| New loop (no source) | New memory loop (needs E7), or report unsupported in v1 |
| Main cue changed | Report only in v1 (rekordbox has no separate main cue in ANLZ) |

Never touched: memory cues that never got a pad, cues dropped for lack of slots,
and any entry whose slot did not change. Edge case to decide in phase 3: a pad
that came from a memory cue and was then moved in Engine. Default: move the
memory cue, don't promote it to a hot cue.

### Writer and safety

- **Scope:** only `PQTZ`, `PQT2`, `PCOB`, `PCO2` in `.DAT`/`.EXT`, and
  optionally the `tempo` field in `export.pdb`. `.2EX`, waveforms, `PPTH`, PSSI
  and unknown tags: byte-identical, checked before publishing (the probe's
  `check_result` is the model).
- **Lenient in, exact out:** keep each entry's unknown bytes (status, `u1`,
  padding, colour tail) from the source entry. New entries are cloned from an
  existing entry in the same list, as the probe does.
- Refuse to run while rekordbox might have the stick open (documented, plus
  `--dry-run` first in the desktop app). Take `library_lock` for the Engine side.
- Back up every file before its first change to
  `PIONEER/rb2engine-backup/<timestamp>/…` (same relative paths). Write to a
  temp file, fsync, `os.replace`.
- **State file:** per Engine track, the hash of the `beatData` / `quickCues` /
  `loops` blobs that were written back, so running again adds nothing. After
  the next `convert --incremental`, default and adjusted are equal again and
  there is nothing left to send.
- One track fails → skip that track, report it, continue. Never write cue
  times past the track's end or a grid with no beats.

### Workflow order (document in README and TROUBLESHOOTING)

1. Edit grids and cues on Engine.
2. `rb2engine edits to-rb <stick>` (and `history to-rb` if wanted).
3. Plug into rekordbox and let it import (exact steps from E2).
4. Only after that: export/sync from rekordbox, then `convert --incremental`.
   An export before step 3 overwrites the stick's ANLZ files (E4). The edits
   stay in Engine's `m.db`, so step 2 can be repeated; step 2 reports a
   conflict for tracks whose rekordbox data changed meanwhile.

## Modules

| Module | Purpose |
| --- | --- |
| `src/rb2engine/engine_edits.py` (new) | Read `m.db` read-only; decode with `writer/blobs.py`; baseline via the forward mapper; per-track `GridEdit` / `CueEdit` lists; conflict detection |
| `src/rb2engine/mapper/reverse.py` (new) | Engine markers → dense beats; slot diffs → rekordbox entry operations |
| `src/rb2engine/writer/anlz.py` (new) | Tag-level ANLZ rewriter, grown from `tools/anlz_edit_probe.py` |
| `src/rb2engine/writer/pdb_patch.py` (new, optional) | Same-size in-place track row field edit (`tempo`) |
| `src/rb2engine/edits_cli.py` (new) | `edits list` and `edits to-rb`, wired into `cli.py` like `waveforms_cli.py` |

## Phases

| Phase | Work | Done when |
| --- | --- | --- |
| 0 | Probe test (E1–E4) on the user's rekordbox; E5–E7 from real samples | Findings written here; go/no-go decided |
| 1 | `engine_edits` reader + baseline + `edits list` (read-only) | Correct list of edited tracks on the user's real stick after editing a few on Engine |
| 2 | Reverse grid mapping (shift/phase only until E5) | Round-trip property tests (hypothesis) through the forward mapper |
| 3 | Reverse cue/loop mapping | Table above covered by unit tests, including the merge edge cases |
| 4 | ANLZ writer (+ optional PDB tempo patch) | Untouched tags byte-identical; reader round-trip; matches rekordbox-written bytes for the same edit where a sample exists |
| 5 | `edits to-rb` with backup, atomic publish, state file, `--dry-run`, report JSON | CLI tests on a synthetic stick; running twice adds nothing; conflict path tested |
| 6 | Hardware acceptance (below) | All checks pass on the user's setup |
| 7 | Desktop app action "Send Engine edits to rekordbox", dry run first | Service and render tests; user feedback |

## Hardware acceptance checklist

- [ ] rekordbox shows the edited grids and cues in the collection after the documented steps
- [ ] Unedited tracks and unedited cues of edited tracks are unchanged in rekordbox
- [ ] Running `edits to-rb` again changes nothing
- [ ] CDJs (if available) load edited tracks with the new grid and cues
- [ ] `convert --incremental` afterwards gives default grid = adjusted grid for edited tracks, and pads as edited
- [ ] rekordbox can still export/sync to the stick afterwards
- [ ] Engine hardware still loads the stick

## Risks

| Risk | Mitigation |
| --- | --- |
| rekordbox never imports from the stick (E1) | Phase 0 gate; XML fallback |
| `PQT2` cannot be regenerated (E5) | Limit grid write-back to shifts/phase changes, or drop `PQT2` if rekordbox and CDJs accept it |
| A broken ANLZ file breaks the track on CDJs **and** for `convert` | Tag-scoped writer, byte-identical checks, re-read before publish, per-file backup |
| Stick rekordbox data changed after convert (re-export) | Conflict detection against the stored default grid; skip, never merge |
| Wrong reverse mapping silently moves the wrong cue | Diff-only policy, baseline from the deterministic forward mapper, report lists every change in human terms (`edits list`) |
| Stick converted before `3530f2f` (no `pdbImportKey`) | Skip those tracks and say to reconvert, as the history plan does |

## References

- `tools/anlz_edit_probe.py` and `tests/unit/test_anlz_edit_probe.py`: tag-level edits this plan grows from
- `src/rb2engine/reader/anlz.py`: lenient `PCOB`/`PCO2` layouts checked against real sticks
- `src/rb2engine/mapper/beatgrid.py`, `mapper/cues.py`: the forward mapping to reverse
- `src/rb2engine/writer/blobs.py`: `beatData`, `quickCues`, `loops` codecs
- Deep Symmetry crate-digger `rekordbox_anlz.ksy`; pyrekordbox `anlz/structs.py` (`PQT2` is only partly decoded there)
- [engine-history-to-pdb.md](engine-history-to-pdb.md): shared safety model and state file
