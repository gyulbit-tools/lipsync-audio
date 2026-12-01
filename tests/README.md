# lipsync-audio tests

`run_tests.py` runs 200 checks on `scripts/lipsync_audio.py`. All audio is generated for the tests: ffmpeg lavfi sine segments with silence between them, and mono 16-bit wav files the test writes sample by sample (so a boundary can be placed on an exact sample). The checks read output PCM samples to verify silence and to confirm that a 15 s capped window can keep exactly one sound frame. They also check that fade rounding and below-threshold lines produce an input error before any output, in both CLI modes.

The checks cover the window rule (0.7 s lead, whole seconds from 4 to 15, muting outside the line), the line boundary rule (`--search`, sound crossing `start` or `end`, other shots' ranges), every warning code, fades (including `--fade 0`), `--mix` windows at a different sample rate, sample-exact time conversion, output paths that would overwrite inputs (also hard links), shot ids that differ only in case or contain characters that are not allowed in file names, invalid JSON values (booleans, quoted strings, a non-finite number), unreadable or damaged audio, and `DECODE_ERRORS` for files that ffmpeg decodes with error lines but exit 0.

## Run

From the repository root:

```powershell
py -3 -I -B -X utf8 tests\run_tests.py
if ($LASTEXITCODE -eq 0) { py -3 -I -B -X utf8 tests\test_repairs.py }
```

After the first suite succeeds, the command also runs `test_repairs.py`; its `OK` output reports any skipped tests. `ffmpeg` and `ffprobe` must be on PATH. Some checks encode test files with the `libmp3lame`, `aac` and `mpeg4` encoders, so use a build that includes them (most full builds do). Each check prints `PASS <name>` or `FAIL <name> <detail>`. The last line is `RESULT pass=N fail=M`; the exit code is 0 when `M` is 0 and 1 otherwise. Temporary files go to a `lipsync_audio_test_*` folder in the system temp folder and are removed at the end (the last check, `temp removed`, confirms it).

To test another copy of the tool, give the folder that holds its `lipsync_audio.py`:

```powershell
py -3 -I -B -X utf8 tests\run_tests.py <folder with lipsync_audio.py>
```

## Measured run time

A full run on Windows (Python 3.14.5, ffmpeg 9.0.1, 2026-11-29) took 41.65 seconds and ended with `RESULT pass=200 fail=0` (another test run was active concurrently).

All inputs are synthetic, so a check on a real vocal stem (and listening to the cut windows) is still needed before trusting the windows for a real song.
