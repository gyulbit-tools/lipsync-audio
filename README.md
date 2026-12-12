# lipsync-audio

A Claude Code skill (plus the script behind it) that cuts per-shot vocal clips, "song windows", from a vocal stem for lip-sync video models such as Seedance and Kling.

[Korean README](README.ko.md)

The rules come from Seedance experiments; other models are not verified.
- The default request is 0.7 s before the first detected sound. The actual `lead_s` from the window start to first detected sound can be shorter near the start of the stem or when earlier sound limits usable silence. Quiet audio in the kept pre-sound margin can shorten the fully silent part further.
- The full window length is a whole number of seconds equal to the generation length, from 4 to 15 s.
- The line and its available margins are kept; samples outside `[keep_from, keep_to)` are muted with a 20 ms fade.

`SKILL.md` is the entry point Claude reads: the order of work and what to do about each warning. This README has the full rules.

## Install

This is a Claude Code skill. From the directory containing `lipsync-audio`, choose the user or project destination and run the commands.

```powershell
# User level
$skillDir = "$env:USERPROFILE\.claude\skills\lipsync-audio"
# For one project, use the following destination instead
# $skillDir = "<project>\.claude\skills\lipsync-audio"

$source = ".\lipsync-audio"
$scriptsDir = Join-Path $skillDir 'scripts'
New-Item -ItemType Directory -Force -Path $scriptsDir | Out-Null
$files = 'SKILL.md', 'README.md', 'README.ko.md', 'LICENSE'
Copy-Item -LiteralPath ($files | ForEach-Object { Join-Path $source $_ }) -Destination $skillDir -Force
Copy-Item -LiteralPath (Join-Path $source 'scripts\lipsync_audio.py') -Destination $scriptsDir -Force
```

Then give Claude Code a vocal stem and the rough times of the lines per shot, and ask something like "cut lip-sync audio for these shots". You can also run the script directly; see below. Run the optional tests from the source folder.

## Requirements

- Python 3.7 or later, standard library only (tested with Python 3.14). On Windows a bare `python` may be the Microsoft Store stub; `py -3` is the python.org launcher.
- `ffmpeg` and `ffprobe` on PATH (tested with ffmpeg 9.0.1).
- Any OS that runs those. The examples are PowerShell; the script itself does not depend on it.

## Usage

Run from your audio and shots folder, or adjust the input paths. Choose the skill directory used at installation.

```powershell
$skillDir = "$env:USERPROFILE\.claude\skills\lipsync-audio"
# For a project install, replace the line above and substitute the actual project path.
# $skillDir = "<project>\.claude\skills\lipsync-audio"
py -3 -I -B -X utf8 (Join-Path $skillDir 'scripts\lipsync_audio.py') --vocal "Lead Vocal.wav" --shots shots.json --out out --dry-run
```

`-I` keeps the work folder and `PYTHON*` variables out of the import path, `-B` writes no `__pycache__`, and `-X utf8` makes Python write UTF-8. When capturing the preview JSON in Windows PowerShell 5.1 (for example, piping to `ConvertFrom-Json`), first set `[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)` in that session.

To read a saved report in PowerShell 5.1: `Get-Content -LiteralPath .\out\windows.json -Raw -Encoding UTF8 | ConvertFrom-Json`.

For relative audio file names beginning with `-`, use `--vocal=-intro.wav` or `--mix=-intro.wav` (or prefix the name with `./`).

Main options: `--lead 0.7` (seconds before the first sound), `--noise -35` (silence threshold in dB), `--min-silence 0.2` (shortest silence), `--search 1.0` (the most a line boundary may move, to the edge of the sound crossing it), `--tail 0.1` (kept after the line end), `--pre-keep 0.05` (kept before the first sound), `--fade 0.02` (0 is an instant mute). `--tail` ends at the next detected sound or the end of the vocal stem, whichever comes first. Only the available tail can increase the integer window length. `--pre-keep` stops at the end of the previous detected sound. When seconds are turned into samples, limits are never exceeded: `--search` (a maximum distance) rounds down and `--min-silence` (a minimum length) rounds up.

