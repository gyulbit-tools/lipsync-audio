# lipsync-audio

A Claude Code skill (plus the script behind it) that cuts per-shot vocal clips, "song windows", from a vocal stem for lip-sync video models such as Seedance and Kling.

[Korean README](README.ko.md)

The rules come from Seedance experiments; other models are not verified.
- Each window opens in silence 0.5-1.0 s before the first sound (default 0.7 s).
- Its length is a whole number of seconds equal to the generation length, from 4 to 15 s.
- Sound outside that shot's lines is muted with a 20 ms fade.

`SKILL.md` is the entry point Claude reads: the order of work and what to do about each warning. This README has the full rules.

## Install

This is a Claude Code skill. Put the folder where Claude Code looks for skills:

```powershell
# for all projects (user level)
Copy-Item -Recurse .\lipsync-audio "$env:USERPROFILE\.claude\skills\lipsync-audio"
# or for one project
Copy-Item -Recurse .\lipsync-audio "<project>\.claude\skills\lipsync-audio"
```

Then give Claude Code a vocal stem and the rough times of the lines per shot, and ask something like "cut lip-sync audio for these shots". You can also run the script directly; see below. The `tests` folder is optional at runtime.

## Requirements

- Python 3.7 or later, standard library only (tested with Python 3.14). On Windows a bare `python` may be the Microsoft Store stub; `py -3` is the python.org launcher.
- `ffmpeg` and `ffprobe` on PATH (tested with ffmpeg 9.0.1).
- Any OS that runs those. The examples are PowerShell; the script itself does not depend on it.

## Usage

```powershell
py -3 -I -B -X utf8 scripts\lipsync_audio.py --vocal "Lead Vocal.wav" --shots shots.json --out out [--mix "mix.wav"] [--dry-run]
```

`-I` keeps the work folder and `PYTHON*` variables out of the import path, `-B` writes no `__pycache__`, and `-X utf8` keeps non-ASCII output readable on PowerShell 5.1.

Main options: `--lead 0.7` (seconds before the first sound), `--noise -35` (silence threshold in dB), `--min-silence 0.2` (shortest silence), `--search 1.0` (the most a line boundary may move, to the edge of the sound crossing it), `--tail 0.1` (kept after the line end), `--pre-keep 0.05` (kept before the first sound), `--fade 0.02` (0 is an instant mute). `--tail` and `--pre-keep` stop where other sound starts or ends. When seconds are turned into samples, limits are never exceeded: `--search` (a maximum distance) rounds down and `--min-silence` (a minimum length) rounds up.

`--dry-run` prints the computed JSON and writes no files. With `--out` also given, a dry-run still checks the output paths.

Exit codes:
- 0: success, also with warnings.
- 2: input error. A time that is not a number or cannot become a finite float (JSON `true`, `false` and quoted strings are refused too); a negative `lead`; a shot with a detected line but no qualifying line sample that remains nonzero in the final vocal window (capped at 15 s, checked before any files are written and in a dry-run); shot ids that collide after file-name conversion (ignoring case); an output path that would overwrite an input file, or two output paths that are the same file (hard links count in both cases); a `start` after the end of the decoded audio; an audio file that ffmpeg or ffprobe cannot read or that makes it exit non-zero (`--mix` too, also in a dry-run). When ffmpeg exits 0 but prints decoding error lines, the run goes on with a `DECODE_ERRORS` warning (see "Warning codes").
- 1: an output file could not be written.

## Input example (shots.json)

```json
{"shots": [
  {"id": "v1", "start": 20.1, "end": 27.9},
  {"id": "c1", "start": 62.1, "end": 70.0, "lead": 0.8}
]}
```

`start` and `end` are the rough times (seconds) of the lines sung in that shot. Give `lead` only to change it for one shot.

The shot id becomes part of the output file names. ASCII letters, digits, `_`, `-` and Hangul syllables are kept; every other character becomes `_` (the `id` in `windows.json` keeps the original text). Ids that become the same file name ignoring case are refused.

## Time is the decoded sample

- Only the first audio track of a file is used. ffmpeg decodes it once to 16-bit samples kept in memory, and the analysis (finding sound), the window plan, the warnings and the cutting all use those sample numbers.
- The track is decoded at the sample rate and channel count ffprobe reports for it. Time is "sample number / sample rate". A given time t is the first sample at or after t. Example: at 48 kHz, `start` 20.1 is sample 964800 and `end` 27.9 is the range up to (not including) sample 1339200.
- This time can differ from the playback time of a player or editor. For files whose samples run without gaps from the start, such as wav, they are the same.
  - Timestamp gaps: a gap does not count as time. Samples are placed back to back, so after a gap the time is earlier than playback time by the gap.
  - A first timestamp that is not 0: the first sample is 0 s, so times differ by the start delay.
  - Compressed files such as mp3 and aac: the reference is the samples after ffmpeg drops the encoder delay. An editor that treats the delay differently differs by that much.
  - A sample rate change inside the track: ffmpeg resamples to the fixed rate, so the duration matches, but the changed part is resampled rather than original samples. A channel count change is remixed to the fixed count too.
  - No track duration, or one that differs from the container: the file length is the decoded sample count (`duration_s`).

