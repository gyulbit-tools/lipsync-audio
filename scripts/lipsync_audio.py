#!/usr/bin/env python3
"""Lip-sync audio windows (rules from Seedance experiments; other models unverified).

Cuts per-shot vocal windows for lip-sync models (Seedance, Kling, ...), following this song-window rule:
- request 0.7 s of lead before the first detected sound by default; actual lead can be shorter,
  and the kept pre-sound margin can contain quiet audio,
- window length is an integer number of seconds equal to the generation length (4-15 s),
- samples outside [keep_from, keep_to) are muted, with a 20 ms fade at the kept edges.

The line of a shot is the sound inside its given [start, end). A boundary may move outward only to the
edge of the same continuous sound that crosses it, at most --search away, and never into another shot's
given range. Sound that ended before start or starts after end is outside the line. Use --search 0 to
keep a given boundary inside continuous sound.

Time is the decoded sample number divided by the sample rate. The first audio track is decoded once, by
one ffmpeg call, to 16-bit samples at the track's sample rate and channel count, and kept in memory. The
sound analysis, the plan, the warnings and vocal render use vocal sample numbers. JSON samples and
the top-level sample_rate refer to the vocal. For a mix, its start frame is ceil(window_start *
mix_rate / vocal_rate); do not apply vocal sample numbers directly to the mix. A given time t means
the first sample at or after t.

Standard library + ffmpeg/ffprobe on PATH only.
"""
import argparse
import array
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import wave
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
from fractions import Fraction

MIN_LEN = 4
MAX_LEN = 15
DURATION_DECIMALS = 6
LEAD_MIN = 0.5
LEAD_MAX = 1.0
LEAD_MARGIN = 0.05  # gap kept between the window start and the end of the previous sound (none when there is no previous sound, except for a NO_SOUND shot, which keeps it), when there is room
TAIL_TRIM = 0.001   # the --tail may be cut by up to this much to keep the window one second shorter
# silencedetect stores 10^(dB/20) * INT16_MAX in an int16 (truncated) and calls a sample silent when it is
# strictly between -noise and noise; this uses that amplitude threshold per frame.
FULL_SCALE = 32767
BLOCK = 4096        # frames per block in the sound scan
# The first audio track only; probe_format reads the same track.
AUDIO_MAP = ["-map", "0:a:0"]

if os.name == "nt":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                      wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _INVALID_HANDLE = ctypes.c_void_p(-1).value
    _GENERIC_WRITE, _DELETE = 0x40000000, 0x00010000
    _FILE_SHARE_READ, _FILE_SHARE_WRITE = 0x1, 0x2
    _CREATE_NEW, _FILE_ATTRIBUTE_NORMAL, _FILE_DISPOSITION_INFO = 1, 0x80, 4


class InputError(Exception):
    pass


def find_tool(name):
    if os.name == "nt":
        path = None
        for directory in os.environ.get("PATH", "").split(os.pathsep):
            if len(directory) >= 2 and directory[0] == directory[-1] == '"':
                directory = directory[1:-1]
            if not directory:
                continue
            # Batch files can be interpreted by cmd.exe even with shell=False.
            candidate = os.path.join(os.path.abspath(directory), name + ".exe")
            if os.path.isfile(candidate):
                path = candidate
            if path:
                break
    else:
        path = shutil.which(name)
    if not path:
        raise InputError(f"{name} not found on PATH")
    return path


def run(cmd):
    """Run a command; return (stdout bytes, stderr text). A non-zero exit raises RuntimeError."""
    env = os.environ.copy()
    env.pop("FFREPORT", None)
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    err = proc.stderr.decode("utf-8", errors="replace")
    if proc.returncode != 0:
        lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
        raise RuntimeError(f"{os.path.basename(cmd[0])} failed ({proc.returncode}): "
                           f"{lines[-1][:300] if lines else 'no message'}")
    return proc.stdout, err


def probe_format(ffprobe, path):
    """Sample rate and channel count of the first audio track (its first frames)."""
    out, _ = run([ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=sample_rate,channels",
                  "-of", "default=noprint_wrappers=1", os.path.realpath(path)])
    info = dict(ln.split("=", 1) for ln in out.decode("utf-8", "replace").splitlines() if "=" in ln)
    try:
        rate, channels = int(info["sample_rate"]), int(info["channels"])
    except (KeyError, ValueError):
        raise InputError(f"cannot read the sample rate and channels of {path}")
    if rate <= 0 or channels <= 0:
        raise InputError(f"cannot read the sample rate and channels of {path}")
    return rate, channels