`--dry-run` prints the computed JSON and writes no files. Use the final `--out`, optional `--mix` and all cutting options in the preview. When ready, remove only `--dry-run`. FFREPORT is removed from the ffmpeg and ffprobe child environment.

Both preview and render check the planned WAV and `windows.json` paths when you give `--out`. If any planned output already exists, both exit 2 before writing. Choose a new `--out` folder or move the existing files yourself.

Exit codes:
- 0: success, also with warnings.
- 2: input error. A time that is not a number or cannot become a finite float (JSON `true`, `false` and quoted strings are refused too); a negative `lead`; a shot with a detected line but no qualifying line sample that remains nonzero in the final vocal window (capped at 15 s, checked before any files are written and in a dry-run); duplicate JSON object keys; shot ids that collide after file-name conversion (ignoring case); an existing entry at a planned output path (including symbolic links and hard links); an output path that is the same as an input or another output path; a `start` after the end of the decoded audio; an audio file that ffmpeg or ffprobe cannot read or that makes it exit non-zero (`--mix` too, also in a dry-run). When ffmpeg exits 0 but prints decoding error lines, the run goes on with a `DECODE_ERRORS` warning (see "Warning codes").
- 1: an output file could not be written. If another process creates a planned file after the check, that file is preserved and the run stops with code 1. The tool attempts to remove only files created by the failed run, including incomplete files. It warns and leaves a file in place if it cannot safely remove it.

## Input example (shots.json)

```json
{"shots": [
  {"id": "v1", "start": 20.1, "end": 27.9},
  {"id": "c1", "start": 62.1, "end": 70.0, "lead": 0.8}
]}
```

Save as UTF-8 (with or without BOM) or UTF-16 LE with BOM. In PowerShell 5.1, for example:

```powershell
$json = @'
{"shots": [
  {"id": "v1", "start": 20.1, "end": 27.9},
  {"id": "c1", "start": 62.1, "end": 70.0, "lead": 0.8}
]}
'@
$json | Out-File -LiteralPath .\shots.json -Encoding UTF8 -NoClobber
```

`start` and `end` are the rough times (seconds) of the lines sung in that shot. Give `lead` only to change it for one shot.

The shot id becomes part of the output file names. ASCII letters, digits, `_`, `-` and Hangul syllables are kept; every other character becomes `_`. An empty id becomes `shot` for the file name, so it conflicts with an id of `shot`. Ids that become the same file name ignoring case are refused.

The report writes each `id` as text before file-name conversion. A JSON number such as `2.50` is reported as `"2.5"`. Use string IDs when joining reports to the shot list.

## Time is the decoded sample

- Only the first audio track of a file is used. ffmpeg decodes it once to 16-bit samples kept in memory, and the analysis (finding sound), the window plan, the warnings and the cutting all use those sample numbers.
- The track is decoded at the sample rate and channel count ffprobe reports for it. Time is "sample number / sample rate". A given time t is the first sample at or after t. Example: at 48 kHz, `start` 20.1 is sample 964800 and `end` 27.9 is the range up to (not including) sample 1339200.
- This time can differ from the playback time of a player or editor. For files whose samples run without gaps from the start, such as wav, they are the same.
  - Timestamp gaps: a gap does not count as time. Samples are placed back to back, so after a gap the time is earlier than playback time by the gap.
  - A first timestamp that is not 0: the first sample is 0 s, so times differ by the start delay.
  - Compressed files such as mp3 and aac: the reference is the PCM ffmpeg returns. Removal of encoder delay depends on the file’s delay metadata; vocal and mix may start at different decoded positions, and editors may handle delay differently.
  - A sample rate change inside the track: ffmpeg resamples to the fixed rate; sample-rate changes can alter the decoded sample count, so later times and the end can differ from segment-by-segment timing. The changed part is resampled rather than original samples. A channel count change is remixed to the fixed count too.
  - Missing track duration or a track duration that differs from the container: the decoded samples determine the file length.
- The report gives `duration_s` as the decoded sample count divided by the sample rate, rounded to six decimal places.

## How a line is chosen