## How a line is chosen

- The sound inside `[start, end)` is the shot's line.
- A block of sound that crosses a boundary (`start` or `end`) joins the line only when its edge is within `--search` of the boundary and not inside another shot's `[start, end)`. Otherwise it is cut at the given time.
- Sound that ended before `start` and sound that starts after `end` are outside the line and muted.
- Inside continuous sound, level alone cannot tell two lines apart, so the given time is the cut. When one shot's `end` equals the next shot's `start`, they split at the same sample, and the two shots neither share nor skip a sample. When there is silence between lines, giving `start` and `end` inside that silence is the most accurate.

## Output example

`out/v1_vocal.wav` (muted outside the line, exactly `length_s` seconds), `out/v1_mix.wav` (with `--mix`: the same time span, nothing muted), `out/windows.json` (with `sample_rate`, `channels` and `duration_s` at the top).

One shot from a `--dry-run` on a real 48 kHz stereo lead vocal stem:

```json
{"id": "v1", "given_start": 20.1, "given_end": 27.9, "first_sound": 20.107771, "line_end": 27.9,
 "window_start": 19.407771, "window_end": 28.407771, "length_s": 9, "lead_s": 0.7,
 "lead_silent_in_source": false, "keep_from": 20.057771, "keep_to": 27.9,
 "samples": {"given_start": 964800, "given_end": 1339200, "first_sound": 965173, "line_end": 1339200,
             "window_start": 931573, "window_end": 1363573, "keep_from": 962773, "keep_to": 1339200},
 "warnings": [
   {"code": "LINE_END_IN_SOUND", "message": "sound continues past 27.90s (to 40.71s, more than 1.0s); cutting at 27.90s"},
   {"code": "NO_LEAD_SILENCE", "message": "only 0.24s of silence before the word (need >= 0.5s); kept lead 0.70s and muted the sound in the lead region"}]}
```

The sample numbers in `samples` are authoritative. End values (`line_end`, `window_end`, `keep_to`, `given_end`) are the first sample after the span. Second values are "sample number / `sample_rate`" with 6 decimals, for reading, and `round(seconds x sample_rate)` gives the sample number back. The exception is `given_start` and `given_end`: their seconds are the values from the shots JSON rounded to 6 decimals (20.1 above is sample 964800, the first sample at or after the given time), so `round(seconds x sample_rate)` can differ from the sample number; read it from `samples`.

`keep_from` to `keep_to` is the audible part. Cutting and warnings use the same sample numbers, so every sample outside it is 0 (with `--fade 0` too, from the boundary sample on). The fade lies inside the audible part (no fade on a side that touches the window edge). A `NO_SOUND` shot has `keep_from` equal to `keep_to`, so its whole output is 0 (also sound below the threshold). The `--mix` window starts at the first mix sample at or after the time of the vocal window's first sample, and is `length_s` seconds at the mix's own sample rate and channel count.

## Warning codes

- Lead (only for shots with a line; a `NO_SOUND` shot gets none of these):
  - `NO_LEAD`: the line starts at 0 s.
  - `LEAD_SHORT`: the requested lead is longer than the audio before the first sound, so the window would have to open before the file start, and it cannot be shortened to fit a silence either. This covers a first sound earlier than 0.5 s or a requested lead under 0.5 s. The window opens at 0 s; the message gives the real lead.
  - `NO_LEAD_SILENCE`: there was real sound in the lead region and it was muted; the message gives the final `lead_s`.
  - `LEAD_SHORTENED`: when there is an earlier sound, 0.05 s is kept from its end, and the usable silence was shorter than the requested lead, so the real lead is shorter. With a line that starts at 0 s it comes with `NO_LEAD`. Unlike `LEAD_SHORT`, the window does not run past the file start. The 0.5 s minimum lead is kept first, then 0.05 s from the end of the earlier sound if there is room. With no sound before the first sound, a shot with a line uses the silence up to the file start with no margin. A `NO_SOUND` shot has no line and gets no such warning, but it keeps the same 0.05 s margin when placing its window.
  - `LEAD_OUT_OF_RANGE`: the requested lead is outside 0.5-1.0 s. If no qualifying line sample remains in the output, the run stops with input error 2. If qualifying source samples lie beyond the 15 s window, reduce the lead or split the shot; if the fade removes the remaining sound and none lie beyond the window, reduce `--fade`.
