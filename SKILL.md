---
name: lipsync-audio
description: Cut per-shot vocal clips ("song windows") from a vocal stem for lip-sync video models such as Seedance and Kling. The default requested lead is 0.7 s before the first detected sound. The actual `lead_s` can be shorter near the start of the stem or when earlier sound limits the usable silence. The full window is 4 to 15 whole seconds. The line and its available margins are kept, so quiet audio in the kept pre-sound margin can shorten complete silence. Samples outside `[keep_from, keep_to)` are muted. Use when the user asks for lip-sync audio, song windows, vocal cuts per shot, "cut the vocal for Seedance", "Kling lip-sync audio", or "lipsync-audio". Not for generating the video itself or for reverse-engineering a reference video.
---

# lipsync-audio

Makes one vocal window per shot for a lip-sync model. The rules come from Seedance experiments; other models are not verified. The tool uses only the Python standard library plus `ffmpeg` and `ffprobe` on PATH. Script messages are in English; report to the user in the user's language.

## Run

- Tool: `scripts\lipsync_audio.py` next to this file.
- Python: 3.7 or later, standard library only (tested with 3.14). On Windows a bare `python` can be the Microsoft Store stub; `py -3` is the python.org launcher. Run with `-I -B -X utf8`: `-I` keeps the work folder and `PYTHON*` variables out of the import path, `-B` writes no `__pycache__`, `-X utf8` makes Python write UTF-8. When capturing preview JSON in Windows PowerShell 5.1, first set `[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)` in that session.
- Command: `py -3 -I -B -X utf8 <skill>\scripts\lipsync_audio.py --vocal <vocal wav> --shots <shots.json> --out <folder> [--mix <full mix wav>] [--dry-run]`
- Options: `--lead 0.7` (seconds before the first sound), `--noise -35` (silence threshold in dB), `--min-silence 0.2`, `--search 1.0`, `--tail 0.1` (only tail available before the next detected sound or the vocal stem’s end can extend the window), `--pre-keep 0.05`, `--fade 0.02` (0 is an instant mute).
- Exit codes: 0 success (also with warnings); 2 input error; 1 an output file could not be written, including a file that another process created after the check. That file is preserved. Input errors include a shot with a detected line but no qualifying line sample that remains nonzero in the final vocal window (capped at 15 s, checked before any files are written and in a dry-run), an existing entry at a planned output path (including symbolic links and hard links), an output path that is the same as an input or another output path (also checked in a dry-run with `--out`), duplicate JSON object keys, shot ids that collide after file-name conversion (ignoring case), a `start` after the end of the audio, audio that ffmpeg cannot read or that makes ffmpeg exit non-zero (`--mix` too, also in a dry-run), and JSON `true`, `false` or quoted strings as times. If qualifying source samples lie beyond the capped window, reduce the lead or split the shot. If the full line is below the threshold, check the shot times, `--noise` and `--min-silence`. If the fade alone removes the remaining sound, reduce `--fade`. When ffmpeg exits 0 but prints decoding error lines, the run does not stop and reports `DECODE_ERRORS`.

## Shots JSON

For each shot give the rough start and end (seconds) of the lines sung in that shot. Add `lead` only to change the lead for one shot.

The sound inside `[start, end)` is the shot's line. Sound that crosses a boundary joins the line only when it ends (or starts) within `--search` of the boundary and the extension stays outside other shots' ranges. Otherwise the line is cut at the given time. This rule also applies inside continuous sound. Use `--search 0` to cut at a supplied boundary inside continuous sound. When there is silence between lines, put the times inside that silence. The full rule is in `README.md`, "How a line is chosen".

```json
{"shots": [
  {"id": "v1", "start": 20.1, "end": 27.9},
  {"id": "c1", "start": 62.1, "end": 70.0, "lead": 0.8}
]}
```

The report writes each `id` as text before file-name conversion. A JSON number such as `2.50` is reported as `"2.5"`. Use string IDs when joining reports to the shot list.

Save the example as UTF-8 (with or without BOM) or UTF-16 LE with BOM. In PowerShell 5.1:

```powershell
$json = @'
{"shots": [
  {"id": "v1", "start": 20.1, "end": 27.9},
  {"id": "c1", "start": 62.1, "end": 70.0, "lead": 0.8}
]}
'@
$json | Out-File -LiteralPath .\shots.json -Encoding UTF8 -NoClobber
```

## Order of work

1. Find the lead vocal stem of the song (a separated or exported vocal track, wav preferred).
2. Write the shots JSON from the rough start and end seconds of the lyric lines. A window is at most 15 s including the actual lead, so keep the line (first sound to line end) at most `15 s - actual lead_s`; with a 0.7 s lead this is 14.3 s. Save it using the example above.
3. Run with `--dry-run` using the final `--out`, `--mix` if you plan to cut a mix, and every cutting option. Read the warnings in the JSON. If any planned WAV or `windows.json` already exists, preview and render exit 2 before writing. Choose a new `--out` folder or move the existing files yourself.
4. If a silent pause is shorter than `--min-silence`, reduce `--min-silence` and dry-run again. If reverb or noise fills the pause, try raising `--noise` to -30 or -25.
5. When the warnings are settled, remove only `--dry-run` and run the same command to write the outputs.

Run from your audio and shots folder, or adjust the input paths. Choose the skill directory used at installation.

```powershell
$skillDir = "$env:USERPROFILE\.claude\skills\lipsync-audio"
# For a project install, replace the line above and substitute the actual project path.
# $skillDir = "<project>\.claude\skills\lipsync-audio"
py -3 -I -B -X utf8 (Join-Path $skillDir 'scripts\lipsync_audio.py') --vocal "Lead Vocal.wav" --shots shots.json --out out --mix mix.wav --dry-run
```

Output: `<id>_vocal.wav` (line and available margins kept, muted outside `[keep_from, keep_to)`, exactly `length_s` seconds), `<id>_mix.wav` with `--mix`, and `windows.json`.

Warning interval lists show the first four times and the number omitted.

## Warning codes and what to do

Vocals with more than two channels and every mix produce a file-level `CHANNEL_LAYOUT` warning: decoding may rearrange or lose channels, including after layout changes, and output WAV does not preserve the channel layout. Verify the audio.