- The sound inside `[start, end)` is the shot's line.
- A block of sound that crosses a boundary (`start` or `end`) joins the line only when its edge is within `--search` of the boundary and the extension would not overlap another shot's `[start, end)`. Otherwise it is cut at the given time.
- Detected sound intervals that ended before `start` or start after `end` are outside the line; samples outside `[keep_from, keep_to)` are muted.
- A boundary inside continuous sound can also move under this rule. Use `--search 0` to cut at the supplied boundary inside continuous sound. Adjacent shot ranges stop an extension into each other's range, so they split at the same sample when they meet inside the sound. When there is silence between lines, giving `start` and `end` inside that silence is the most accurate.

## Output example

`out/v1_vocal.wav` (line and available margins kept, muted outside `[keep_from, keep_to)`, exactly `length_s` seconds), `out/v1_mix.wav` (with `--mix`: the same time span, nothing muted), `out/windows.json` (with `sample_rate`, `channels` and `duration_s` at the top).

Vocal and mix times are relative to each file's decoded first sample; BWF time references are not aligned. Align the files before use. A vocal-only run leaves old mix files in place. A successful vocal-only preview or render reports `STALE_MIX` when the specified `--out` contains an existing mix file for a current shot.

One shot from a `--dry-run` on a real 48 kHz stereo lead vocal stem:

```json
{"id": "v1", "given_start": 20.1, "given_end": 27.9, "first_sound": 20.107771, "line_end": 27.9,
 "window_start": 19.407771, "window_end": 28.407771, "length_s": 9, "lead_s": 0.7,
 "lead_silent_in_source": false, "keep_from": 20.057771, "keep_to": 27.9,
 "samples": {"given_start": 964800, "given_end": 1339200, "first_sound": 965173, "line_end": 1339200,
             "window_start": 931573, "window_end": 1363573, "keep_from": 962773, "keep_to": 1339200},
 "warnings": [
   {"code": "LINE_END_IN_SOUND", "message": "sound continues past 27.90s (to 40.71s, more than 1.0s); cutting at 27.90s"},
   {"code": "NO_LEAD_SILENCE", "message": "kept lead 0.70s and muted source sound in the lead region"}]}
```

In a saved `windows.json`, `vocal_file` and `mix_file` are paths relative to the report folder. Resolve them from the directory containing the report.

The sample numbers in `samples` and top-level `sample_rate` refer to the vocal. Do not apply them directly to the mix: its start frame is `ceil(window_start * mix_rate / vocal_rate)`. End values (`line_end`, `window_end`, `keep_to`, `given_end`) are the first sample after the span. Seconds are rounded to 6 decimals for display and may not recover the original sample number, particularly at high sample rates. `given_start` and `given_end` in seconds are the supplied values rounded to 6 decimals. Always use `samples` for sample positions. For a `NO_SOUND` shot, `first_sound` and `line_end` use the input range's sample boundaries for window placement. This means `line_end` can be past the source end.

`keep_from` to `keep_to` is the planned kept part. Cutting and warnings use the same sample numbers, so every sample outside it is 0 (with `--fade 0` too, from the boundary sample on). The fade lies inside the kept part (no fade on a side that touches the window edge); when the source ends earlier, its end boundary is min(keep_to, source end). A `NO_SOUND` shot has `keep_from` equal to `keep_to`, so its entire vocal WAV is 0, including sound below the threshold. The `--mix` window starts at the first mix sample at or after the time of the vocal window's first sample, and is `length_s` seconds at the mix's own sample rate and channel count.

## Warning codes

Vocals with more than two channels and every mix produce a file-level `CHANNEL_LAYOUT` warning: decoding may rearrange or lose channels, including after layout changes, and output WAV does not preserve the channel layout. Verify the audio.