def decode(ffmpeg, path, rate, channels):
    """All samples of the first audio track as interleaved 16-bit integers. ffmpeg resamples and remixes to
    the fixed rate and channel count. A format change can alter the decoded sample count. Timestamps
    are not used: sample N is time N / rate. Returns (samples, decoding error lines)."""
    raw, err = run([ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-v", "error", "-i", os.path.realpath(path)] + AUDIO_MAP +
                   ["-ac", str(channels), "-ar", str(rate), "-f", "s16le", "-c:a", "pcm_s16le", "-"])
    # With -v error every stderr line is a decoding error. ffmpeg can print one and still exit 0, either
    # after it dropped the samples of damaged frames (every later time shifts) or after it only skipped
    # trailing junk (nothing is lost, e.g. an MP3 with junk bytes at the end). The lines cannot tell the two
    # apart, so the caller reports them as a warning and does not stop.
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    pcm = array.array("h")
    pcm.frombytes(raw[:len(raw) - len(raw) % (2 * channels)])
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm, lines


def decode_warning(name, path, lines):
    """The DECODE_ERRORS warning for the stderr lines of one decode, or None."""
    if not lines:
        return None
    shown = "; ".join(ln[:200] for ln in lines[:3])
    more = f" (+{len(lines) - 3} more)" if len(lines) > 3 else ""
    return {"code": "DECODE_ERRORS",
            "message": f"ffmpeg reported {len(lines)} decoding error line(s) for the {name} {os.path.basename(path)}: "
                       f"{shown}{more}. Samples may be missing, which would shift every later time; "
                       f"check the file (re-export it if the times are off)"}


def at_sample(t, rate):
    """First sample at or after time t, exact for the decimal t was written as."""
    return math.ceil(Fraction(repr(t)) * rate)


def n_samples(d, rate):
    """Number of samples nearest to duration d."""
    return round(Fraction(repr(d)) * rate)


def max_samples(d, rate):
    """Longest whole number of samples that does not exceed duration d (for a maximum such as --search)."""
    return math.floor(Fraction(repr(d)) * rate)


def min_samples(d, rate):
    """Shortest whole number of samples that is not shorter than duration d (for a minimum such as
    --min-silence)."""
    return math.ceil(Fraction(repr(d)) * rate)


def _loud(seg, thr):
    return bool(seg) and (max(seg) >= thr or min(seg) <= -thr)


def _edge_loud(blk, thr, last):
    """Index of the first (or last) sample of blk with |x| >= thr; blk has one. Stepping is faster here than
    halving with max/min, because in a vocal the edge sample is usually near the block edge."""
    order = range(len(blk) - 1, -1, -1) if last else range(len(blk))
    return next(k for k in order if blk[k] >= thr or blk[k] <= -thr)


def _noise_threshold(noise_db):
    return math.floor(FULL_SCALE * 10 ** (max(-400.0, min(noise_db, 400.0)) / 20))


def find_sounds(pcm, channels, rate, noise_db, min_silence):
    """Sound intervals [a, b) in frames: a frame is silent when every channel's
    sample is below the threshold (see FULL_SCALE), a silence is a run of at least min_silence of silent
    frames, and sound is everything else (so a silent run shorter than min_silence is part of the sound)."""
    return _sound_intervals(pcm, channels, _noise_threshold(noise_db),
                            max(1, min_samples(min_silence, rate)))


def _sound_intervals(pcm, channels, thr, need):
    total = len(pcm) // channels
    # A silent run inside one block is shorter than the block, so a block of at most `need` frames can only
    # hold silences that reach its edges; the loud blocks' first and last loud frames find them all.
    step = max(1, min(BLOCK, need)) * channels
    silences = []
    prev = -1  # last loud frame so far
    for base in range(0, total * channels, step):
        blk = pcm[base:base + step]
        if not _loud(blk, thr):
            continue
        first = (base + _edge_loud(blk, thr, False)) // channels
        last = (base + _edge_loud(blk, thr, True)) // channels
        if first - (prev + 1) >= need:
            silences.append((prev + 1, first))
        prev = last
    if total - (prev + 1) >= need:
        silences.append((prev + 1, total))
    sounds = []
    t = 0
    for a, b in silences:
        if a > t:
            sounds.append((t, a))
        t = b
    if total > t:
        sounds.append((t, total))
    return sounds


def pcm_sound_parts(pcm, channels, origin, lo, hi, min_gap):
    """Report spans of nonzero PCM using source frame numbers; group gaps under a display millisecond."""
    segment = pcm[(lo - origin) * channels:(hi - origin) * channels]
    if not any(segment):
        return []
    first = _edge_loud(segment, 1, False) // channels
    end = _edge_loud(segment, 1, True) // channels + 1
    spans = _sound_intervals(segment[first * channels:end * channels], channels, 1, min_gap)
    return [(lo + first + a, lo + first + b) for a, b in spans]


def span(a, b, rate):
    """[a, b) in ms, start rounded down and end rounded up, so a part of one sample still shows a length."""
    return f"{(a * 1000 // rate) / 1000:.3f}-{(-(-b * 1000 // rate)) / 1000:.3f}s"


def fmt_parts(parts, rate, limit=4):
    if not parts:
        return "none"
    text = ", ".join(span(a, b, rate) for a, b in parts[:limit])
    return text + (f" (+{len(parts) - limit} more)" if len(parts) > limit else "")


def starts_in(sounds, x, y):
    """Start frames of the sounds that begin strictly inside (x, y)."""
    return [a for a, _ in sounds if x < a < y]


def safe_id(raw):
    # File-name part of a shot id: ASCII letters, digits, "_", "-" and Hangul syllables (U+AC00-U+D7A3) are
    # kept; every other character, including other non-ASCII scripts and the middle dot, becomes "_".
    # The report keeps the string form of the shot ID before file-name conversion.
    text = str(raw).replace("·", "_")
    text = re.sub(r"[^0-9A-Za-z_\-가-힣]", "_", text)
    return text or "shot"


def finite_number(value, what):
    # A JSON boolean or string is not a time: float() would turn true into 1.0 and "3" into 3.0.
    # float() fails with TypeError (not a number), ValueError (bad text) or OverflowError (int too large).
    if isinstance(value, (bool, str)):
        raise InputError(f"{what} must be a finite number (got {str(value)[:40]!r})")
    try:
        x = float(value)
    except (TypeError, ValueError, OverflowError):
        raise InputError(f"{what} must be a finite number (got {str(value)[:40]!r})")
    if not math.isfinite(x):
        raise InputError(f"{what} must be a finite number (got {value!r})")
    return x


def load_shots(path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise InputError(f"duplicate JSON key: {key!r}")
            result[key] = value
        return result

    try:
        with open(path, "rb") as f:
            data = json.load(f, object_pairs_hook=unique_keys)
    except (OSError, ValueError) as exc:
        raise InputError(f"cannot read shots JSON: {exc}")
    shots = data.get("shots") if isinstance(data, dict) else data
    if not isinstance(shots, list) or not shots:
        raise InputError("shots JSON must be a non-empty list or {\"shots\": [...]}")
    seen = {}
    result = []
    for i, shot in enumerate(shots):
        if not isinstance(shot, dict):
            raise InputError(f"shot #{i} is not an object")
        sid = shot.get("id", f"shot{i + 1:02d}")
        if "start" not in shot or "end" not in shot:
            raise InputError(f"shot {sid}: start and end (seconds) are required numbers")
        start = finite_number(shot["start"], f"shot {sid}: start")
        end = finite_number(shot["end"], f"shot {sid}: end")
        if start < 0 or end <= start:
            raise InputError(f"shot {sid}: need 0 <= start < end (got {start}, {end})")
        fid = safe_id(sid)
        # Windows file names ignore case: "A" and "a" would write the same file.
        if fid.casefold() in seen:
            previous = seen[fid.casefold()]
            if str(previous).casefold() == str(sid).casefold():
                raise InputError(f"duplicate shot id {sid} (file names ignore case)")
            raise InputError(f"shot ids {previous!r} and {sid!r} collide at file name {fid}_vocal.wav")
        seen[fid.casefold()] = sid
        lead = shot.get("lead")
        if "lead" in shot:
            lead = finite_number(lead, f"shot {sid}: lead")
            if lead < 0:
                raise InputError(f"shot {sid}: lead must be >= 0 (got {lead})")
        result.append({"id": str(sid), "file_id": fid, "start": start, "end": end, "lead": lead})
    return result


def warn(warnings, code, message):
    warnings.append({"code": code, "message": message})


def covering_shots(others, x, y):
    """Other shots whose given range shares a frame with [x, y)."""
    return [o for o in others if o["E"] > o["S"] and o["S"] < y and o["E"] > x]


def plan_shot(shot, sounds, source, channels, total, rate, cfg, others=()):
    """Plan one window in frames. Decisions come first (first sound, line end, lead, length, audible part);
    the warnings are then written from those final frame numbers, so a warning describes the rendered
    window."""
    w = []
    S, E = shot["S"], shot["E"]
    search = cfg["search"]
    sec = lambda i: i / rate  # noqa: E731
    if shot["lead"] is not None:
        lead_sec, lead_req = shot["lead"], shot["lead_n"]
    else:
        lead_sec, lead_req = cfg["lead_sec"], cfg["lead"]

    # 1. first sound of the line (onset). Sound that ended before start belongs to an earlier line.
    if S > total:
        raise InputError(f"shot {shot['id']}: start {shot['start']} is past the end of the stem ({sec(total):.2f}s)")
    no_sound = False
    ambiguous = None
    cross = next(((a, b) for a, b in sounds if a <= S < b), None) if E > S else None
    if E <= S:
        onset = S
        no_sound = True
        warn(w, "NO_SOUND", f"the range {shot['start']}-{shot['end']}s holds no sample at {rate} Hz")
    elif cross and cross[0] == S:
        onset = S
    elif cross:
        cs, ce = cross
        owners = covering_shots(others, cs, S)
        if S - cs <= search and not owners:
            onset = cs
            # Another sound that starts inside the given range may be the real first word.
            later = starts_in(sounds, S, E)
            if later:
                ambiguous = (cs, ce, later[0])
        else:
            onset = S
            why = (f"extension overlaps shot {owners[0]['id']}'s line" if owners
                   else f"more than {cfg['search_sec']}s before; sustained note or previous line")
            warn(w, "NO_ONSET_FOUND",
                 f"the line begins inside sound that started at {sec(cs):.2f}s ({why}); cutting at {sec(S):.2f}s")
    else:
        nxt = starts_in(sounds, S, E)
        if nxt:
            onset = nxt[0]
            if onset - S > search:
                warn(w, "ONSET_FAR",
                     f"first sound at {sec(onset):.2f}s is more than {cfg['search_sec']}s after the given start")
        else:
            onset = S
            no_sound = True
            warn(w, "NO_SOUND", f"no vocal sound found between {shot['start']}s and {shot['end']}s")

    # 2. end of the line (first frame after it). Sound after end belongs to the line only if it is the same
    #    sound crossing end, ends within search, and is not in another shot's range; otherwise cut at end.
    if no_sound:
        line_end = max(E, S)
    else:
        cross_end = next(((a, b) for a, b in sounds if a < E < b), None)
        if cross_end:
            ce = cross_end[1]
            owners = covering_shots(others, E, ce)
            if ce - E <= search and not owners:
                line_end = ce
            else:
                line_end = E
                why = (f"extension overlaps shot {owners[0]['id']}'s line" if owners else f"more than {cfg['search_sec']}s")
                warn(w, "LINE_END_IN_SOUND",
                     f"sound continues past {sec(E):.2f}s (to {sec(ce):.2f}s, {why}); cutting at {sec(E):.2f}s")
        else:
            inside = [b for a, b in sounds if a < E and b > onset]
            line_end = inside[-1] if inside else E
        line_end = max(line_end, onset)

    # 3. lead: open in silence before the onset (LEAD_MARGIN from the silence edge when there is room).
    #    For placement, available silence starts at the end of the last detected sound, so it is 0
    #    inside a detected interval. With no detected sound before the onset of a shot that has a line the
    #    silence runs from the file start, which has no sound to keep a margin from. A NO_SOUND shot has no
    #    line, so it keeps the margin (its window stays as it was before that rule).
    prev_ends = [min(b, onset) for a, b in sounds if a < onset]
    prev_sound_end = max(prev_ends, default=0)
    available = onset - prev_sound_end
    margin, lead_min = (cfg["margin"] if prev_ends or no_sound else 0), cfg["lead_min"]
    if onset == 0:
        lead = 0
    elif lead_req <= available - margin:
        lead = lead_req
    elif available >= lead_min and lead_req >= lead_min:
        lead = max(lead_min, min(lead_req, available - margin))
    else:
        lead = lead_req
    clamped = lead > onset  # the window would open before the start of the file
    window_start = max(0, onset - lead)
    lead_n = onset - window_start
    lead_silent = not any(source[window_start * channels:onset * channels])

    # 4. length: integer seconds, 4-15. Only tail before the next sound or EOF can extend the window.
    tail_end = line_end
    if not no_sound:
        next_sound = next((max(a, line_end) for a, b in sounds if b > line_end), total)
        tail_end = min(line_end + cfg["tail"], next_sound)
    need = (line_end - window_start) + max(0, tail_end - line_end - cfg["trim"])
    length = min(max(MIN_LEN, -(-need // rate)), MAX_LEN)
    window_end = window_start + length * rate

    # 5. audible part [keep_from, keep_to): the line plus pre_keep/tail margins, but the margins stop where
    #    sound outside the line begins (the previous or next line, or the rest of a sound cut at start/end).
    #    A NO_SOUND shot has no line: nothing is audible, also sound below the --noise threshold.
    if no_sound:
        keep_from = keep_to = window_start
    else:
        prev_outside_end = max((min(b, onset) for a, b in sounds if a < onset), default=window_start)
        keep_from = max(window_start, onset - cfg["pre_keep"], prev_outside_end)
        keep_to = max(min(window_end, tail_end), keep_from)

    # 6. warnings that describe the final window. A shot without sound has no line, so no lead or length
    #    warning.
    if not no_sound:
        if not (LEAD_MIN <= lead_sec <= LEAD_MAX):
            warn(w, "LEAD_OUT_OF_RANGE", f"requested lead {lead_sec:.2f}s is outside 0.5-1.0s")
        if onset == 0:
            warn(w, "NO_LEAD", "line starts at 0s; there is no audio before the first word")
        if not lead_silent and any(source[window_start * channels:keep_from * channels]):
            warn(w, "NO_LEAD_SILENCE", f"kept lead {sec(lead_n):.2f}s and muted source sound in the lead region")
        if not clamped and lead_n < lead_req:
            warn(w, "LEAD_SHORTENED",
                 f"only {sec(available):.2f}s of silence before the word; lead set to {sec(lead_n):.2f}s")
        if clamped and onset > 0:
            warn(w, "LEAD_SHORT", f"only {sec(onset):.2f}s of audio before the word (file start)")
    if ambiguous:
        cs, ce, nx = ambiguous
        # The advice is the later sound's start cut down to the microsecond: its first sample at or after
        # is that sound's first sample (one sample is longer than 1 us), so it becomes the first sound.
        advice = (nx * 1_000_000 // rate) / 1_000_000
        warn(w, "ONSET_AMBIGUOUS",
             f"the sound at {sec(S):.2f}s began at {sec(cs):.2f}s (before the given start) and ends at "
             f"{sec(ce):.2f}s; another sound starts at {sec(nx):.6f}s inside the given range. Using "
             f"{sec(cs):.2f}s, so the window opens at {sec(window_start):.2f}s. If {sec(cs):.2f}-{sec(ce):.2f}s "
             f"is the previous line's last word, set start to {advice:.6f}s")
    if not no_sound and line_end > window_end:
        warn(w, "TOO_LONG", f"line needs {sec(line_end - window_start):.2f}s; window capped at {MAX_LEN}s and the "
                            f"line is cut at {sec(window_end):.2f}s ({line_end - window_end} samples beyond the window). Split this shot")
    # Copying duration_s back into end can round the frame boundary up past EOF.
    if E > total and shot["end"] != round(sec(total), DURATION_DECIMALS):
        warn(w, "PAST_END", f"shot end exceeds the stem end by {E - total} sample(s)")
    if window_end > total:
        warn(w, "PAST_END",
             f"window ends at {sec(window_end):.2f}s, past the stem end {sec(total):.2f}s; padded with silence")
    frames = {"given_start": S, "given_end": E, "first_sound": onset, "line_end": line_end,
              "window_start": window_start, "window_end": window_end, "keep_from": keep_from, "keep_to": keep_to}
    return {
        "id": shot["id"],
        "given_start": round(shot["start"], 6),
        "given_end": round(shot["end"], 6),
        "first_sound": round(sec(onset), 6),
        "line_end": round(sec(line_end), 6),
        "window_start": round(sec(window_start), 6),
        "window_end": round(sec(window_end), 6),
        "length_s": int(length),
        "lead_s": round(sec(lead_n), 6),
        "lead_silent_in_source": lead_silent,
        "keep_from": round(sec(keep_from), 6),
        "keep_to": round(sec(keep_to), 6),
        "samples": frames,
        "warnings": w,
        "_file_id": shot["file_id"],
        "_line": None if no_sound else (onset, line_end),
    }


def muted_parts(r, line, source, channels, min_gap):
    """The other line's nonzero sound inside this window and outside its kept range."""
    f = r["samples"]
    ws, we, kf, kt = f["window_start"], f["window_end"], f["keep_from"], f["keep_to"]
    a, b = max(line[0], ws), min(line[1], we)
    gaps = [(a, min(b, kf)), (max(a, kt), b)] if kt > kf else [(a, b)]
    parts = []
    for x, y in gaps:
        if y > x:
            parts.extend(pcm_sound_parts(source, channels, 0, x, y, min_gap))
    return parts


def shared_output_parts(rendered, channels, shot, shots, index, frames, min_gap, rate):
    """Measure each shared range while this shot's rendered PCM is available."""
    spans = {}
    for j, other in enumerate(shots):
        if j != index:
            lo = max(shot["S"], other["S"], frames["keep_from"])
            hi = min(shot["E"], other["E"], frames["keep_to"])
            if hi > lo:
                parts = pcm_sound_parts(rendered, channels, frames["window_start"], lo, hi, min_gap)
                if parts:
                    spans[j] = fmt_parts(parts, rate)
    return spans


def check_overlaps(results, shots, source, channels, audible, min_gap, rate):
    """Report overlapping input ranges, the rendered sound they share, and other line sound we muted."""
    for i, r in enumerate(results):
        mine = shots[i]
        for j, other in enumerate(shots):
            if i == j:
                continue
            line = results[j]["_line"]
            parts = muted_parts(r, line, source, channels, min_gap) if line else []
            lo, hi = max(mine["S"], other["S"]), min(mine["E"], other["E"])
            if hi > lo:
                msg = f"given line overlaps shot {other['id']} ({other['start']}-{other['end']}s as given); "
                if any(source[lo * channels:hi * channels]):
                    here, there = audible[i].get(j, "none"), audible[j].get(i, "none")
                    msg += (f"sound in the shared part {span(lo, hi, rate)}: audible here: {here}; "
                            f"audible in shot {other['id']}: {there}")
                else:
                    msg += f"no sound in the shared part {span(lo, hi, rate)}"
                if parts:
                    msg += f"; shot {other['id']}'s sound at {fmt_parts(parts, rate)} is muted here"
                warn(r["warnings"], "OVERLAP_LINES", msg)
            elif parts:
                warn(r["warnings"], "OTHER_LINE_IN_WINDOW",
                     f"shot {other['id']}'s line has sound at {fmt_parts(parts, rate)} inside this window; "
                     f"it is muted here")


def path_key(path):
    return os.path.normcase(os.path.realpath(path))


def same_file(a, b):
    """True if a and b are the same file: same resolved name, or (both existing) the same file identity,
    which also catches hard links."""
    if path_key(a) == path_key(b):
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:  # cannot stat one of them; normally the output does not exist yet
        return False


def check_output_paths(opts, shots):
    """Check every planned output before opening any of them for writing."""
    ancestor = os.path.abspath(opts.out)
    while not os.path.lexists(ancestor):
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent
    if not os.path.isdir(ancestor):
        raise InputError(f"output folder or its parent is not a directory: {ancestor}")
    inputs = [opts.vocal, opts.shots] + ([opts.mix] if opts.mix else [])
    outputs = [os.path.join(opts.out, "windows.json")]
    for s in shots:
        outputs.append(os.path.join(opts.out, f"{s['file_id']}_vocal.wav"))
        if opts.mix:
            outputs.append(os.path.join(opts.out, f"{s['file_id']}_mix.wav"))
    output_names = {}
    conflict_advice = "choose a new --out folder or move the existing files yourself"
    for out in outputs:
        try:
            existing = os.lstat(out)
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise InputError(f"cannot inspect output {out}: {exc}")
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            raise InputError(f"output {out} is a symbolic link; {conflict_advice}")
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise InputError(f"output {out} is not a regular file; {conflict_advice}")
        if existing is not None and existing.st_nlink > 1:
            raise InputError(f"output {out} has multiple hard links; {conflict_advice}")
        for inp in inputs:
            if same_file(out, inp):
                raise InputError(f"output {out} would overwrite input {inp}; {conflict_advice}")
        if existing is not None:
            raise InputError(f"output {out} already exists; {conflict_advice}")
        key = path_key(out)
        if key in output_names:
            raise InputError(f"outputs {out} and {output_names[key]} are the same file; choose another --out")
        output_names[key] = out


def warn_stale_vocals(out, warnings, vocal):
    """Scan for vocals after preflight has rejected existing files at planned output paths."""
    stale = []
    try:
        vocal_stat = os.stat(vocal)
        with os.scandir(out) as entries:
            for entry in entries:
                name = os.path.normcase(entry.name)
                # On Windows DirEntry.stat() can omit file identity; os.stat(path) obtains it.
                if name.endswith('_vocal.wav') and entry.is_file() and not os.path.samestat(os.stat(entry.path), vocal_stat):
                    stale.append(entry.name)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        warn(warnings, "STALE_VOCAL", f"could not check for stale vocal files in {out}: {exc}")
        return
    if stale:
        names = ', '.join(repr(name) for name in sorted(stale))
        warn(warnings, "STALE_VOCAL", f"existing vocal files outside the current shot list remain: {names}")


def _render_pcm(pcm, channels, total, start, n, keep, fade):
    """Build the PCM for frames start..start+n (frames past total are 0). With keep=(kf, kt),
    frames outside [kf, kt) are 0, and a linear fade of f frames lies inside it at each edge that is not a
    window edge: frame kf+k gets (k+1)/(f+1), so f=0 is an instant mute."""
    out = array.array("h", bytes(2 * n * channels))
    lo, hi = (start, start + n) if keep is None else keep
    lo, hi = max(lo, start), min(hi, start + n, total)
    if hi > lo:
        out[(lo - start) * channels:(hi - start) * channels] = pcm[lo * channels:hi * channels]
    if keep is not None and hi > lo:
        kf, kt = keep
        kt = min(kt, total)
        edges = ([(kf, 1)] if kf > start else []) + ([(kt - 1, -1)] if kt < start + n else [])
        f = min(fade, (kt - kf) // len(edges)) if edges else 0
        for edge, step in edges:
            for k in range(f):
                frame = edge + step * k
                if lo <= frame < hi:
                    g = (k + 1) / (f + 1)
                    base = (frame - start) * channels
                    for c in range(base, base + channels):
                        out[c] = int(round(out[c] * g))
    return out


def _has_rendered_line(pcm, rendered, channels, total, frames, threshold):
    start, end = frames["window_start"], frames["window_end"]
    lo = max(frames["first_sound"], start)
    hi = min(frames["line_end"], end, total)
    if hi <= lo:
        return False
    source = pcm[lo * channels:hi * channels]
    output = rendered[(lo - start) * channels:(hi - start) * channels]
    # Short silences can join a line, so a surviving sample must also qualify in the source.
    return any(sample != 0 and abs(raw) >= threshold for raw, sample in zip(source, output))


def _stderr(text):
    """Print a diagnostic. A failing stderr must not stop cleanup or change the exit code."""
    try:
        print(text, file=sys.stderr)
    except (OSError, ValueError):
        pass


def _create_new(path, mode, entry, **kwargs):
    """Create a new file exclusively (mode "x" or "xb") and store the open file in entry[1].

    If the file exists but its open file does not reach entry, remove it, or name it on stderr.
    """
    if os.name != "nt":
        try:
            entry[1] = open(path, mode, **kwargs)
        except FileExistsError:
            raise
        except BaseException:
            # open() can fail or be interrupted after it created the file. With no descriptor to check, an
            # unlink here could remove a file that another process put at the path.
            if os.path.lexists(path):
                _stderr(f"WARN: did not remove unverified output: {path}")
            raise
        return
    path = os.fspath(path)
    if "\0" in path:
        raise ValueError("embedded null character in path")
    # Without FILE_SHARE_DELETE, no other program can delete, rename or replace the file while it is open.
    handle = _kernel32.CreateFileW(path, _GENERIC_WRITE | _DELETE, _FILE_SHARE_READ | _FILE_SHARE_WRITE, None,
                                   _CREATE_NEW, _FILE_ATTRIBUTE_NORMAL, None)
    if handle == _INVALID_HANDLE:
        code = ctypes.get_last_error()
        raise OSError(None, ctypes.FormatError(code), path, code)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_NOINHERIT)
    except BaseException:
        try:
            _delete_on_close(handle)
        except OSError:
            _stderr(f"WARN: did not remove unverified output: {path}")
        _kernel32.CloseHandle(handle)
        raise
    # The file object never closes fd (closefd=False). Only this code closes fd, in close_outputs,
    # rollback_outputs or below, so fd and its handle stay this output's until then: another open in this
    # process cannot reuse their numbers while they are used here.
    try:
        entry[2] = fd
        entry[1] = open(fd, mode.replace("x", "w"), closefd=False, **kwargs)
    except BaseException:
        entry[2] = None
        try:
            _delete_on_close(handle)
        except OSError:
            _stderr(f"WARN: did not remove unverified output: {path}")
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _delete_on_close(handle):
    flag = ctypes.c_ubyte(1)  # FILE_DISPOSITION_INFO.DeleteFile
    if not _kernel32.SetFileInformationByHandle(handle, _FILE_DISPOSITION_INFO, ctypes.byref(flag), 1):
        raise ctypes.WinError(ctypes.get_last_error())


@contextmanager
def _defer_output_signals():
    """Defer Python signal handlers during output ownership changes and rollback."""
    if threading.current_thread() is not threading.main_thread():
        yield nullcontext
        return

    previous = {}
    pending = deque()
    interruptible = False

    def handle_signal(signum, frame):
        nonlocal interruptible
        if not interruptible:
            pending.append((signum, frame))
            return
        # A handler that aborts a write must leave rollback protected.
        interruptible = False
        previous[signum](signum, frame)
        interruptible = True

    @contextmanager
    def allow_interrupts():
        nonlocal interruptible
        try:
            while True:
                interruptible = True
                if not pending:
                    break
                interruptible = False
                signum, frame = pending.popleft()
                previous[signum](signum, frame)
            yield
        finally:
            interruptible = False

    def restore(signum, handler):
        if signal.getsignal(signum) is handle_signal:
            signal.signal(signum, handler)

    def deliver_after_restore(preserve_exception=False):
        first_error = None
        while pending:
            signum, frame = pending.popleft()
            try:
                previous[signum](signum, frame)
            except BaseException as exc:
                # Run the remaining handlers, then propagate the first error if no error is already escaping.
                if first_error is None:
                    first_error = exc
        if first_error is not None and not preserve_exception:
            raise first_error

    try:
        with ExitStack() as handlers:
            for signum in range(1, signal.NSIG):
                try:
                    handler = signal.getsignal(signum)
                    if callable(handler):
                        previous[signum] = handler
                        # Arm restoration before installation, which can be interrupted after changing the handler.
                        handlers.callback(restore, signum, handler)
                        signal.signal(signum, handle_signal)
                except (AttributeError, OSError, RuntimeError, ValueError):
                    continue
            yield allow_interrupts
    except BaseException:
        deliver_after_restore(preserve_exception=True)
        raise
    else:
        deliver_after_restore()


def open_output(path, mode, created, **kwargs):
    """Create a new output and keep it open in created until close_outputs or rollback_outputs.

    The open file pins the identity of the output: its file ID cannot be reused while it is open.
    Each entry is [path, open file or None, descriptor this code closes or None]. On Windows that
    descriptor is the output's own, kept from creation; on POSIX close_outputs adds a duplicate.
    """
    entry = [path, None, None]
    created.append(entry)  # before the file exists, so a failure here leaves no file behind
    _create_new(path, mode, entry, **kwargs)
    return entry[1]


def close_outputs(created):
    """Close the outputs of a complete run.

    Until all file objects are closed, a kept descriptor lets rollback_outputs identify every output
    if a close fails. Deferred Python signal handlers run after the descriptors are closed, with the outputs committed.
    """
    for entry in created:
        if entry[2] is None:
            entry[2] = os.dup(entry[1].fileno())
        entry[1].close()
    kept = [entry[2] for entry in created]
    created.clear()  # every output is complete and closed; later failures do not remove them
    _close_descriptors(kept)


def _close_descriptors(fds):
    """Close and remove every descriptor in fds; an interrupt partway still closes the rest, then propagates.

    Each one leaves the list before it is closed, so none is closed twice: its number may already
    belong to another open file.
    """
    try:
        while fds:
            fd = fds.pop()
            try:
                os.close(fd)
            except OSError:
                pass
    finally:
        if fds:
            _close_descriptors(fds)


def _remove(path, fd):
    if os.name == "nt":
        _delete_on_close(msvcrt.get_osfhandle(fd))
    else:
        # Another process can still replace the path between the check in _remove_created and this unlink.
        os.unlink(path)


def _remove_created(path, fd):
    """Remove one output of this run, open as fd; return False when the path no longer names only that file."""
    identity = os.fstat(fd)
    try:
        current = os.lstat(path)
    except FileNotFoundError:
        return True
    if (not identity.st_ino or not stat.S_ISREG(current.st_mode)
            or current.st_nlink != 1 or not os.path.samestat(identity, current)):
        return False
    _remove(path, fd)
    return True


def rollback_outputs(created):
    """Remove the outputs of a failed run, newest first; leave and name any file that cannot be verified."""
    while created:
        path, file, kept = created.pop()
        if file is None:
            continue  # creation failed; _create_new removed or named any file it made
        try:
            if not _remove_created(path, file.fileno() if kept is None else kept):
                _stderr(f"WARN: did not remove changed or unverified output: {path}")
        except (OSError, ValueError) as exc:
            _stderr(f"WARN: could not remove incomplete output {path}: {exc}")
        finally:
            # On Windows the removal completes when the last handle closes.
            try:
                file.close()
            except (OSError, ValueError):
                pass  # unwritten buffer data of a removed file
            if kept is not None:
                try:
                    os.close(kept)
                except OSError:
                    pass


def _allow_open_files(count):
    """Raise the soft open-file limit where outputs held open could exceed it (POSIX)."""
    try:
        import resource
    except ImportError:
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    want = count + 64  # inputs, pipes and standard streams
    if soft == resource.RLIM_INFINITY or soft >= want:
        return
    if hard != resource.RLIM_INFINITY:
        want = min(want, hard)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (OSError, ValueError):
        pass  # opening an output then fails with exit 1 and rollback


def render(dst, pcm, channels, rate, total, start, n, keep=None, fade=0, *, created, allow_interrupts=nullcontext):
    """Write the window as a 16-bit WAV."""
    with allow_interrupts():
        out = _render_pcm(pcm, channels, total, start, n, keep, fade)
    # Exclusive creation protects a file that appears after the output checks.
    file = open_output(dst, "xb", created)
    with wave.open(file, "wb") as wf:
        # Wave_write.close() needs these fields even when unwinding an interrupted write.
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        with allow_interrupts():
            wf.writeframes(out.tobytes())
    with allow_interrupts():
        file.flush()


def main(argv=None):
    p = argparse.ArgumentParser(description="Cut per-shot vocal windows for lip-sync models (Seedance, Kling, ...).")
    p.add_argument("--vocal", required=True, help="vocal stem audio file; use --vocal=-name for a leading hyphen")
    p.add_argument("--shots", required=True, help="shots JSON: [{id?, start, end, lead?}]")
    p.add_argument("--out", help="output folder (required unless --dry-run)")
    p.add_argument("--mix", help="optional full mix; same relative window, not muted; verify channels and BWF alignment")
    p.add_argument("--lead", type=float, default=0.7, help="seconds before first word (0.5-1.0, default 0.7)")
    p.add_argument("--noise", type=float, default=-35.0, help="silence threshold dB (default -35)")
    p.add_argument("--min-silence", type=float, default=0.2, help="min silence length s (default 0.2)")
    p.add_argument("--search", type=float, default=1.0,
                   help="max s a line boundary may move to the edge of the sound crossing it (default 1.0)")
    p.add_argument("--tail", type=float, default=0.1,
                   help="kept after line end s, stops where other sound begins (default 0.1)")
    p.add_argument("--pre-keep", type=float, default=0.05,
                   help="kept before first sound s, stops where other sound ends (default 0.05)")
    p.add_argument("--fade", type=float, default=0.02,
                   help="mute fade s, inside the kept part or source end (default 0.02; 0 = instant mute)")
    p.add_argument("--dry-run", action="store_true", help="compute and print JSON only; write no files (FFREPORT disabled in children)")
    opts = p.parse_args(argv)

    try:
        if opts.out == "":
            raise InputError("--out cannot be empty")
        if not opts.dry_run and opts.out is None:
            raise InputError("--out is required unless --dry-run")
        for name in ("lead", "noise", "min_silence", "search", "tail", "pre_keep", "fade"):
            if not math.isfinite(getattr(opts, name)):
                raise InputError(f"--{name.replace('_', '-')} must be a finite number")
        for name in ("lead", "search", "tail", "pre_keep", "fade"):
            if getattr(opts, name) < 0:
                raise InputError(f"--{name.replace('_', '-')} must be >= 0")
        if opts.min_silence <= 0:
            raise InputError("--min-silence must be > 0")
        for f in [opts.vocal] + ([opts.mix] if opts.mix is not None else []):
            if not os.path.isfile(f):
                raise InputError(f"file not found: {f}")
        ffmpeg, ffprobe = find_tool("ffmpeg"), find_tool("ffprobe")
        shots = load_shots(opts.shots)
        if opts.out:  # also in a dry-run: the same arguments must not pass a dry-run and fail the real run
            check_output_paths(opts, shots)
        try:  # an audio file ffmpeg or ffprobe cannot read is an input error
            rate, channels = probe_format(ffprobe, opts.vocal)
            pcm, vocal_errs = decode(ffmpeg, opts.vocal, rate, channels)
            file_warnings = [x for x in [decode_warning("vocal", opts.vocal, vocal_errs)] if x]
            if channels > 2:
                warn(file_warnings, "CHANNEL_LAYOUT", "vocal has more than two channels; decoding may rearrange or lose channels, and output WAV does not preserve the channel layout; verify the audio")
            if opts.mix:
                mix_rate, mix_channels = probe_format(ffprobe, opts.mix)
                mix_pcm, mix_errs = decode(ffmpeg, opts.mix, mix_rate, mix_channels)
                file_warnings += [x for x in [decode_warning("mix", opts.mix, mix_errs)] if x]
                warn(file_warnings, "CHANNEL_LAYOUT", "mix decoding may rearrange or lose channels, including when the layout changes; output WAV does not preserve the channel layout; verify the audio. Vocal and mix start at their own decoded sample zero; BWF time references are not aligned")
            elif opts.out and any(os.path.isfile(os.path.join(opts.out, s['file_id'] + '_mix.wav')) for s in shots):
                warn(file_warnings, "STALE_MIX", "existing mix files for these shots remain in the output folder; they were not regenerated")
        except (RuntimeError, OSError) as exc:
            raise InputError(f"cannot read the audio: {exc}")
        if opts.out:
            warn_stale_vocals(opts.out, file_warnings, opts.vocal)
        total = len(pcm) // channels
        sounds = find_sounds(pcm, channels, rate, opts.noise, opts.min_silence)
        def lead_samples(value):
            count = n_samples(value, rate)
            return max(count, min_samples(LEAD_MIN, rate)) if LEAD_MIN <= value <= LEAD_MAX else count

        cfg = {"lead_sec": opts.lead, "lead": lead_samples(opts.lead), "search_sec": opts.search,
               "search": max_samples(opts.search, rate), "tail": n_samples(opts.tail, rate),
               "pre_keep": n_samples(opts.pre_keep, rate), "margin": n_samples(LEAD_MARGIN, rate),
               "lead_min": math.ceil(LEAD_MIN * rate), "trim": n_samples(TAIL_TRIM, rate)}
        for s in shots:
            s["S"], s["E"] = at_sample(s["start"], rate), at_sample(s["end"], rate)
            s["lead_n"] = lead_samples(s["lead"]) if s["lead"] is not None else None
        results, audible = [], []
        source = memoryview(pcm)
        min_warning_gap = min_samples(0.001, rate)
        retained_threshold = max(1, _noise_threshold(opts.noise))
        fade = n_samples(opts.fade, rate)
        for i, s in enumerate(shots):
            result = plan_shot(s, sounds, source, channels, total, rate, cfg, shots[:i] + shots[i + 1:])
            audible_in_shot = {}
            if result["_line"] is not None:
                onset, line_end = result["_line"]
                frames = result["samples"]
                keep = (frames["keep_from"], frames["keep_to"])
                rendered = memoryview(_render_pcm(pcm, channels, total, frames["window_start"],
                                                  result["length_s"] * rate, keep, fade))
                if not _has_rendered_line(source, rendered, channels, total, frames, retained_threshold):
                    if not _loud(source[onset * channels:line_end * channels], retained_threshold):
                        advice = ("The line has no nonzero samples at or above the noise threshold. "
                                  "Check the shot times, --noise and --min-silence")
                    elif line_end > frames["window_end"] and _loud(
                            source[frames["window_end"] * channels:line_end * channels], retained_threshold):
                        advice = f"The window is capped at {MAX_LEN}s. Reduce the lead or split the shot"
                    else:
                        advice = "The fade rounds the remaining line sound to zero. Reduce --fade"
                    lead = s["lead"] if s["lead"] is not None else cfg["lead_sec"]
                    raise InputError(f"shot {s['id']}: requested lead {lead}s, first sound {onset / rate:.6f}s; "
                                     f"window {frames['window_start'] / rate:.6f}-{frames['window_end'] / rate:.6f}s "
                                     f"contains no line sound. {advice}")
                audible_in_shot = shared_output_parts(rendered, channels, s, shots, i, frames, min_warning_gap, rate)
                del rendered
            audible.append(audible_in_shot)
            if opts.mix:
                mix_start = -(-result["samples"]["window_start"] * mix_rate // rate)
                if mix_start + result["length_s"] * mix_rate > len(mix_pcm) // mix_channels:
                    warn(result["warnings"], "PAST_END", "window extends past the mix end; mix padded with silence")
            results.append(result)
        check_overlaps(results, shots, source, channels, audible, min_warning_gap, rate)
    except InputError as exc:
        _stderr(f"ERROR: {exc}")
        return 2

    created = []
    output_scope = nullcontext(nullcontext) if opts.dry_run else _defer_output_signals()
    output_error = None
    with output_scope as allow_interrupts:
        try:
            try:
                if not opts.dry_run:
                    with allow_interrupts():
                        os.makedirs(opts.out, exist_ok=True)
                        _allow_open_files(len(results) * (2 if opts.mix else 1) + 1)
                    for r in results:
                        f = r["samples"]
                        vfile = f"{r['_file_id']}_vocal.wav"
                        render(os.path.join(opts.out, vfile), pcm, channels, rate, total, f["window_start"], r["length_s"] * rate,
                               keep=(f["keep_from"], f["keep_to"]), fade=fade, created=created,
                               allow_interrupts=allow_interrupts)
                        r["vocal_file"] = vfile
                        if opts.mix:
                            mfile = f"{r['_file_id']}_mix.wav"
                            mix_start = -(-f["window_start"] * mix_rate // rate)  # first mix sample at or after
                            render(os.path.join(opts.out, mfile), mix_pcm, mix_channels, mix_rate,
                                   len(mix_pcm) // mix_channels, mix_start, r["length_s"] * mix_rate, created=created,
                                   allow_interrupts=allow_interrupts)
                            r["mix_file"] = mfile
                with allow_interrupts():
                    for r in results:
                        for key in ("_file_id", "_line"):
                            r.pop(key, None)

                    report = {
                        "vocal": os.path.realpath(opts.vocal),
                        "mix": os.path.realpath(opts.mix) if opts.mix else None,
                        "sample_rate": rate,
                        "channels": channels,
                        "duration_s": round(total / rate, DURATION_DECIMALS),
                        "settings": {"lead": opts.lead, "noise_db": opts.noise, "min_silence": opts.min_silence,
                                     "search": opts.search, "tail": opts.tail, "pre_keep": opts.pre_keep,
                                     "fade": opts.fade, "dry_run": opts.dry_run},
                        "shots": results,
                        "warning_count": len(file_warnings) + sum(len(r["warnings"]) for r in results),
                    }
                    if file_warnings:  # file-level warnings; the key is absent when there are none
                        report["warnings"] = file_warnings
                    text = json.dumps(report, ensure_ascii=False, indent=2)
                if not opts.dry_run:
                    f = open_output(os.path.join(opts.out, "windows.json"), "x", created, encoding="utf-8", newline="\n")
                    with allow_interrupts():
                        f.write(text + "\n")
                        f.flush()
                    close_outputs(created)
            finally:
                if created:
                    rollback_outputs(created)
        except (OSError, wave.Error, UnicodeError) as exc:
            # This error maps to an exit code. A signal delivered after rollback can still interrupt the run.
            output_error = exc
    if output_error is not None:
        _stderr(f"ERROR: {output_error}")
        return 1
    if opts.dry_run:
        print(text)
    else:
        print(f"wrote {len(results)} shot(s), {report['warning_count']} warning(s) -> {opts.out}")
    for wn in file_warnings:
        _stderr(f"WARN - {wn['code']}: {wn['message']}")
    for r in results:
        for wn in r["warnings"]:
            _stderr(f"WARN {r['id']} {wn['code']}: {wn['message']}")
    return 0


def _drop_failing_stderr():
    """Let the exit code stand when stderr cannot be written.

    A failed write stays in the stderr buffer, and a flush that fails at interpreter exit turns any exit
    code into 120. Nothing can be shown on such a stream, so it is dropped before exit.
    """
    if sys.stderr is None:
        return
    try:
        sys.stderr.flush()
    except (OSError, ValueError):
        sys.stderr = None


if __name__ == "__main__":
    try:
        code = main()
    finally:  # also for argparse usage errors, which exit with 2 from main()
        _drop_failing_stderr()
    sys.exit(code)