- `NO_LEAD_SILENCE`: the tool muted nonzero source samples before `keep_from` in the lead region. The field `lead_silent_in_source` checks whether every source sample in the lead is zero.
- `LINE_END_IN_SOUND`: sound continues past the line end for longer than `--search`, or into another shot's line, so it was cut at the given end. Recheck the end time, or keep it if intended.
- `TOO_LONG`: the line was really cut at the 15 s window end (reported even for one sample), and at least one qualifying line sample remains nonzero in the output. Split the shot in two.
- `OTHER_LINE_IN_WINDOW`: sound of another shot's line (ranges not overlapping) is inside this window and was muted. The message gives the times of nonzero source samples in that line outside this window’s kept range, including samples below the detection threshold.
- `OVERLAP_LINES`: the `[start, end)` ranges of two shots share at least one sample. The message reports whether the shared source region is silent and shows where nonzero vocal output remains in each shot after cutting and 16-bit fade rounding. Times are displayed to the millisecond. It also gives the times of nonzero source samples from the other line outside this window’s kept range. Fix the boundaries unless you mean to use the same line in two shots.
- `NO_ONSET_FOUND`: `start` is inside continuous sound (that sound began more than `--search` earlier, or the extension to its start overlaps another shot's line), so it was cut at `start`. Listen for a clipped first word and fix `start`.
- `ONSET_AMBIGUOUS`: the start of the sound crossing `start` was taken as the first sound, so the window opens before `start`, but another sound starts inside the given range. If the earlier sound is the last word of the previous line, move `start` to the time in the warning (then the later sound becomes the first sound).
- `ONSET_FAR`: the first sound is more than `--search` after the given start. Fix `start` or adjust `--noise`.
- `NO_SOUND`: no detected sound interval inside the line, or the range is shorter than one sample and holds none. The entire `*_vocal.wav` is silent, including sound below the threshold. With `--mix`, `*_mix.wav` keeps the mix audio in the same window. Recheck the times or `--noise`. This shot gets no lead or `TOO_LONG` warning; `PAST_END` can still occur when the window exceeds the file or the supplied shot end exceeds the vocal beyond the rounding allowed below.
- `DECODE_ERRORS`: ffmpeg exited 0 but printed decoding error lines. It is a file-level warning: it is in the top-level `warnings` of `windows.json` and of the dry-run JSON, and on stderr as `WARN - DECODE_ERRORS`. Junk bytes at the end of a file (seen in some MP3 exports) lose no samples and can be ignored; damaged frames lose samples and shift every later time. Read the error lines and re-export the file if needed.
- `PAST_END` reports a shot end beyond the decoded vocal and padding when a window extends past the decoded vocal or mix. Use the reported `duration_s` as `end` to allow for its six-decimal rounding. A window that needs padding still warns. If an end fade applies to the vocal, its boundary is min(keep_to, source end).
- `STALE_VOCAL` is a top-level warning listing leftover `*_vocal.wav` files in `--out` outside the current shot list. The input vocal itself, including a hard link, is excluded. The files stay in place. The warning also reports when the folder scan fails.
- `NO_LEAD`, `LEAD_SHORT`, `LEAD_SHORTENED`, `LEAD_OUT_OF_RANGE`: see `README.md`. `LEAD_SHORT` means the computed start would be before the file and was clamped to 0; `LEAD_SHORTENED` means the lead was reduced first to fit usable silence (or onset is 0). Both can open at 0. `NO_LEAD_SILENCE` can also appear if source samples are muted.

In a saved `windows.json`, resolve `vocal_file` and `mix_file` from the directory containing the report.

In `windows.json` each shot's `samples` and the top-level `sample_rate` refer to the vocal. Do not apply those indices directly to the mix: its start frame is `ceil(window_start * mix_rate / vocal_rate)`. Second values are "sample number / sample rate" written with 6 decimals for reading. `given_start` and `given_end` in seconds are the values from the shots JSON rounded to 6 decimals, so read their sample numbers from `samples`. For a `NO_SOUND` shot, `first_sound` and `line_end` use the input range's sample boundaries for window placement. This means `line_end` can be past the source end.

## Limits

- Only the first audio track is used. It is decoded once to 16-bit samples in memory, and time is "sample number / sample rate" (a given time t is the first sample at or after t). For wav this equals playback time measured from the file's beginning. Files with timestamp gaps, a non-zero start time, encoder delay in compressed formats, or a sample-rate change inside the track can differ from playback time (see `README.md`, "Time is the decoded sample").
- For audio file names beginning with `-`, use `--vocal=-intro.wav` or `--mix=-intro.wav`, or prefix the name with `./`. FFREPORT is removed from the ffmpeg and ffprobe child environment. Vocal and mix use their own decoded sample zero; BWF time references are not aligned, so align the sources first. A vocal-only run leaves old mix files in place. A successful vocal-only preview or render reports `STALE_MIX` when the specified `--out` contains an existing mix file for a current shot.
- The whole input is kept in memory: about 144 MiB peak for a 5-minute 48 kHz stereo vocal, about 199 MiB with a `--mix` of the same length.
- The first sound is found by level only (the silencedetect amplitude threshold computed directly on the samples; stereo silence boundaries can differ). Breaths or reverb that meet the threshold count as sound, and detection joins silences shorter than `--min-silence` into sound intervals. For a shot with a detected line, the final window must contain a sample within both the line and `[keep_from, keep_to)` whose source value is nonzero and meets the threshold in magnitude, and whose value in the same channel stays nonzero after the fade and 16-bit rounding.
- Not verified by feeding the output to Seedance; only the synthetic audio tests pass (`tests\run_tests.py`, silence checked on the output PCM samples).
- On real lead vocal stems the default `--noise -35` finds few silences between lines, so window accuracy is in practice the accuracy of the given times. With -25 the first sound was seen to be detected 0.2-0.3 s late in places (an observation, not confirmed by listening).
- Seedance can drop about 0.3 s of leading silence and sing slower; matching that after generation is outside this tool.