- Lead (only for shots with a line; a `NO_SOUND` shot gets none of these):
  - `NO_LEAD`: the line starts at 0 s.
  - `LEAD_SHORT`: after choosing the lead, the calculated window start would be before the file, so it is clamped to 0. The message gives the actual lead.
  - `NO_LEAD_SILENCE`: the tool muted nonzero source samples before `keep_from` in the lead region. The message gives the final `lead_s`. The field `lead_silent_in_source` checks whether every source sample in the lead is zero.
  - `LEAD_SHORTENED`: when there is an earlier sound, 0.05 s is kept from its end, and the usable silence was shorter than the requested lead, so the real lead is shorter. With a line that starts at 0 s it comes with `NO_LEAD`. If the lead is shortened and source samples are muted, `NO_LEAD_SILENCE` can appear too. The lead is reduced before calculating the window start; either warning can result in a window starting at 0. The 0.5 s minimum lead is kept first, then 0.05 s from the end of the earlier sound if there is room. With no sound before the first sound, a shot with a line uses the silence up to the file start with no margin. A `NO_SOUND` shot has no line and gets no such warning, but it keeps the same 0.05 s margin when placing its window.
  - `LEAD_OUT_OF_RANGE`: the requested lead is outside 0.5-1.0 s. If no qualifying line sample remains in the output, the run stops with input error 2. If qualifying source samples lie beyond the 15 s window, reduce the lead or split the shot; if the fade removes the remaining sound and none lie beyond the window, reduce `--fade`.
- File:
  - `STALE_VOCAL` lists `*_vocal.wav` files in `--out` outside the current shot list. The input vocal itself (including a hard link to it) is excluded. They stay in the folder. The warning appears on stderr and in the preview or saved JSON. If the folder scan fails, its message gives the reason.
  - `DECODE_ERRORS`: ffmpeg exited 0 but printed decoding error lines. The lines cannot tell trailing junk bytes (no samples lost) from damaged frames (samples lost), so the run does not stop. The message gives the file name, the number of error lines and up to the first 3. It belongs to the file, not to a shot, so it is in the top-level `warnings` list of `windows.json` and the dry-run JSON (the key is absent when there are none), counts in `warning_count` with the shot warnings, and appears on stderr as `WARN - DECODE_ERRORS: ...`. If samples were lost every later time shifts, so check the file when you see it.
- First sound:
  - `NO_ONSET_FOUND`: `start` is inside continuous sound that began more than `--search` earlier or the extension to its start would overlap another shot's line, so it was cut at `start`.
  - `ONSET_AMBIGUOUS`: the start of the sound crossing `start` was taken as the first sound, so the window opens before `start`, but another sound starts inside the given range `(start, end)`. The message gives where the window opens and when the later sound starts. If the earlier sound is the last word of the previous line, move `start` to the suggested time. That time is the later sound's first sample, rounded down to the microsecond, so it makes that sound the first sound.
  - `ONSET_FAR`: the first sound is more than `--search` after the given start.
  - `NO_SOUND`: no detected sound interval in the line, or the range is shorter than one sample and holds none. The entire `*_vocal.wav` is silent. With `--mix`, `*_mix.wav` keeps the mix audio in the same window.
- Line end and length:
  - `LINE_END_IN_SOUND`: sound continues past the line end for longer than `--search` or into another shot's line, so it was cut at the given end.
  - `TOO_LONG`: at least one sample of the line is past the window end and really cut, while at least one qualifying line sample remains nonzero in the output. The window is capped at 15 s and the lead plus line is longer. Split the shot. If only the `--tail` overflows, the tail is shortened without a warning.
  - `PAST_END`: the supplied shot end exceeds the vocal stem, or the window runs past the decoded vocal or mix and that input is padded with silence. Separate warnings identify the vocal and mix when both are short. Use the reported `duration_s` as `end` to allow for its six-decimal rounding. A window that needs padding still warns. The vocal fade follows the boundary described in "Output example".
- Other shots:
  - `OVERLAP_LINES`: the `[start, end)` ranges of two shots share at least one sample. The message gives the other range (as given). It reports whether the shared source region is silent and shows where nonzero vocal output remains in each shot after cutting and 16-bit fade rounding. It displays times to the millisecond and groups zero runs shorter than one millisecond. If the rest of the other line is muted in this window, those times are in the same warning, based on nonzero source samples in the other line outside this window’s kept range.
  - `OTHER_LINE_IN_WINDOW`: sound of another shot's line (ranges not overlapping) is inside this window and was muted. The times use nonzero source samples in that line outside this window’s kept range, including samples below the detection threshold. A `NO_SOUND` shot has no line and is not counted.
  - Warning interval lists show the first four times and the number omitted.
  - Span times in messages are in ms, start rounded down and end rounded up, so a span of one sample still shows a length.