- File:
  - `DECODE_ERRORS`: ffmpeg exited 0 but printed decoding error lines. The lines cannot tell trailing junk bytes (no samples lost) from damaged frames (samples lost), so the run does not stop. The message gives the file name, the number of error lines and up to the first 3. It belongs to the file, not to a shot, so it is in the top-level `warnings` list of `windows.json` and the dry-run JSON (the key is absent when there are none), counts in `warning_count` with the shot warnings, and appears on stderr as `WARN - DECODE_ERRORS: ...`. If samples were lost every later time shifts, so check the file when you see it.
- First sound:
  - `NO_ONSET_FOUND`: `start` is inside continuous sound that began more than `--search` earlier or inside another shot's line, so it was cut at `start`.
  - `ONSET_AMBIGUOUS`: the start of the sound crossing `start` was taken as the first sound, so the window opens before `start`, but another sound starts inside the given range `(start, end)`. The message gives where the window opens and when the later sound starts. If the earlier sound is the last word of the previous line, move `start` to the suggested time. That time is the later sound's first sample, rounded down to the microsecond, so it makes that sound the first sound.
  - `ONSET_FAR`: the first sound is more than `--search` after the given start.
  - `NO_SOUND`: no detected sound interval in the line, or the range is shorter than one sample and holds none. The output is all silence.
- Line end and length:
  - `LINE_END_IN_SOUND`: sound continues past the line end for longer than `--search` or into another shot's line, so it was cut at the given end.
  - `TOO_LONG`: at least one sample of the line is past the window end and really cut, while at least one qualifying line sample remains nonzero in the output. The window is capped at 15 s and the lead plus line is longer. Split the shot. If only the `--tail` overflows, the tail is shortened without a warning.
  - `PAST_END`: the window runs past the end of the decoded audio and is padded with silence.
- Other shots:
  - `OVERLAP_LINES`: the `[start, end)` ranges of two shots share at least one sample. Sound in the shared part is not muted, but it may not be heard if the window ends at 15 s or the shot is `NO_SOUND`. The message gives the other range (as given) and the times where sound in the shared part is really audible in this shot and in the other one, or says there is no sound there. If the rest of the other line is muted in this window, those times are in the same warning.
  - `OTHER_LINE_IN_WINDOW`: sound of another shot's line (ranges not overlapping) is inside this window and was muted. The times are those of the muted sound itself (the silence between lines is left out). A `NO_SOUND` shot has no line and is not counted.
  - Span times in messages are in ms, start rounded down and end rounded up, so a span of one sample still shows a length.

## Limits

- The first sound is found by level only; words are not recognised. The threshold has the meaning of ffmpeg silencedetect, computed directly on the samples: a sample frame is silent when the absolute value in every channel is below `32767 x 10^(noise/20)` (truncated to an integer), and a run of such frames at least `--min-silence` long is silence. Shorter silences are included in detected sound intervals, including at the start of the file. The final window must contain a sample within both the line and `[keep_from, keep_to)` whose source value is nonzero and meets the threshold in magnitude, and whose value in the same channel stays nonzero after the fade and 16-bit rounding. If the whole line is below the threshold, check the shot times, `--noise` and `--min-silence`. If the fade alone removes the last qualifying sample, reduce `--fade`. Breaths or reverb that meet the threshold count as sound. Lead vocal stems often have short or no silences between lines, so you can try raising `--noise` to -30 or -25.
- The line end follows "How a line is chosen". When a line runs straight into the next one it is cut at the given `end`. When `start` is given later than the first word and there is silence between them, the first word is missed.
- Seedance can drop about 0.3 s of leading silence and sing slower. Matching that after generation is outside this tool.
- Input is decoded to 16-bit for analysis and cutting. Output wav is pcm_s16le at the sample rate and channel count of the source's first track (24-bit and float input also come out as 16-bit).
- The whole input is kept in memory. For a 5-minute 48 kHz stereo vocal, peak process memory was about 144 MiB, and about 199 MiB with a `--mix` of the same length (measured 2026-11-19).
- Inputs in scope are vocal stems exported from a DAW or a music generator and a hand-written shots JSON with ordinary numbers. Out of scope: JSON numbers with 17 or more significant digits (read as float, they can move one sample earlier); sample-exact audible spans in `OVERLAP_LINES` when individual shared samples round to zero in a fade (the final vocal window of each shot still gets checked); shot ids with unpaired surrogates such as `\ud800` (exit 1 in the dry-run output); JSON nested more than 200,000 levels deep.
- Not verified by feeding the output to Seedance; only the synthetic audio tests pass.

## Languages

The script messages, code comments and `SKILL.md` are in English. A Korean README is in [README.ko.md](README.ko.md). Claude reports in the user's language.

## Tests

```powershell
py -3 -I -B -X utf8 tests\run_tests.py
```

The tests use synthetic audio made with ffmpeg lavfi (sine segments and silence) and sample wav files the test writes itself, and check silence on the output PCM samples. The last line is `RESULT pass=N fail=0` (exit 0). Temporary files are removed at the end. See [tests/README.md](tests/README.md).

## License

MIT. See [LICENSE](LICENSE).