## Limits

- Running the installation example again overwrites the distributed files in the install directory. Copy any locally edited installed files elsewhere before reinstalling.
- Use an absolute path when setting `LIPSYNC_TEST_TOOL`. Some regression tests change their working directory and cannot find the script by its relative path.

- FFmpeg warnings from a truncated WAV can be missed when decoding exits successfully.
- If a file disappears during the stale vocal scan, earlier results can be lost.
- An input placed in the output folder can be misidentified as a stale vocal or mix.
- The stale vocal test does not cover a hard link to the input.
- A short silent tail joined to a detected line can cause `TOO_LONG` even when all nonzero samples fit.
- If overlap is entirely beyond the source end, `OVERLAP_LINES` can call the empty region silent.
- On file systems without hard-link support, the hard-link regression test errors during setup.
- If a planned vocal file appears after preflight, a dry-run can list it as `STALE_VOCAL`.
- To avoid increasing the integer-second window, up to about 1 ms of available tail can be trimmed; at the 15 s cap, all remaining tail can be cut.
- When damaged audio decodes with errors but a later shot validation fails, `DECODE_ERRORS` may not be displayed.

- The first sound is found by level only; words are not recognised. The amplitude threshold follows ffmpeg silencedetect, computed directly on the samples: a sample frame is silent when the absolute value in every channel is below `32767 x 10^(noise/20)` (truncated to an integer), and a run of such frames at least `--min-silence` long is silence. Stereo silence boundaries can differ from ffmpeg's. Shorter silences are included in detected sound intervals, including at the start of the file. For a shot with a detected line, the final window must contain a sample within both the line and `[keep_from, keep_to)` whose source value is nonzero and meets the threshold in magnitude, and whose value in the same channel stays nonzero after the fade and 16-bit rounding. If the whole line is below the threshold, check the shot times, `--noise` and `--min-silence`. If the fade alone removes the last qualifying sample, reduce `--fade`. Breaths or reverb that meet the threshold count as sound. If a silent pause is shorter than `--min-silence`, reduce `--min-silence`; if reverb or noise fills the pause, try raising `--noise` to -30 or -25.
- When `start` is later than the first word and silence separates them, the first word is missed.
- Seedance can drop about 0.3 s of leading silence and sing slower. Matching that after generation is outside this tool.
- Input is decoded to 16-bit for analysis and cutting. Output wav is pcm_s16le at the sample rate and channel count of the source's first track (24-bit and float input also come out as 16-bit).
- The whole input is kept in memory. For a 5-minute 48 kHz stereo vocal, peak process memory was about 144 MiB, and about 199 MiB with a `--mix` of the same length (measured 2026-11-19).
- Inputs in scope are vocal stems exported from a DAW or a music generator and a hand-written shots JSON with ordinary numbers. Out of scope: JSON numbers with 16 or more significant digits (float conversion can move a boundary one sample either way or collapse a range).
- Shot IDs with unpaired surrogates such as `\ud800` are outside the supported input scope. A dry run can exit 1 or exit 0 with invalid UTF-8. If the report cannot be encoded as UTF-8 during rendering, the tool exits 1 and attempts to clean up the outputs from that run.
- The tool expects mono or conventional stereo vocal stems. FFmpeg can drop audio during decoding with uncommon two-channel layouts such as `FC+LFE`, and this can happen without a warning. Export these vocals as conventional stereo before cutting.
- Keep input links pointed at the same files throughout a run. If a target changes, probing, decoding and the report can refer to different takes.
- On Windows, a PATH directory containing a semicolon can be missed even when quoted. Only `ffmpeg.exe` and `ffprobe.exe` are selected; batch wrappers are not supported.
- A very low threshold such as `--noise -96` can round to a 16-bit sample threshold of zero. Digital silence can then join detected sound intervals, and a fully silent shot can end with input error 2.
- Use standard JSON for shots. The parser may accept `NaN` or `Infinity` in an ID and reject the same value in a time field. Deep nesting can hit a Python parser limit and exit 1 with a traceback. The limit depends on the Python version and runtime settings.
- Run the tests with `tracemalloc` off and `FFREPORT` unset. If tracing is already enabled, the memory test counts earlier allocations and stops the active tracer. Direct FFmpeg calls in the tests can create a log in the working folder when `FFREPORT` is set.
- Not verified by feeding the output to Seedance; only the synthetic audio tests pass.

- Use ordinary output paths without `..`. In unusual `..` paths, preview can miss an existing output; the render then stops with code 1 at that file and removes the files it created. A very long shot ID can also pass preview for a new folder and fail when its WAV file name exceeds the file system limit.
- Outputs stay open from creation until `windows.json` is written and every output is closed. If writing or closing fails, the tool attempts to remove the files created by the run and names any it leaves. On Windows, other programs cannot delete, rename or replace an output while it is open. On Linux and macOS, a file that another process puts at an output path between the final check and the removal can still be removed. With a low open-file limit, a very long shot list can stop with code 1.
- On the main thread, the tool defers signals whose installed Python handlers it can wrap during output creation, WAV setup and close, final output close, and rollback. It calls the original handler at the next point where PCM processing or data writes can be interrupted, or after restoring handlers when the output operation ends. A handler that returns lets the run continue. The usual Ctrl+C handler brings on rollback before completion, preserves completed outputs after a successful final close, and lets an ongoing rollback finish. If another exception is already propagating out of the operation, it takes precedence over exceptions from deferred handlers. Ignored signals, OS-default actions, and signals whose handlers cannot be wrapped follow their existing policies.
- The guarantee covers the default Ctrl+C and simple signal handlers that either raise or return. It does not cover: an original handler that installs another handler while it runs; a signal that arrives while a handler is running (delivery order can change, or delivery can slip past the next interruptible point); two or more deferred handlers that raise (only the first exception survives); an asynchronous exception during handler restoration; or a deferred Ctrl+C delivered right after an output error (the run ends as interrupted instead of printing the error line). On POSIX, wrapping and restoring a handler can reset the system-call restart setting chosen with `signal.siginterrupt`.
- On case-sensitive Windows folders, a differently cased output path may be treated as the same path as an input during preflight.
- Use trusted, self-contained audio exports for `--vocal` and `--mix`. FFmpeg can read local files referenced by a media playlist, and the report records absolute input paths in `vocal` and `mix`; per-shot `vocal_file` and `mix_file` are relative to the report folder.
- Use printable shot IDs. Control characters in an ID can affect line breaks or display in stderr.
- `NO_LEAD_SILENCE` can miss very quiet source samples inside the kept part of the lead when only the fade rounds them to zero.

- For a silent shot, copying rounded `duration_s` to `end` can put the end one sample past EOF and increase an integer-second window by one second, including the mix.
- Extremely small exponent values can become zero when converted to float; a negative `lead` such as `-1e-400` can therefore pass validation.
- `--fade` is the maximum per edge; when both edges fade, each is limited to half the kept region, so a short region can use less than 20 ms by default.
- The EOF warning regression tests do not cover an input strictly between the actual EOF and the rounded-up `duration_s`.
- The tail boundary regression test checks window and WAV length but not the last retained PCM samples at that boundary.

## Languages

The script messages, code comments and `SKILL.md` are in English. A Korean README is in [README.ko.md](README.ko.md). Claude reports in the user's language.

## Tests

```powershell
py -3 -I -B -X utf8 tests\run_tests.py
if ($LASTEXITCODE -eq 0) { py -3 -I -B -X utf8 tests\test_repairs.py }
```

The tests use synthetic audio made with ffmpeg lavfi (sine segments and silence) and sample wav files the test writes itself, and check silence on the output PCM samples. The first suite ends with `RESULT pass=N fail=0`; the regression suite then reports `OK` (exit 0, with any skips shown). Temporary files are removed at the end. See `tests/README.md` in the original source checkout; tests are not included in the five-file installation.

## License

MIT. See [LICENSE](LICENSE).
Instagram: [@gyulbit.music](https://www.instagram.com/gyulbit.music/) · X: [@gyulbit_music](https://x.com/gyulbit_music) · YouTube: [@gyulbit_music](https://www.youtube.com/@gyulbit_music)
