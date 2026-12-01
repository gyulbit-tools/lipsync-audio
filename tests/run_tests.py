#!/usr/bin/env python3
"""Tests for lipsync_audio.py with synthetic audio (sine segments + silence) made by ffmpeg lavfi.

Run: python -I -B tests\\run_tests.py [scripts folder]   -> prints "RESULT pass=N fail=M".
Without an argument it tests ../scripts/lipsync_audio.py next to this folder.
All temporary files are removed at the end.
"""
import array
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
# The tool under test: tests/../scripts/lipsync_audio.py, or the lipsync_audio.py in the folder given as the
# first argument (to compare another copy).
TOOL = os.path.join(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(HERE), "scripts"),
                    "lipsync_audio.py")
SR = 48000

passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        print(f"FAIL {name} {detail}")


def make_audio(path, segments, duration, freq=440, amp=0.5):
    terms = "+".join(f"between(t\\,{a}\\,{b})" for a, b in segments) or "0"
    expr = f"{amp}*sin(2*PI*{freq}*t)*({terms})"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc={expr}:s={SR}:d={duration}", "-c:a", "pcm_s16le", path], check=True)


def write_pcm(path, samples, sr):
    """Write mono 16-bit PCM from a list of sample values."""
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(array.array("h", samples).tobytes())


def write_shots(path, shots):
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"shots": shots}, f)


def write_shots_path(tmp, name, shots):
    path = os.path.join(tmp, name)
    write_shots(path, shots)
    return path


def run_tool(args):
    proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", TOOL] + args,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")


def read_wav(path):
    with wave.open(path, "rb") as w:
        n, ch, sr = w.getnframes(), w.getnchannels(), w.getframerate()
        data = array.array("h", w.readframes(n))
    if ch > 1:
        data = data[::ch]
    return data, sr


def peak(data, sr, a, b):
    seg = data[max(0, int(a * sr)):max(0, int(b * sr))]
    return max((abs(x) for x in seg), default=0)


def codes(shot):
    return {w["code"] for w in shot["warnings"]}


def dry(tmp, audio, shots, extra=()):
    sp = os.path.join(tmp, "shots.json")
    write_shots(sp, shots)
    rc, out, err = run_tool(["--vocal", audio, "--shots", sp, "--dry-run"] + list(extra))
    return rc, (json.loads(out) if rc == 0 else None), err


def cut(tmp, name, audio, shots, extra=()):
    """Render shots into tmp/<name>; return (rc, report or None, stderr, {id: (pcm, sr, window_start)})."""
    sp = os.path.join(tmp, f"{name}.json")
    write_shots(sp, shots)
    out = os.path.join(tmp, name)
    rc, _, err = run_tool(["--vocal", audio, "--shots", sp, "--out", out] + list(extra))
    if rc != 0:
        return rc, None, err, {}
    rep = json.load(open(os.path.join(out, "windows.json"), encoding="utf-8"))
    pcm = {}
    for s in rep["shots"]:
        data, sr = read_wav(os.path.join(out, s["vocal_file"]))
        pcm[s["id"]] = (data, sr, s["window_start"])
    return rc, rep, err, pcm


def check_rejected_line(tmp, name, audio, shots, extra, expected, unexpected=()):
    sp = write_shots_path(tmp, f"{name}.json", shots)
    for mode, flags in (("render", []), ("dry-run", ["--dry-run"])):
        out = os.path.join(tmp, f"{name}-{mode}")
        rc, stdout, err = run_tool(["--vocal", audio, "--shots", sp, "--out", out] + extra + flags)
        exists = os.path.exists(out)
        check(f"{name} ({mode}): input error, cause and no output",
              rc == 2 and not stdout and not exists and all(x in err for x in expected)
              and all(x not in err for x in unexpected), (rc, err, exists))


def src_peak(pcm_entry, a, b):
    """Peak of the output between source times a and b."""
    data, sr, ws = pcm_entry
    return peak(data, sr, a - ws, b - ws)


def abs_peak(pcm_entry):
    """Peak magnitude of the whole output (negative samples count too)."""
    return max((abs(x) for x in pcm_entry[0]), default=0)


def by_id(rep):
    return {s["id"]: s for s in rep["shots"]}


def to_index(t, sr):
    """Sample number of a JSON time. JSON seconds are sample / rate to 6 decimals (off by at most 0.03 of a
    sample at 44.1-48 kHz), so this gives the sample back."""
    return math.ceil(t * sr - 0.05)


def keep_idx(s, sr):
    """(window_start, keep_from, keep_to) of a shot as source sample numbers."""
    return to_index(s["window_start"], sr), to_index(s["keep_from"], sr), to_index(s["keep_to"], sr)


def decode_pcm(path, sr):
    """The first audio track decoded to mono 16-bit samples at sr, as the time line the tool uses."""
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1",
                          "-ar", str(sr), "-f", "s16le", "-c:a", "pcm_s16le", "-"],
                         stdout=subprocess.PIPE, check=True).stdout
    data = array.array("h")
    data.frombytes(raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        data.byteswap()
    return data


def outside_keep(s, data, sr):
    """Output sample offsets that are not 0 although they lie outside keep_from..keep_to."""
    ws, kf, kt = keep_idx(s, sr)
    return [i for i, x in enumerate(data) if x != 0 and not (kf <= ws + i < kt)]


def main():
    tmp = tempfile.mkdtemp(prefix="lipsync_audio_test_")
    try:
        # 1. basic line with long silence before: window 0.7s before onset, 4s, muted outside
        a1 = os.path.join(tmp, "basic.wav")
        make_audio(a1, [(1.0, 1.5), (3.0, 6.0), (6.25, 7.5)], 10)
        mix1 = os.path.join(tmp, "basic_mix.wav")
        make_audio(mix1, [(0, 10)], 10, freq=220)
        sp = os.path.join(tmp, "s1.json")
        write_shots(sp, [{"id": "A01", "start": 2.8, "end": 6.1}])
        out1 = os.path.join(tmp, "out1")
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", out1, "--mix", mix1])
        check("basic exit 0", rc == 0, err)
        rep = json.load(open(os.path.join(out1, "windows.json"), encoding="utf-8"))
        s = rep["shots"][0]
        check("basic onset ~3.0", abs(s["first_sound"] - 3.0) < 0.03, s["first_sound"])
        check("basic line_end ~6.0", abs(s["line_end"] - 6.0) < 0.03, s["line_end"])
        check("basic lead 0.7", abs(s["lead_s"] - 0.7) < 0.005, s["lead_s"])
        check("basic length 4", s["length_s"] == 4, s["length_s"])
        check("basic no warnings", s["warnings"] == [], s["warnings"])
        check("basic lead silent", s["lead_silent_in_source"] is True)
        data, sr = read_wav(os.path.join(out1, s["vocal_file"]))
        check("basic vocal wav exactly 4s", len(data) == 4 * sr, len(data))
        ws = s["window_start"]
        check("basic lead region silent", peak(data, sr, 0, 3.0 - ws - 0.06) == 0)
        check("basic line audible", peak(data, sr, 3.1 - ws, 5.9 - ws) > 10000)
        check("basic next line muted", peak(data, sr, 6.25 - ws + 0.005, 4.0) == 0,
              peak(data, sr, 6.25 - ws + 0.005, 4.0))
        mdata, msr = read_wav(os.path.join(out1, s["mix_file"]))
        check("basic mix wav 4s", len(mdata) == 4 * msr, len(mdata))
        check("basic mix not muted", peak(mdata, msr, 3.5, 3.9) > 10000)

        # 2. line starting at 0s
        a2 = os.path.join(tmp, "zero.wav")
        make_audio(a2, [(0.0, 2.0)], 6)
        rc, rep, err = dry(tmp, a2, [{"id": "Z", "start": 0, "end": 2}])
        s = rep["shots"][0]
        check("zero window_start 0", s["window_start"] == 0.0, s)
        check("zero NO_LEAD warning", "NO_LEAD" in codes(s), s["warnings"])
        check("zero length 4", s["length_s"] == 4)

        # 3. line longer than 15s
        a3 = os.path.join(tmp, "long.wav")
        make_audio(a3, [(2.0, 19.0)], 22)
        rc, rep, err = dry(tmp, a3, [{"id": "L", "start": 2, "end": 19}])
        s = rep["shots"][0]
        check("long capped 15", s["length_s"] == 15, s["length_s"])
        check("long TOO_LONG warning", "TOO_LONG" in codes(s), s["warnings"])

        # 4. no silence in front: gap of 0.3s between lines
        a4 = os.path.join(tmp, "nogap.wav")
        make_audio(a4, [(1.0, 5.0), (5.3, 8.0)], 10)
        sp = os.path.join(tmp, "s4.json")
        write_shots(sp, [{"id": "N", "start": 5.3, "end": 8.0}])
        out4 = os.path.join(tmp, "out4")
        rc, out, err = run_tool(["--vocal", a4, "--shots", sp, "--out", out4])
        rep = json.load(open(os.path.join(out4, "windows.json"), encoding="utf-8"))
        s = rep["shots"][0]
        check("nogap NO_LEAD_SILENCE", "NO_LEAD_SILENCE" in codes(s), s["warnings"])
        check("nogap lead kept 0.7", abs(s["lead_s"] - 0.7) < 0.005, s["lead_s"])
        check("nogap lead not silent in source", s["lead_silent_in_source"] is False)
        data, sr = read_wav(os.path.join(out4, s["vocal_file"]))
        check("nogap previous line muted", peak(data, sr, 0, s["first_sound"] - s["window_start"] - 0.08) == 0)
        check("nogap warning on stderr", "NO_LEAD_SILENCE" in err)

        # 5. line starting inside continuous sound (sustained note)
        a5 = os.path.join(tmp, "sustain.wav")
        make_audio(a5, [(1.0, 9.0)], 10)
        rc, rep, err = dry(tmp, a5, [{"id": "S", "start": 5.0, "end": 8.0}])
        s = rep["shots"][0]
        check("sustain NO_ONSET_FOUND", "NO_ONSET_FOUND" in codes(s), s["warnings"])

        # 6. shortened lead: 0.6s of silence before the word
        a6 = os.path.join(tmp, "short.wav")
        make_audio(a6, [(1.0, 3.0), (3.6, 6.0)], 8)
        rc, rep, err = dry(tmp, a6, [{"id": "H", "start": 3.6, "end": 6.0}])
        s = rep["shots"][0]
        check("short lead within 0.5-1.0", 0.5 <= s["lead_s"] <= 0.6, s["lead_s"])
        check("short LEAD_SHORTENED", "LEAD_SHORTENED" in codes(s), s["warnings"])
        check("short lead silent", s["lead_silent_in_source"] is True)

        # 7. overlapping shots
        a7 = os.path.join(tmp, "overlap.wav")
        make_audio(a7, [(2.0, 6.0), (7.0, 9.0)], 12)
        rc, rep, err = dry(tmp, a7, [{"id": "O1", "start": 2, "end": 7.5}, {"id": "O2", "start": 7, "end": 9}])
        s1, s2 = rep["shots"]
        check("overlap warns both", "OVERLAP_LINES" in codes(s1) and "OVERLAP_LINES" in codes(s2),
              (s1["warnings"], s2["warnings"]))

        # 8. window past end of file + integer rounding
        a8 = os.path.join(tmp, "end.wav")
        make_audio(a8, [(1.0, 5.5)], 6)
        rc, rep, err = dry(tmp, a8, [{"id": "E", "start": 1, "end": 5.5}])
        s = rep["shots"][0]
        check("end length integer 6", s["length_s"] == 6 and isinstance(s["length_s"], int), s["length_s"])
        check("end PAST_END", "PAST_END" in codes(s), s["warnings"])

        # 9. per-shot lead outside range warns
        rc, rep, err = dry(tmp, a1, [{"id": "X", "start": 3, "end": 6, "lead": 1.5}])
        check("lead out of range warns", "LEAD_OUT_OF_RANGE" in codes(rep["shots"][0]))

        # 10. dry-run writes nothing
        sp = os.path.join(tmp, "s10.json")
        write_shots(sp, [{"id": "D", "start": 3, "end": 6}])
        out10 = os.path.join(tmp, "out10")
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", out10, "--dry-run"])
        check("dry-run exit 0", rc == 0, err)
        check("dry-run no output folder", not os.path.exists(out10))

        # 11. bad input: end before start -> exit 2
        sp = os.path.join(tmp, "s11.json")
        write_shots(sp, [{"id": "B", "start": 5, "end": 3}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--dry-run"])
        check("bad shot exit 2", rc == 2, (rc, err))

        # 12. id with middle dot is sanitized in file names
        sp = os.path.join(tmp, "s12.json")
        write_shots(sp, [{"id": "후렴·1", "start": 3, "end": 6}])
        out12 = os.path.join(tmp, "out12")
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", out12])
        names = os.listdir(out12) if os.path.isdir(out12) else []
        check("id sanitized", rc == 0 and all("·" not in n for n in names) and "후렴_1_vocal.wav" in names,
              names)

        # Muting checks below read the output PCM, not warning codes. Fades lie inside the audible part,
        # so everything outside [keep_from, keep_to] must be exactly 0.

        # 13. a silent shot does not take the previous shot's sound (sound that ended before start)
        a13 = os.path.join(tmp, "prior.wav")
        make_audio(a13, [(3.0, 3.4)], 8)
        rc, rep, err, pcm = cut(tmp, "o13", a13, [{"id": "A", "start": 3.0, "end": 3.4},
                                                  {"id": "B", "start": 3.8, "end": 5.0}])
        s = by_id(rep)["B"] if rep else {}
        check("prior-ended B first_sound not before start", rep and s["first_sound"] >= 3.8 - 0.01, s)
        check("prior-ended B NO_SOUND", rep and "NO_SOUND" in codes(s), s)
        check("prior-ended B output silent", rep and abs_peak(pcm["B"]) == 0, rep and abs_peak(pcm["B"]))

        # 14. sound already present at start is kept (not replaced by the next sound start)
        a14 = os.path.join(tmp, "instart.wav")
        make_audio(a14, [(1.0, 4.5), (4.8, 6.0)], 8)
        rc, rep, err, pcm = cut(tmp, "o14", a14, [{"id": "A", "start": 4.0, "end": 6.0}])
        s = by_id(rep)["A"] if rep else {}
        check("in-start first_sound at start", rep and abs(s["first_sound"] - 4.0) < 0.02, s)
        check("in-start sound 4.1-4.4 audible", rep and src_peak(pcm["A"], 4.1, 4.4) > 10000,
              rep and src_peak(pcm["A"], 4.1, 4.4))
        check("in-start NO_ONSET_FOUND", rep and "NO_ONSET_FOUND" in codes(s), s)
        check("in-start sound before start muted", rep and src_peak(pcm["A"], 3.3, 3.99) == 0,
              rep and src_peak(pcm["A"], 3.3, 3.99))

        # 15. continuous sound split between two shots is cut at the boundary
        a15 = os.path.join(tmp, "split.wav")
        make_audio(a15, [(2.0, 5.8)], 8)
        rc, rep, err, pcm = cut(tmp, "o15", a15, [{"id": "A", "start": 2.0, "end": 5.0},
                                                  {"id": "B", "start": 5.0, "end": 5.8}])
        s = by_id(rep)["A"] if rep else {}
        check("split A line_end 5.0", rep and abs(s["line_end"] - 5.0) < 0.01, s)
        check("split A LINE_END_IN_SOUND", rep and "LINE_END_IN_SOUND" in codes(s), s)
        check("split A muted after 5.0", rep and src_peak(pcm["A"], 5.001, 5.79) == 0,
              rep and src_peak(pcm["A"], 5.001, 5.79))
        check("split B muted before 5.0", rep and src_peak(pcm["B"], 4.0, 4.999) == 0,
              rep and src_peak(pcm["B"], 4.0, 4.999))

        # 16. ids that differ only in case would overwrite each other on Windows -> exit 2
        sp = os.path.join(tmp, "s16.json")
        write_shots(sp, [{"id": "A", "start": 3, "end": 6}, {"id": "a", "start": 6.2, "end": 7.5}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", os.path.join(tmp, "o16")])
        check("case-only duplicate id exit 2", rc == 2 and "file names ignore case" in err, (rc, err))

        # 17. an output file may not overwrite an input file -> exit 2, input untouched
        o17 = os.path.join(tmp, "o17")
        os.makedirs(o17)
        victim = os.path.join(o17, "A_vocal.wav")
        shutil.copy(mix1, victim)
        before = open(victim, "rb").read()
        sp = os.path.join(tmp, "s17.json")
        write_shots(sp, [{"id": "A", "start": 2.8, "end": 6.1}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", o17, "--mix", victim])
        check("output over input exit 2", rc == 2, (rc, err))
        check("output over input keeps input", open(victim, "rb").read() == before)

        # 18. overlapping lines: the shared part stays audible in both (documented); past its end, muted
        rc, rep, err, pcm = cut(tmp, "o18", a7, [{"id": "O1", "start": 2, "end": 7.5},
                                                 {"id": "O2", "start": 7, "end": 9}])
        check("overlap shared part audible in O1", rep and src_peak(pcm["O1"], 7.1, 7.4) > 10000,
              rep and src_peak(pcm["O1"], 7.1, 7.4))
        check("overlap O1 muted after its end", rep and src_peak(pcm["O1"], 7.501, 8.9) == 0,
              rep and src_peak(pcm["O1"], 7.501, 8.9))
        # next shot's first word starts inside this shot's range and runs into the next shot
        a18 = os.path.join(tmp, "early_next.wav")
        make_audio(a18, [(2.0, 5.0), (5.8, 6.8)], 9)
        rc, rep, err, pcm = cut(tmp, "o18b", a18, [{"id": "A", "start": 2.0, "end": 6.0},
                                                   {"id": "B", "start": 6.0, "end": 6.8}])
        r = by_id(rep) if rep else {}
        check("early-next A warned", rep and "LINE_END_IN_SOUND" in codes(r["A"]), r)
        check("early-next B warned", rep and "NO_ONSET_FOUND" in codes(r["B"]), r)
        check("early-next A muted after 6.0", rep and src_peak(pcm["A"], 6.001, 6.79) == 0,
              rep and src_peak(pcm["A"], 6.001, 6.79))

        # 19. NO_SOUND shot: the tail does not let the next line's first note through
        a19 = os.path.join(tmp, "tail.wav")
        make_audio(a19, [(5.05, 7.0)], 9)
        rc, rep, err, pcm = cut(tmp, "o19", a19, [{"id": "A", "start": 2.0, "end": 5.0}])
        s = by_id(rep)["A"] if rep else {}
        check("no-sound A NO_SOUND", rep and "NO_SOUND" in codes(s), s)
        check("no-sound A output silent", rep and abs_peak(pcm["A"]) == 0, rep and abs_peak(pcm["A"]))

        # 20. --fade 0 is an instant mute
        a20 = os.path.join(tmp, "fade0.wav")
        make_audio(a20, [(2.0, 4.0), (4.25, 6.0)], 8)
        rc, rep, err, pcm = cut(tmp, "o20", a20, [{"id": "A", "start": 2.0, "end": 4.0}], ["--fade", "0"])
        check("fade0 exit 0", rc == 0, err)
        check("fade0 next line muted", rep and src_peak(pcm["A"], 4.2, 6.0) == 0,
              rep and src_peak(pcm["A"], 4.2, 6.0))
        check("fade0 line audible", rep and src_peak(pcm["A"], 2.1, 3.9) > 10000)
        rc, out, err = run_tool(["--vocal", a20, "--shots", os.path.join(tmp, "o20.json"), "--dry-run",
                                 "--fade", "-0.1"])
        check("negative fade exit 2", rc == 2, (rc, err))

        # 21. non-finite or non-numeric times -> exit 2
        sp = os.path.join(tmp, "s21.json")
        with open(sp, "w", encoding="utf-8") as f:
            f.write('{"shots": [{"id": "I", "start": 3, "end": 1e400}]}')
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--dry-run"])
        check("infinite end exit 2", rc == 2, (rc, out[:200]))
        for bad in ("later", -0.3):
            write_shots(sp, [{"id": "L", "start": 3, "end": 6, "lead": bad}])
            rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--dry-run"])
            check(f"bad lead {bad!r} exit 2", rc == 2, (rc, err[-300:]))

        # 22. 0.52s of silence before the word is enough (>= 0.5s): no NO_LEAD_SILENCE
        a22 = os.path.join(tmp, "gap052.wav")
        make_audio(a22, [(1.0, 3.0), (3.52, 6.0)], 8)
        rc, rep, err = dry(tmp, a22, [{"id": "G", "start": 3.52, "end": 6.0}])
        s = rep["shots"][0]
        check("gap0.52 no NO_LEAD_SILENCE", "NO_LEAD_SILENCE" not in codes(s), s["warnings"])
        check("gap0.52 lead in silence", s["lead_silent_in_source"] is True and 0.5 - 0.005 <= s["lead_s"] <= 0.52,
              (s["lead_s"], s["lead_silent_in_source"]))

        # 23. TOO_LONG only when the line itself does not fit (tail trimmed silently)
        a23 = os.path.join(tmp, "fits.wav")
        make_audio(a23, [(2.0, 16.25)], 18)
        rc, rep, err, pcm = cut(tmp, "o23", a23, [{"id": "F", "start": 2.0, "end": 16.25}])
        s = by_id(rep)["F"] if rep else {}
        check("fits no TOO_LONG", rep and "TOO_LONG" not in codes(s) and s["length_s"] == 15, s)
        check("fits line end audible", rep and src_peak(pcm["F"], 16.1, 16.2) > 10000)

        # 24. first-sound choice with two candidates (previous line's last word vs this line)
        a24 = os.path.join(tmp, "two.wav")
        make_audio(a24, [(4.5, 4.8), (5.6, 8.0)], 10)
        rc, rep, err, pcm = cut(tmp, "o24", a24, [{"id": "T", "start": 5.0, "end": 8.0}])
        s = by_id(rep)["T"] if rep else {}
        check("two-cand ended word not taken", rep and abs(s["first_sound"] - 5.6) < 0.02, s)
        check("two-cand output silent before line", rep and src_peak(pcm["T"], s["window_start"], 5.59) == 0,
              rep and src_peak(pcm["T"], s["window_start"], 5.59))
        a24b = os.path.join(tmp, "two_cross.wav")
        make_audio(a24b, [(4.6, 5.2), (5.5, 8.0)], 10)
        rc, rep, err = dry(tmp, a24b, [{"id": "U", "start": 5.0, "end": 8.0}])
        s = rep["shots"][0]
        check("two-cand crossing ONSET_AMBIGUOUS", "ONSET_AMBIGUOUS" in codes(s), s["warnings"])

        # 25. an output that is a hard link to an input is refused too (same file, different name)
        o25 = os.path.join(tmp, "o25")
        os.makedirs(o25)
        mix25 = os.path.join(tmp, "mix25.wav")
        shutil.copy(mix1, mix25)
        linked = os.path.join(o25, "A_vocal.wav")
        try:
            os.link(mix25, linked)
            link_ok = True
        except OSError as exc:
            link_ok = False
            check("hard link created", False, repr(exc))
        if link_ok:
            before = open(mix25, "rb").read()
            sp = os.path.join(tmp, "s25.json")
            write_shots(sp, [{"id": "A", "start": 2.8, "end": 6.1}])
            rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", o25, "--mix", mix25])
            check("hard-link output exit 2", rc == 2, (rc, err[-300:]))
            check("hard-link input unchanged", open(mix25, "rb").read() == before)

        # 26. --fade 0 cuts at the exact sample, also inside continuous sound
        rc, rep, err, pcm = cut(tmp, "o26", a15, [{"id": "A", "start": 2.0, "end": 5.0},
                                                  {"id": "C", "start": 5.0, "end": 5.025}], ["--fade", "0"])
        check("fade0-split exit 0", rc == 0, err)
        check("fade0-split A muted right after 5.0", rep and src_peak(pcm["A"], 5.0001, 5.79) == 0,
              rep and src_peak(pcm["A"], 5.0001, 5.79))
        check("fade0-split A audible up to 5.0", rep and src_peak(pcm["A"], 4.99, 4.9999) > 10000,
              rep and src_peak(pcm["A"], 4.99, 4.9999))
        check("fade0-split C audible 5.0-5.025", rep and src_peak(pcm["C"], 5.0001, 5.024) > 10000,
              rep and src_peak(pcm["C"], 5.0001, 5.024))
        check("fade0-split C muted before 5.0", rep and src_peak(pcm["C"], 4.3, 4.9999) == 0,
              rep and src_peak(pcm["C"], 4.3, 4.9999))

        # 27. NO_SOUND: sound under the detection threshold is not let through either
        a27 = os.path.join(tmp, "quiet.wav")
        make_audio(a27, [(0.0, 9.0)], 9, amp=0.01)  # -40 dBFS, below --noise -35
        rc, rep, err, pcm = cut(tmp, "o27", a27, [{"id": "Q", "start": 2.0, "end": 5.0}])
        s = by_id(rep)["Q"] if rep else {}
        check("quiet NO_SOUND", rep and "NO_SOUND" in codes(s), s)
        check("quiet output silent (abs peak)", rep and abs_peak(pcm["Q"]) == 0, rep and abs_peak(pcm["Q"]))

        # 28. overlapping given ranges: one warning per pair, the shared part kept
        a28 = os.path.join(tmp, "ovl_cont.wav")
        make_audio(a28, [(2.0, 6.0)], 8)
        rc, rep, err, pcm = cut(tmp, "o28", a28, [{"id": "A", "start": 4.0, "end": 6.0},
                                                  {"id": "B", "start": 3.6, "end": 5.5}])
        r = by_id(rep) if rep else {}
        check("overlap-pair A OVERLAP_LINES only",
              rep and "OVERLAP_LINES" in codes(r["A"]) and "OTHER_LINE_IN_WINDOW" not in codes(r["A"]),
              rep and r["A"]["warnings"])
        check("overlap-pair B OVERLAP_LINES only",
              rep and "OVERLAP_LINES" in codes(r["B"]) and "OTHER_LINE_IN_WINDOW" not in codes(r["B"]),
              rep and r["B"]["warnings"])
        check("overlap-pair shared part audible in A", rep and src_peak(pcm["A"], 4.1, 5.4) > 10000)

        # 29. a NO_SOUND neighbour has no line; a real neighbour line in the window is still reported
        a29 = os.path.join(tmp, "nb.wav")
        make_audio(a29, [(2.0, 3.0)], 8)
        rc, rep, err = dry(tmp, a29, [{"id": "A", "start": 2.0, "end": 3.0}, {"id": "B", "start": 4.2, "end": 5.0}])
        r = by_id(rep)
        check("silent-neighbour no OTHER_LINE_IN_WINDOW", "OTHER_LINE_IN_WINDOW" not in codes(r["A"]), r["A"]["warnings"])
        a29b = os.path.join(tmp, "nb2.wav")
        make_audio(a29b, [(2.0, 3.0), (3.5, 5.0)], 8)
        rc, rep, err = dry(tmp, a29b, [{"id": "A", "start": 2.0, "end": 3.0}, {"id": "B", "start": 3.5, "end": 5.0}])
        r = by_id(rep)
        check("real-neighbour OTHER_LINE_IN_WINDOW", "OTHER_LINE_IN_WINDOW" in codes(r["A"]), r["A"]["warnings"])
        # the neighbour's first sound is before this window, but its line runs into it
        a29c = os.path.join(tmp, "nb3.wav")
        make_audio(a29c, [(1.0, 4.0), (4.3, 6.0)], 9)
        rc, rep, err = dry(tmp, a29c, [{"id": "P", "start": 1.0, "end": 4.0}, {"id": "Q", "start": 4.3, "end": 6.0}])
        r = by_id(rep)
        check("neighbour starting before window reported", "OTHER_LINE_IN_WINDOW" in codes(r["Q"]), r["Q"]["warnings"])

        # 30. ONSET_AMBIGUOUS only points at a sound inside the given range, and also beyond --search
        # the next sound starts 0.5 ms before this shot's end: following the advice must give a valid shot
        a30 = os.path.join(tmp, "amb_end.wav")
        make_audio(a30, [(4.6, 5.2), (5.7995, 7.0)], 9)
        rc, rep, err = dry(tmp, a30, [{"id": "A", "start": 5.0, "end": 5.8}, {"id": "B", "start": 5.8, "end": 7.0}])
        r = by_id(rep)
        advice = [re.search(r"set start to ([0-9.]+)s", w["message"]) for w in r["A"]["warnings"]
                  if w["code"] == "ONSET_AMBIGUOUS"]
        advice_ok = bool(advice)  # no advice would leave nothing to check
        for m in advice:
            rc2, _, err2 = dry(tmp, a30, [{"id": "A", "start": float(m.group(1)), "end": 5.8},
                                          {"id": "B", "start": 5.8, "end": 7.0}])
            advice_ok = advice_ok and rc2 == 0
        check("ambiguous advice gives a valid start", advice_ok, r["A"]["warnings"])
        a30b = os.path.join(tmp, "amb_far.wav")
        make_audio(a30b, [(4.6, 5.2), (6.5, 9.0)], 10)
        rc, rep, err = dry(tmp, a30b, [{"id": "F", "start": 5.0, "end": 9.0}])
        s = rep["shots"][0]
        msg = " ".join(w["message"] for w in s["warnings"] if w["code"] == "ONSET_AMBIGUOUS")
        check("ambiguous beyond search warned", "ONSET_AMBIGUOUS" in codes(s) and "6.50" in msg, s["warnings"])
        check("ambiguous says where the window opens", "window opens" in msg, msg)

        # 31. an all-silent stem gives NO_SOUND without TOO_LONG
        a31 = os.path.join(tmp, "silent20.wav")
        make_audio(a31, [], 20)
        rc, rep, err = dry(tmp, a31, [{"id": "S", "start": 2.0, "end": 18.0}])
        s = rep["shots"][0]
        check("silent stem NO_SOUND without TOO_LONG", "NO_SOUND" in codes(s) and "TOO_LONG" not in codes(s),
              s["warnings"])

        # 32. a requested lead that fits exactly is not reported as shortened
        rc, rep, err = dry(tmp, a22, [{"id": "G", "start": 3.52, "end": 6.0, "lead": 0.5}])
        s = rep["shots"][0]
        check("lead 0.5 fits no LEAD_SHORTENED", "LEAD_SHORTENED" not in codes(s) and abs(s["lead_s"] - 0.5) < 0.005,
              (s["lead_s"], s["warnings"]))

        # 33. lead_silent_in_source sees sound right before the first sound
        a33 = os.path.join(tmp, "split2005.wav")
        make_audio(a33, [(2.0, 4.0)], 6)
        rc, rep, err = dry(tmp, a33, [{"id": "A", "start": 2.0, "end": 2.005}, {"id": "B", "start": 2.005, "end": 4.0}])
        s = by_id(rep)["B"]
        check("2.005 split B lead not silent", s["lead_silent_in_source"] is False, s)

        # 34. a huge integer time is an input error (exit 2), not a traceback
        sp = os.path.join(tmp, "s34.json")
        with open(sp, "w", encoding="utf-8") as f:
            f.write('{"shots": [{"id": "I", "start": 3, "end": 1' + "0" * 309 + '}]}')
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--dry-run"])
        check("huge integer end exit 2", rc == 2 and "Traceback" not in err, (rc, err[-300:]))

        # Tests 35 and up cover lipsync-audio/r3. Sample-exact checks use waves written by this file
        # (constant 16384 or a ramp), so a sample value tells which source sample it came from.

        # 35. a file with several audio tracks: analysis, rate and render all use the first track
        a35 = os.path.join(tmp, "multi.mka")
        e35 = "0.5*sin(2*PI*440*t)*between(t\\,1\\,3)"
        f35 = "0.5*sin(2*PI*440*t)*between(t\\,6\\,8)"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                        "-f", "lavfi", "-i", f"aevalsrc={e35}:s=16000:d=10",
                        "-f", "lavfi", "-i", f"aevalsrc={f35}|{f35}:s=48000:d=10",
                        "-map", "0:a", "-map", "1:a", "-disposition:a:0", "0", "-disposition:a:1", "default",
                        "-c:a", "pcm_s16le", a35], check=True)
        rc, rep, err, pcm = cut(tmp, "o35", a35, [{"id": "M", "start": 0.9, "end": 3.1}])
        s = by_id(rep)["M"] if rep else {}
        check("multi-track first sound from track 1", rep and abs(s["first_sound"] - 1.0) < 0.03, s)
        d35 = pcm["M"] if rep else ([], 0, 0)
        check("multi-track output at track 1 rate and exact length", rep and d35[1] == 16000 and len(d35[0]) == 4 * 16000,
              rep and (d35[1], len(d35[0])))
        check("multi-track line audible", rep and src_peak(d35, 1.2, 2.8) > 10000, rep and src_peak(d35, 1.2, 2.8))

        # 36. time is the decoded sample number: a 2 s timestamp gap adds no time (owner decision 2026-11-19)
        a36 = os.path.join(tmp, "gap.mka")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc=0.5*sin(2*PI*440*t):s=48000:d=6", "-af", "asetpts='PTS+if(gte(N\\,96000)\\,2/TB\\,0)'",
                        "-c:a", "pcm_s16le", a36], check=True)
        rc, rep, err, pcm = cut(tmp, "o36", a36, [{"id": "G", "start": 4.0, "end": 6.0}], ["--fade", "0"])
        s = by_id(rep)["G"] if rep else {}
        src36 = decode_pcm(a36, SR)
        check("gap: duration is the decoded length", rep and rep["duration_s"] == len(src36) / SR == 6.0,
              rep and (rep["duration_s"], len(src36)))
        if rep:
            ws, kf, kt = keep_idx(s, SR)
            d36 = pcm["G"][0]
            same = all(d36[i - ws] == src36[i] for i in range(kf, min(kt, len(src36))))
            check("gap: output is the decoded samples at the JSON times", same and kt > kf and not outside_keep(s, d36, SR),
                  (kf, kt))
        else:
            check("gap: output is the decoded samples at the JSON times", False, err[-300:])
        check("gap output exactly 4 s", rep and len(pcm["G"][0]) == 4 * SR, rep and len(pcm["G"][0]))

        # 37. two outputs that are hard links of each other would overwrite one another -> exit 2
        o37 = os.path.join(tmp, "o37")
        os.makedirs(o37)
        la, lb = os.path.join(o37, "A_vocal.wav"), os.path.join(o37, "B_vocal.wav")
        shutil.copy(mix1, la)
        try:
            os.link(la, lb)
            link37 = True
        except OSError as exc:
            link37 = False
            check("hard link created (outputs)", False, repr(exc))
        if link37:
            before = open(la, "rb").read()
            sp = os.path.join(tmp, "s37.json")
            write_shots(sp, [{"id": "A", "start": 2.8, "end": 6.1}, {"id": "B", "start": 6.3, "end": 7.5}])
            rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--out", o37])
            check("linked outputs exit 2", rc == 2, (rc, err[-300:]))
            check("linked outputs untouched", open(la, "rb").read() == before)

        # 38. the window starts at a vocal sample; a --mix with another sample rate starts at its first sample
        #     not before that time
        def ramp(sr, seconds):
            return [1000 + (i % 30000) for i in range(sr * seconds)]
        r44, r48 = os.path.join(tmp, "ramp44.wav"), os.path.join(tmp, "ramp48.wav")
        v44, v48 = ramp(44100, 20), ramp(48000, 20)
        write_pcm(r44, v44, 44100)
        write_pcm(r48, v48, 48000)
        for tag, mixpath, mrate, vals in (("same rate", r44, 44100, v44), ("other rate", r48, 48000, v48)):
            name = "o38" + tag[0]
            rc, rep, err, pcm = cut(tmp, name, r44, [{"id": "R", "start": 5.005, "end": 8.0}], ["--mix", mixpath])
            s = by_id(rep)["R"] if rep else {}
            # start 5.005 s is vocal sample 220721 (first at or after); minus the 0.7 s lead (30870 samples)
            check(f"ramp ({tag}) window_start sample 189851", rep and to_index(s["window_start"], 44100) == 189851, s)
            if rep:
                mdata, msr = read_wav(os.path.join(tmp, name, s["mix_file"]))
                first = -(-189851 * mrate // 44100)  # first mix sample at or after vocal sample 189851
                check(f"mix ({tag}) starts at the first sample not before the window start",
                      msr == mrate and len(mdata) == 4 * mrate and list(mdata[:2]) == vals[first:first + 2],
                      (msr, len(mdata), list(mdata[:2]), vals[first:first + 2]))

        # 39. outside keep_from..keep_to the output is exactly 0, in samples (--fade 0)
        c44 = os.path.join(tmp, "const44.wav")
        write_pcm(c44, [16384] * (44100 * 20), 44100)
        rc, rep, err, pcm = cut(tmp, "o39", c44, [{"id": "K", "start": 5.00051, "end": 6.00049}], ["--fade", "0"])
        s = by_id(rep)["K"] if rep else {}
        if rep:
            data = pcm["K"][0]
            ws_s, kf_s, kt_s = keep_idx(s, 44100)
            bad = [i for i, x in enumerate(data) if (x != 0) != (kf_s <= ws_s + i < kt_s)]
            check("samples nonzero exactly inside keep_from..keep_to", not bad and kf_s < kt_s,
                  (bad[:5], len(bad), s["keep_from"], s["keep_to"]))
        else:
            check("samples nonzero exactly inside keep_from..keep_to", False, err[-300:])

        # 40. a neighbouring sound that the window mutes is warned about, using the window as rendered.
        #     A's window is samples 230388..422388 (first sound 263988 minus 0.7 s, 4 s); B's sound starts 6 before.
        a40 = os.path.join(tmp, "edge40.wav")
        write_pcm(a40, [16384 if (263988 <= i < 335988 or 422382 <= i < 576000) else 0 for i in range(576000)], 48000)
        rc, rep, err, pcm = cut(tmp, "o40", a40, [{"id": "A", "start": 5.4, "end": 7.1}, {"id": "B", "start": 8.5, "end": 12.0}],
                                ["--mix", a40])
        s = by_id(rep)["A"] if rep else {}
        if rep:
            mdata, _ = read_wav(os.path.join(tmp, "o40", s["mix_file"]))
            vdata = pcm["A"][0]
            n40 = len(vdata)
            muted_here = any(vdata[i] == 0 and mdata[i] != 0 for i in range(n40 - 6, n40))
            check("edge: window mutes the neighbour's first samples", muted_here, (list(vdata[-6:]), list(mdata[-6:])))
            check("edge: OTHER_LINE_IN_WINDOW reported", "OTHER_LINE_IN_WINDOW" in codes(s), s["warnings"])
        else:
            check("edge: OTHER_LINE_IN_WINDOW reported", False, err[-300:])

        # 41. empty lead region or no line: lead facts follow the result
        rc, rep, err = dry(tmp, a31, [{"id": "S", "start": 0, "end": 5}])
        s = rep["shots"][0]
        check("silent stem at 0 s: NO_SOUND without NO_LEAD", "NO_SOUND" in codes(s) and "NO_LEAD" not in codes(s), s["warnings"])
        a41 = os.path.join(tmp, "cont41.wav")
        make_audio(a41, [(1.0, 10.0)], 12)
        rc, rep, err = dry(tmp, a41, [{"id": "E", "start": 5, "end": 6, "lead": 0}])
        s = rep["shots"][0]
        check("lead 0: lead region is empty so silent", s["lead_silent_in_source"] is True and "NO_LEAD_SILENCE" not in codes(s), s)

        # 42. a huge finite --fade is clamped, not an OverflowError
        rc, rep, err, pcm = cut(tmp, "o42", a1, [{"id": "F", "start": 3, "end": 6}], ["--fade", "1e308"])
        check("fade 1e308 renders", rc == 0 and "Traceback" not in err, (rc, err[-300:]))

        # 43. the lead facts in warnings are the final ones (window clamped at file start)
        a43 = os.path.join(tmp, "start43.wav")
        make_audio(a43, [(0.3, 2.0)], 6)
        rc, rep, err = dry(tmp, a43, [{"id": "C", "start": 0.3, "end": 2.0}])
        s = rep["shots"][0]
        check("clamped lead: LEAD_SHORT only", "LEAD_SHORT" in codes(s) and "NO_LEAD_SILENCE" not in codes(s)
              and s["lead_silent_in_source"] is True and abs(s["lead_s"] - 0.3) < 0.005, s)
        rc, rep, err = dry(tmp, a4, [{"id": "N", "start": 5.3, "end": 8.0}])
        s = rep["shots"][0]
        msg = " ".join(w["message"] for w in s["warnings"] if w["code"] == "NO_LEAD_SILENCE")
        check("NO_LEAD_SILENCE names the final lead", f"lead {s['lead_s']:.2f}s" in msg, (msg, s["lead_s"]))

        # 44. OVERLAP_LINES says what is audible, not what is assumed
        a44 = os.path.join(tmp, "ovl44.wav")
        make_audio(a44, [(5.5, 7.5)], 10)
        rc, rep, err = dry(tmp, a44, [{"id": "A", "start": 2, "end": 5}, {"id": "B", "start": 4, "end": 8}])
        msg = " ".join(w["message"] for w in by_id(rep)["A"]["warnings"] if w["code"] == "OVERLAP_LINES")
        check("overlap with a silent shot: no sound claimed kept", "no sound in the shared part" in msg and "kept" not in msg, msg)
        a44b = os.path.join(tmp, "ovl44b.wav")
        make_audio(a44b, [(2.0, 22.0)], 24)
        rc, rep, err = dry(tmp, a44b, [{"id": "A", "start": 2, "end": 22}, {"id": "B", "start": 18, "end": 20}])
        r = by_id(rep)
        msgA = " ".join(w["message"] for w in r["A"]["warnings"] if w["code"] == "OVERLAP_LINES")
        msgB = " ".join(w["message"] for w in r["B"]["warnings"] if w["code"] == "OVERLAP_LINES")
        check("overlap beyond the window: not audible here", "audible here: none" in msgA and "TOO_LONG" in codes(r["A"]), msgA)
        check("overlap: the other shot still has it", "audible here: 18.0" in msgB, msgB)

        # 45. TOO_LONG whenever the line is really cut at 15 s, also by less than 1 ms
        a45 = os.path.join(tmp, "over45.wav")
        make_audio(a45, [(2.0, 16.3005)], 20)
        rc, rep, err = dry(tmp, a45, [{"id": "T", "start": 2, "end": 16.3005}], ["--tail", "0"])
        s = rep["shots"][0]
        check("0.5 ms over 15 s: TOO_LONG", "TOO_LONG" in codes(s) and s["length_s"] == 15, s)

        # 46. following an ONSET_AMBIGUOUS advice must not leave the shot without sound
        # the later sound starts at sample 278410 (5.8002083 s), 6 samples before end 5.80032 (sample 278416)
        a46 = os.path.join(tmp, "amb46.wav")
        write_pcm(a46, [16384 if (220800 <= i < 249600 or 278410 <= i < 384000) else 0 for i in range(480000)], 48000)
        rc, rep, err = dry(tmp, a46, [{"id": "A", "start": 5.0, "end": 5.80032}])
        advice = [re.search(r"set start to ([0-9.]+)s", w["message"]) for w in rep["shots"][0]["warnings"]
                  if w["code"] == "ONSET_AMBIGUOUS"]
        ok46 = bool(advice)  # no advice would leave nothing to check
        for m in advice:
            rc2, rep2, _ = dry(tmp, a46, [{"id": "A", "start": float(m.group(1)), "end": 5.80032}])
            ok46 = ok46 and rc2 == 0 and "NO_SOUND" not in codes(rep2["shots"][0])
        check("ambiguous advice never gives NO_SOUND", ok46, rep["shots"][0]["warnings"])
        a46b = os.path.join(tmp, "amb46b.wav")
        make_audio(a46b, [(4.6, 5.2), (5.8004, 8.0)], 10)
        rc, rep, err = dry(tmp, a46b, [{"id": "A", "start": 5.0, "end": 5.8006}])
        advice = [re.search(r"set start to ([0-9.]+)s", w["message"]) for w in rep["shots"][0]["warnings"]
                  if w["code"] == "ONSET_AMBIGUOUS"]
        ok46 = bool(advice)
        for m in advice:
            rc2, rep2, _ = dry(tmp, a46b, [{"id": "A", "start": float(m.group(1)), "end": 5.8006}])
            s2 = rep2["shots"][0] if rc2 == 0 else {}
            ok46 = ok46 and rc2 == 0 and "NO_SOUND" not in codes(s2) and abs(s2["first_sound"] - 5.8004) < 0.002
        check("ambiguous advice 0.2 ms before end gives the later sound", ok46, rep["shots"][0]["warnings"])

        # 47. muted-sound times are the sound itself, not the whole line piece around it
        a47 = os.path.join(tmp, "mute47.wav")
        make_audio(a47, [(2.0, 3.0), (3.5, 3.7), (4.2, 4.4)], 8)
        rc, rep, err = dry(tmp, a47, [{"id": "A", "start": 2.0, "end": 3.0}, {"id": "B", "start": 3.5, "end": 4.4}])
        msg = " ".join(w["message"] for w in by_id(rep)["A"]["warnings"] if w["code"] == "OTHER_LINE_IN_WINDOW")
        check("muted times list the sounds", "3.500-3.700s" in msg and "4.200-4.400s" in msg and "3.500-4.400s" not in msg, msg)

        # 48. an unreadable audio file is an input error (exit 2), not a traceback
        bad48 = os.path.join(tmp, "notaudio.wav")
        with open(bad48, "w", encoding="utf-8") as f:
            f.write("not audio")
        sp = os.path.join(tmp, "s48.json")
        write_shots(sp, [{"id": "A", "start": 1, "end": 2}])
        rc, out, err = run_tool(["--vocal", bad48, "--shots", sp, "--dry-run"])
        check("unreadable vocal exit 2", rc == 2 and "Traceback" not in err, (rc, err[-300:]))

        # 49. a window past the end of the file is rendered as exactly length_s with silent padding
        rc, rep, err, pcm = cut(tmp, "o49", a8, [{"id": "E", "start": 1, "end": 5.5}])
        s = by_id(rep)["E"] if rep else {}
        d49 = pcm["E"][0] if rep else []
        pad = int(round((s["window_end"] - 6.0) * SR)) if rep else 0
        check("past-end PAST_END and exact length", rep and "PAST_END" in codes(s) and len(d49) == s["length_s"] * SR, s)
        check("past-end padding is silent, line audible",
              rep and pad > 0 and all(x == 0 for x in d49[-pad:]) and src_peak(pcm["E"], 1.2, 5.4) > 10000, pad)

        # 50. the default fade lies inside keep_from..keep_to, on exact samples
        c48 = os.path.join(tmp, "const48.wav")
        write_pcm(c48, [16384] * (9 * SR), SR)  # sustained sound: the shot is cut exactly at start and end
        rc, rep, err, pcm = cut(tmp, "o50", c48, [{"id": "D", "start": 3.0, "end": 6.0}])
        s = by_id(rep)["D"] if rep else {}
        if rep:
            data = pcm["D"][0]
            ws_s = round(s["window_start"] * SR)
            a_i, b_i = round(s["keep_from"] * SR) - ws_s, round(s["keep_to"] * SR) - ws_s
            f50 = round(0.02 * SR)
            check("default fade: zero before keep_from, rising after",
                  data[a_i - 1] == 0 and 0 < data[a_i] < 16384 and data[a_i + f50] == 16384, (a_i, data[a_i - 1:a_i + 2]))
            check("default fade: falling to zero at keep_to",
                  data[b_i] == 0 and 0 < data[b_i - 1] < 16384 and data[b_i - f50 - 1] == 16384, (b_i, data[b_i - 2:b_i + 1]))
        else:
            check("default fade: edges", False, err[-300:])

        # Tests 51 and up cover lipsync-audio/r4: time is the decoded sample number (sample / rate).

        # 51. sample rate changes inside the track (48 kHz mp3 then 24 kHz mp3 in one fragmented MP4)
        m48, m24 = os.path.join(tmp, "a48.mp3"), os.path.join(tmp, "b24.mp3")
        for path, rate, d in ((m48, 48000, 4), (m24, 24000, 8)):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            f"aevalsrc=0.5*sin(2*PI*440*t):s={rate}:d={d}", "-c:a", "libmp3lame", path], check=True)
        lst = os.path.join(tmp, "list51.txt")
        with open(lst, "w", encoding="utf-8") as f:
            f.write("file 'a48.mp3'\nfile 'b24.mp3'\n")
        a51 = os.path.join(tmp, "ratechange.mp4")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0", "-i", lst,
                        "-c", "copy", "-movflags", "frag_keyframe+empty_moov", a51], check=True)
        for extra in ([], ["--fade", "0"]):
            rc, rep, err, pcm = cut(tmp, "o51" + str(len(extra)), a51, [{"id": "R", "start": 3, "end": 5}], extra)
            s = by_id(rep)["R"] if rep else {}
            d51 = pcm["R"][0] if rep else []
            sr51 = pcm["R"][1] if rep else 0
            check(f"rate change {extra}: output exactly length_s", rep and len(d51) == s["length_s"] * sr51,
                  rep and (len(d51), s["length_s"], sr51))
            bad = outside_keep(s, d51, sr51) if rep else [0]
            check(f"rate change {extra}: zero outside keep", not bad, (len(bad), bad[:3]))

        # 52. a 50 ms timestamp gap adds no time either: the shot cuts the decoded samples
        r52 = os.path.join(tmp, "ramp52.wav")
        write_pcm(r52, [1000 + (i % 30000) for i in range(6 * SR)], SR)
        a52 = os.path.join(tmp, "gap50.mka")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", r52, "-af",
                        "asetpts='PTS+if(gte(N\\,98304)\\,0.05/TB\\,0)'", "-c:a", "pcm_s16le", a52], check=True)
        rc, rep, err, pcm = cut(tmp, "o52", a52, [{"id": "G", "start": 2.052, "end": 2.092}], ["--fade", "0"])
        s = by_id(rep)["G"] if rep else {}
        src52 = decode_pcm(a52, SR)
        if rep:
            ws, kf, kt = keep_idx(s, SR)
            d52 = pcm["G"][0]
            check("50 ms gap: duration is the decoded length", rep["duration_s"] == len(src52) / SR, rep["duration_s"])
            check("50 ms gap: keep is the given range in decoded samples", (kf, kt) == (98496, 100416), (kf, kt))
            check("50 ms gap: output is the decoded samples",
                  all(d52[i - ws] == src52[i] for i in range(kf, kt)) and not outside_keep(s, d52, SR))
        else:
            check("50 ms gap: renders", False, err[-300:])

        # 53. track duration N/A (container 12 s, audio 8 s): the stem ends where the decoded audio ends
        a53 = os.path.join(tmp, "na.mkv")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=12",
                        "-f", "lavfi", "-i", "aevalsrc=0.5*sin(2*PI*440*t):s=8000:d=8", "-map", "0", "-map", "1",
                        "-c:v", "mpeg4", "-c:a", "pcm_s16le", a53], check=True)
        rc, rep, err = dry(tmp, a53, [{"id": "A", "start": 1, "end": 2}])
        check("N/A duration: duration_s is the audio length", rc == 0 and rep["duration_s"] == 8.0, (rc, rep and rep["duration_s"]))
        rc, rep, err = dry(tmp, a53, [{"id": "A", "start": 9, "end": 10}, {"id": "B", "start": 9.25, "end": 9.75}])
        check("N/A duration: a shot after the audio end is an input error", rc == 2 and "past the end" in err, (rc, err[-200:]))

        # 54. TOO_LONG compares samples: every line sample inside the 15 s window -> no warning
        c54 = os.path.join(tmp, "const54.wav")
        write_pcm(c54, [16384] * (44100 * 20), 44100)
        rc, rep, err = dry(tmp, c54, [{"id": "T", "start": 2.001, "end": 16.301005}], ["--search", "0", "--fade", "0"])
        s = rep["shots"][0]
        line_last = math.ceil(16.301005 * 44100) - 1  # last sample before the given end
        check("all line samples in the window: no TOO_LONG",
              "TOO_LONG" not in codes(s) and s["length_s"] == 15 and to_index(s["window_end"], 44100) > line_last, s)

        # 55. a --mix that cannot be decoded is an input error in dry-run and in a render
        bad55 = os.path.join(tmp, "badtag.wav")
        raw55 = bytearray(open(a1, "rb").read())
        raw55[20:22] = b"\xff\xff"  # WAV format tag 0xffff: no decoder
        with open(bad55, "wb") as f:
            f.write(raw55)
        sp = os.path.join(tmp, "s55.json")
        write_shots(sp, [{"id": "A", "start": 1, "end": 2}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--mix", bad55, "--dry-run"])
        check("undecodable mix dry-run exit 2", rc == 2, (rc, err[-200:]))
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp, "--mix", bad55, "--out", os.path.join(tmp, "o55")])
        check("undecodable mix render exit 2", rc == 2, (rc, err[-200:]))

        # 56. ranges that share no sample are not an overlap; no part of 0 samples is reported
        c56 = os.path.join(tmp, "const8k.wav")
        write_pcm(c56, [16384] * (8000 * 6), 8000)
        rc, rep, err, pcm = cut(tmp, "o56", c56, [{"id": "A", "start": 2, "end": 3.00106},
                                                  {"id": "B", "start": 3.00104, "end": 4.5}], ["--fade", "0"])
        if rep:
            r = by_id(rep)
            msgs = " ".join(w["message"] for s_ in rep["shots"] for w in s_["warnings"])
            check("no zero-length part in messages", not re.search(r"(\d+\.\d+)-\1s", msgs), msgs)
            check("A ends where B begins (sample 24009)",
                  keep_idx(r["A"], 8000)[2] == keep_idx(r["B"], 8000)[1] == 24009, (r["A"], r["B"]))
        else:
            check("20 us overlap renders", False, err[-300:])

        # 57. a shot without sound gets no lead warning, also for a lead outside 0.5-1.0 s
        rc, rep, err = dry(tmp, a31, [{"id": "S", "start": 1, "end": 3, "lead": 0}])
        s = rep["shots"][0]
        check("silent shot lead 0: NO_SOUND only", codes(s) == {"NO_SOUND"}, s["warnings"])

        # 58. dry-run with --out checks the output paths too
        o58 = os.path.join(tmp, "o58")
        os.makedirs(o58)
        sp58 = os.path.join(o58, "windows.json")
        write_shots(sp58, [{"id": "A", "start": 3, "end": 6}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp58, "--out", o58, "--dry-run"])
        check("dry-run output over shots JSON exit 2", rc == 2, (rc, err[-200:]))

        # 59. a line of a few samples is kept: a 0.4 ms sound, and a start 0.14 ms before the sound ends
        c59 = os.path.join(tmp, "short59.wav")
        write_pcm(c59, [16384 if 96000 <= i < 96019 else 0 for i in range(4 * SR)], SR)
        rc, rep, err, pcm = cut(tmp, "o59", c59, [{"id": "A", "start": 1.5, "end": 2.5}], ["--pre-keep", "0", "--tail", "0"])
        s = by_id(rep)["A"] if rep else {}
        check("0.4 ms line: sound kept, no NO_SOUND", rep and "NO_SOUND" not in codes(s) and abs_peak(pcm["A"]) > 0,
              rep and (s["warnings"], abs_peak(pcm["A"])))
        c59b = os.path.join(tmp, "end59.wav")
        write_pcm(c59b, [16384 if 96000 <= i < 144000 else 0 for i in range(5 * SR)], SR)
        rc, rep, err, pcm = cut(tmp, "o59b", c59b, [{"id": "B", "start": 2.99986, "end": 3.5}],
                                ["--search", "0", "--pre-keep", "0", "--tail", "0"])
        s = by_id(rep)["B"] if rep else {}
        check("start 0.14 ms before the sound end: sound kept", rep and "NO_SOUND" not in codes(s) and abs_peak(pcm["B"]) > 0,
              rep and (s["warnings"], abs_peak(pcm["B"])))

        # 60. 0.50002 s of silence before the word: the window opens at or after the previous sound's end
        c60 = os.path.join(tmp, "lead60.wav")
        write_pcm(c60, [16384 if (48000 <= i < 96022 or 120023 <= i < 240000) else 0 for i in range(6 * SR)], SR)
        rc, rep, err = dry(tmp, c60, [{"id": "L", "start": 2.5, "end": 4.0}])
        s = rep["shots"][0]
        check("0.50002 s silence: lead in silence, shortened",
              s["lead_silent_in_source"] is True and "LEAD_SHORTENED" in codes(s) and "NO_LEAD_SILENCE" not in codes(s)
              and to_index(s["window_start"], SR) >= 96022, s)

        # 61. cutting continuous sound at a time between ms: each shot keeps exactly its own samples
        r61 = os.path.join(tmp, "ramp61.wav")
        v61 = [1000 + (i % 30000) for i in range(8 * SR)]
        write_pcm(r61, v61, SR)
        rc, rep, err, pcm = cut(tmp, "o61", r61, [{"id": "A", "start": 2, "end": 5.0004},
                                                  {"id": "B", "start": 5.0004, "end": 6}], ["--fade", "0"])
        if rep:
            r = by_id(rep)
            cut61 = math.ceil(5.0004 * SR)  # 240020: first sample at or after 5.0004 s
            wa, wb = to_index(r["A"]["window_start"], SR), to_index(r["B"]["window_start"], SR)
            da, db = pcm["A"][0], pcm["B"][0]
            check("A keeps its last sample before 5.0004 s and nothing after",
                  da[cut61 - 1 - wa] == v61[cut61 - 1] and da[cut61 - wa] == 0, (da[cut61 - 2 - wa:cut61 + 1 - wa]))
            check("B starts at the first sample at or after 5.0004 s",
                  db[cut61 - wb] == v61[cut61] and db[cut61 - 1 - wb] == 0, (db[cut61 - 2 - wb:cut61 + 1 - wb]))
        else:
            check("ms-between cut renders", False, err[-300:])

        # 62. the JSON gives the sample rate and each boundary as a sample number; seconds are sample / rate
        rc, rep, err = dry(tmp, c44, [{"id": "K", "start": 5.00051, "end": 6.00049}])
        s = rep["shots"][0]
        smp = s.get("samples", {})
        check("JSON sample rate and sample numbers", rep.get("sample_rate") == 44100 and smp and all(
            smp[k] == to_index(s[k], 44100) and abs(s[k] - smp[k] / 44100) < 1e-6
            for k in ("window_start", "window_end", "keep_from", "keep_to", "first_sound", "line_end")), (rep.get("sample_rate"), s))

        # 63. a 1 ms shot inside another: its range is shown as given, not as an empty "2.50-2.50s"
        rc, rep, err = dry(tmp, c56, [{"id": "A", "start": 2, "end": 3}, {"id": "B", "start": 2.5, "end": 2.501}])
        msgs = " ".join(w["message"] for s_ in rep["shots"] for w in s_["warnings"])
        check("1 ms range not shown as zero length",
              "OVERLAP_LINES" in codes(rep["shots"][0]) and not re.search(r"(\d+\.\d+)-\1s", msgs), msgs)

        # Tests 64 and up cover lipsync-audio/r5.

        # 64. ffmpeg decoding errors with exit 0 (damaged AAC frames drop samples) are a DECODE_ERRORS warning
        good64, bad64 = os.path.join(tmp, "good64.aac"), os.path.join(tmp, "bad64.aac")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc=0.5*sin(2*PI*440*t):s=48000:d=2", "-c:a", "aac", "-f", "adts", good64], check=True)
        raw64 = bytearray(open(good64, "rb").read())
        frames64, pos64 = [], 0
        while pos64 + 7 <= len(raw64):
            n64 = ((raw64[pos64 + 3] & 3) << 11) | (raw64[pos64 + 4] << 3) | (raw64[pos64 + 5] >> 5)
            frames64.append((pos64, n64))
            pos64 += n64
        for p64, n64 in frames64[20:30]:  # keep the 7-byte headers, fill the payloads
            raw64[p64 + 7:p64 + n64] = b"\xff" * (n64 - 7)
        with open(bad64, "wb") as f:
            f.write(raw64)
        rc, rep, err = dry(tmp, good64, [{"id": "A", "start": 0.5, "end": 1.0}])
        check("intact AAC: exit 0", rc == 0, (rc, err[-200:]))
        rc, rep, err = dry(tmp, bad64, [{"id": "A", "start": 0.5, "end": 1.0}])
        # r7: ffmpeg's decoding error lines are a warning (DECODE_ERRORS), not a stop, because the lines also
        # appear for junk after the last frame where no sample is lost (tests 69 and 70). The lines keep the
        # damaged-AAC case visible, and an ffmpeg exit code other than 0 still stops with exit 2 (test 55).
        rep64 = rep
        top64 = {w["code"] for w in (rep64 or {}).get("warnings", [])}
        check("AAC with undecodable frames: exit 0 and DECODE_ERRORS warning",
              rc == 0 and top64 == {"DECODE_ERRORS"} and rep64["warning_count"] >= 1
              and "WARN - DECODE_ERRORS" in err, (rc, top64, err[-300:]))
        check("DECODE_ERRORS message names the vocal file and carries an error line",
              rep64 and "vocal bad64.aac" in rep64["warnings"][0]["message"]
              and "Error decoding" in rep64["warnings"][0]["message"], rep64 and rep64.get("warnings"))
        rc, rep, err = dry(tmp, good64, [{"id": "A", "start": 0.5, "end": 1.0}])
        check("intact AAC: no file-level warnings key", rc == 0 and "warnings" not in rep, (rc, rep and rep.get("warnings")))
        sp64 = os.path.join(tmp, "s64.json")
        write_shots(sp64, [{"id": "A", "start": 0.5, "end": 1.0}])
        rc, out, err = run_tool(["--vocal", a1, "--shots", sp64, "--mix", bad64, "--dry-run"])
        rep64m = json.loads(out) if rc == 0 else None
        check("--mix with undecodable frames: exit 0 and DECODE_ERRORS for the mix",
              rc == 0 and rep64m and "mix bad64.aac" in rep64m["warnings"][0]["message"], (rc, err[-200:]))

        # 65. --search is a maximum distance: converted to samples it rounds down
        c65 = os.path.join(tmp, "search65.wav")
        write_pcm(c65, [12000 if 8000 <= i < 24000 else 0 for i in range(32000)], 8000)
        for search, first in (("0.00095", 8008), ("0.001", 8000)):  # 7.6 samples: no; 8 samples: yes
            rc, rep, err, pcm = cut(tmp, "o65_" + search, c65, [{"id": "A", "start": 1.001, "end": 2}],
                                    ["--search", search, "--fade", "0", "--pre-keep", "0"])
            s = by_id(rep)["A"] if rep else {}
            ws65 = s["samples"]["window_start"] if rep else 0
            d65 = pcm["A"][0] if rep else []
            check(f"--search {search}: first sound at {first}", rep and s["samples"]["first_sound"] == first,
                  rep and s["samples"])
            if first == 8008:
                check("--search 0.00095: the 8 samples before the given start are silent",
                      rep and all(d65[i - ws65] == 0 for i in range(8000, 8008)) and d65[8008 - ws65] == 12000,
                      rep and d65[8000 - ws65:8010 - ws65])

        # 66. --min-silence is a minimum length: converted to samples it rounds up
        c66 = os.path.join(tmp, "minsil66.wav")
        write_pcm(c66, [12000 if (8000 <= i < 16000 or 17600 <= i < 21600) else 0 for i in range(32000)], 8000)
        for ms, line_end in (("0.20005", 21600), ("0.2", 16000)):  # gap 1600 samples; 1600.4 needed: no; 1600: yes
            rc, rep, err, pcm = cut(tmp, "o66_" + ms, c66, [{"id": "A", "start": 1, "end": 2}],
                                    ["--min-silence", ms, "--fade", "0", "--tail", "0"])
            s = by_id(rep)["A"] if rep else {}
            ws66 = s["samples"]["window_start"] if rep else 0
            d66 = pcm["A"][0] if rep else []
            check(f"--min-silence {ms}: line_end {line_end}", rep and s["samples"]["line_end"] == line_end,
                  rep and s["samples"])
            if line_end == 21600:
                check("--min-silence 0.20005: the sound after the short gap is kept",
                      rep and d66[17600 - ws66] == 12000, rep and d66[17598 - ws66:17602 - ws66])

        # 67. JSON booleans and strings are not times
        for label, shot in (("true start", {"id": "A", "start": True, "end": 2}),
                            ("false start", {"id": "A", "start": False, "end": 2}),
                            ("true end", {"id": "A", "start": 0.5, "end": True}),
                            ("string start", {"id": "A", "start": "1", "end": 2}),
                            ("string end", {"id": "A", "start": 0.5, "end": "2"}),
                            ("true lead", {"id": "A", "start": 1, "end": 2, "lead": True}),
                            ("string lead", {"id": "A", "start": 1, "end": 2, "lead": "0.7"})):
            rc, rep, err = dry(tmp, c65, [shot])
            check(f"{label}: exit 2", rc == 2 and "finite number" in err, (rc, err[-200:]))
        rc, rep, err = dry(tmp, c65, [{"id": "A", "start": 1, "end": 2, "lead": 0.7}])
        check("numbers are still accepted", rc == 0, (rc, err[-200:]))

        # 68. no sound before the first word: the window may open as far back as the lead asks (no 0.05 s margin)
        c68 = os.path.join(tmp, "start68.wav")
        write_pcm(c68, [16384 if 34560 <= i < 144000 else 0 for i in range(6 * SR)], SR)  # first sound at 0.72 s
        rc, rep, err = dry(tmp, c68, [{"id": "A", "start": 0.5, "end": 2.5}])
        s = rep["shots"][0]
        check("first sound at 0.72 s: lead 0.7, window opens at 0.02 s, no LEAD_SHORTENED",
              s["samples"]["window_start"] == 960 and abs(s["lead_s"] - 0.7) < 1e-9 and codes(s) == set(), s)
        rc, rep, err = dry(tmp, c68, [{"id": "A", "start": 0.4, "end": 2.5, "lead": 0.8}])
        s = rep["shots"][0]
        check("first sound at 0.72 s, lead 0.8: shortened to the 0.72 s that exist", "LEAD_SHORT" not in codes(s)
              and s["samples"]["window_start"] == 0 and "LEAD_SHORTENED" in codes(s), s)

        # Tests 69 and up cover lipsync-audio/r7.

        # 69. junk bytes after the last MP3 frame: ffmpeg prints "Header missing" and exits 0 with every
        #     sample of the audio; the run goes on with a DECODE_ERRORS warning
        m69 = os.path.join(tmp, "junk69.mp3")
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                        "aevalsrc=0.5*sin(2*PI*440*t):s=44100:d=2", "-c:a", "libmp3lame", m69], check=True)
        with open(m69, "ab") as f:
            f.write(b"\x00\xff\x13\x37" * 50)
        rc, rep, err = dry(tmp, m69, [{"id": "A", "start": 0.5, "end": 1.0}])
        check("MP3 with trailing junk: exit 0, DECODE_ERRORS, shot planned",
              rc == 0 and rep and [w["code"] for w in rep.get("warnings", [])] == ["DECODE_ERRORS"]
              and "Header missing" in rep["warnings"][0]["message"] and rep["duration_s"] > 1.9
              and rep["warning_count"] >= 1, (rc, err[-300:]))

        # 70. a WAV whose data ends in half a frame: "Invalid PCM packet", exit 0, all whole frames kept
        w70 = os.path.join(tmp, "half70.wav")
        pcm70 = struct.pack("<h", 12000) * (SR * 2 * 2) + b"\x01\x02"  # 2 s stereo + 2 stray bytes
        hdr70 = (b"RIFF" + struct.pack("<I", 36 + len(pcm70)) + b"WAVEfmt " +
                 struct.pack("<IHHIIHH", 16, 1, 2, SR, SR * 4, 4, 16) + b"data" + struct.pack("<I", len(pcm70)))
        with open(w70, "wb") as f:
            f.write(hdr70 + pcm70)
        rc, rep, err = dry(tmp, w70, [{"id": "A", "start": 0.5, "end": 1.0}])
        check("WAV with half a frame at the end: exit 0, DECODE_ERRORS, full duration",
              rc == 0 and rep and [w["code"] for w in rep.get("warnings", [])] == ["DECODE_ERRORS"]
              and "Invalid PCM packet" in rep["warnings"][0]["message"] and rep["duration_s"] == 2.0
              and rep["warning_count"] == len(rep["warnings"]) + sum(len(s_["warnings"]) for s_ in rep["shots"]),
              (rc, rep and rep.get("duration_s"), err[-300:]))
        sp70 = os.path.join(tmp, "s70.json")
        write_shots(sp70, [{"id": "A", "start": 0.5, "end": 1.0}])
        rc, out, err = run_tool(["--vocal", w70, "--shots", sp70, "--out", os.path.join(tmp, "o70")])
        check("half-frame WAV renders: exit 0, windows.json has the warning",
              rc == 0 and "DECODE_ERRORS" in open(os.path.join(tmp, "o70", "windows.json"), encoding="utf-8").read()
              and "WARN - DECODE_ERRORS" in err, (rc, err[-300:]))

        # 71. a NO_SOUND shot keeps the 0.05 s margin of the lead rule; only a shot with a line and no sound
        #     before it may open the window at onset - lead (test 68). Same shot and options as the report:
        #     first sound at 4.5 s, shot 0.72-3.94 s, default options.
        c71 = os.path.join(tmp, "nosound71.wav")
        write_pcm(c71, [16384 if 216000 <= i < 288000 else 0 for i in range(8 * SR)], SR)  # sound 4.5-6.0 s
        shots71 = [{"id": "A", "start": 0.72, "end": 3.94}]
        rc, rep, err = dry(tmp, c71, shots71, ["--mix", c71])
        s = rep["shots"][0]
        check("NO_SOUND shot: window 0.05-4.05 s (4 s), warning NO_SOUND only",
              s["samples"]["window_start"] == 2400 and s["samples"]["window_end"] == 194400 and s["length_s"] == 4
              and codes(s) == {"NO_SOUND"}, s)
        mix_input71 = os.path.join(tmp, "mix71.wav")
        samples71 = [12000 if i < 2400 else (6000 if i < 4800 else 0) for i in range(8 * SR)]
        write_pcm(mix_input71, samples71, SR)
        rc, out71, err = run_tool(["--vocal", c71, "--shots", write_shots_path(tmp, "s71.json", shots71),
                                   "--mix", mix_input71, "--out", os.path.join(tmp, "o71")])
        mix71, _ = read_wav(os.path.join(tmp, "o71", "A_mix.wav"))
        check("NO_SOUND shot: --mix starts at sample 2400",
              rc == 0 and list(mix71) == samples71[2400:2400 + 4 * SR], (rc, len(mix71), err[-200:]))

        # 72. ONSET_FAR uses the search distance as a strict maximum.
        c72 = os.path.join(tmp, "onset72.wav")
        write_pcm(c72, [12000 if 2 * SR <= i < 3 * SR else 0 for i in range(5 * SR)], SR)
        for start, expected in ((0.99, True), (1.001, False)):
            rc, rep, err = dry(tmp, c72, [{"id": "A", "start": start, "end": 3}], ["--search", "1"])
            check(f"ONSET_FAR start {start}: {expected}", rc == 0 and rep and
                  (("ONSET_FAR" in codes(rep["shots"][0])) == expected), (rc, err[-200:]))

        # 73. Different ids can collide after file-name conversion.
        sp73 = write_shots_path(tmp, "s73.json", [{"id": "a!", "start": 1, "end": 2},
                                                   {"id": "a?", "start": 2, "end": 3}])
        rc, out, err = run_tool(["--vocal", c72, "--shots", sp73, "--dry-run"])
        check("converted id collision names both ids and file", rc == 2 and "a!" in err and "a?" in err
              and "a__vocal.wav" in err and "file names ignore case" not in err, (rc, err))
        # 74. A capped window must retain at least one frame of the shot's sound.
        c74 = os.path.join(tmp, "window74.wav")
        write_pcm(c74, [12000 if 20 * SR <= i < 21 * SR else 0 for i in range(25 * SR)], SR)
        shots74 = [{"id": "A", "start": 20, "end": 21, "lead": 16}]
        for mode in ("dry", "render"):
            if mode == "dry":
                rc, rep, err = dry(tmp, c74, shots74, ["--fade", "0"])
            else:
                rc, rep, err, _ = cut(tmp, "o74", c74, shots74, ["--fade", "0"])
            check(f"empty line window {mode}: input error and advice", rc == 2 and
                  all(x in err for x in ("shot A", "16", "20.000", "4.000", "19.000", "Reduce", "split")), (rc, err))
        edge74 = [{"id": "A", "start": 20, "end": 21, "lead": 15 - 1 / SR}]
        rc, rep, err, pcm = cut(tmp, "o74edge", c74, edge74, ["--fade", "0"])
        check("one sound frame retained: success and TOO_LONG", rc == 0 and rep and
              "TOO_LONG" in codes(rep["shots"][0]) and abs_peak(pcm["A"]) > 0 and
              rep["shots"][0]["samples"]["window_end"] == 20 * SR + 1, (rc, err))
        rc, rep, err = dry(tmp, c74, [{"id": "S", "start": 10, "end": 11, "lead": 16}])
        check("empty original line: NO_SOUND unchanged", rc == 0 and rep and
              codes(rep["shots"][0]) == {"NO_SOUND"}, (rc, err))

        # 75. The cap leaves only the first frame of the line, inside a short silence joined to sound.
        c75 = os.path.join(tmp, "window75.wav")
        onset75 = 20 * SR
        gap75 = SR // 20
        samples75 = [12000 if onset75 - gap75 <= i < onset75 or onset75 + gap75 <= i < 21 * SR else 0
                     for i in range(25 * SR)]
        write_pcm(c75, samples75, SR)
        shots75 = [{"id": "A", "start": 20, "end": 21, "lead": 15 - 1 / SR}]
        sp75 = write_shots_path(tmp, "s75.json", shots75)
        opts75 = ["--search", "0", "--fade", "0"]
        for mode, extra in (("render", []), ("dry-run", ["--dry-run"])):
            out75 = os.path.join(tmp, f"o75-{mode}")
            rc, _, err = run_tool(["--vocal", c75, "--shots", sp75, "--out", out75] + opts75 + extra)
            exists = os.path.exists(out75)
            check(f"capped window keeps only merged silence ({mode}): input error and no output",
                  rc == 2 and all(x in err for x in ("ERROR: shot A", "contains no line sound",
                                                     "Reduce the lead or split the shot"))
                  and not exists, (rc, err, exists))

        samples75[onset75] = 12000
        write_pcm(c75, samples75, SR)
        rc, rep, err, pcm = cut(tmp, "o75edge", c75, shots75, opts75)
        check("capped window keeps the first sound frame: success and TOO_LONG", rc == 0 and rep and
              "TOO_LONG" in codes(rep["shots"][0]) and abs_peak(pcm["A"]) == 12000 and
              rep["shots"][0]["samples"]["window_end"] == onset75 + 1, (rc, err))

        # 76. At 96 kHz, the default fade can round the last retained sound to zero at the 15 s cap.
        c76 = os.path.join(tmp, "window76.wav")
        sr76 = 96000
        samples76 = [12000 if 1776000 <= i < 1920000 or 1924800 <= i < 2016000 else 0
                     for i in range(22 * sr76)]
        samples76[1920000] = 582
        write_pcm(c76, samples76, sr76)
        shots76 = [{"id": "A", "start": 20, "end": 21, "lead": 15 - 4000 / sr76}]
        cap_advice = ("window is capped at 15s", "Reduce the lead or split the shot")
        check_rejected_line(tmp, "D capped fade", c76, shots76, [],
                            ("shot A", "first sound 20.000000s", "window 5.041667-20.041667s") + cap_advice)

        # 77. A shorter fade can leave one nonzero sample below the source threshold after rounding.
        c77 = os.path.join(tmp, "window77.wav")
        samples77 = [12000 if 964800 <= i < 1008000 else 0 for i in range(25 * SR)]
        samples77[20 * SR] = 327
        write_pcm(c77, samples77, SR)
        shots77 = [{"id": "A", "start": 20, "end": 21, "lead": 14.94}]
        opts77 = ["--noise", "-40", "--pre-keep", "0"]
        check_rejected_line(tmp, "single sample capped fade", c77, shots77, opts77 + ["--fade", "0.02"],
                            ("shot A", "first sound 20.000000s", "window 5.060000-20.060000s") + cap_advice)
        for fade77, peak77 in (("0", 327), ("0.005", 1)):
            extra77 = opts77 + ["--fade", fade77]
            rc, rep, err = dry(tmp, c77, shots77, extra77)
            check(f"single sample --fade {fade77} (dry-run): success and TOO_LONG",
                  rc == 0 and rep and "TOO_LONG" in codes(rep["shots"][0]), (rc, err))
            rc, rep, err, pcm = cut(tmp, f"o77-{fade77}", c77, shots77, extra77)
            check(f"single sample --fade {fade77} (render): success, TOO_LONG and peak {peak77}",
                  rc == 0 and rep and "TOO_LONG" in codes(rep["shots"][0]) and abs_peak(pcm["A"]) == peak77,
                  (rc, err, abs_peak(pcm["A"]) if pcm else None))

        # 78. Fade rounding can remove a whole line even when the window is shorter than 15 s.
        c78 = os.path.join(tmp, "window78.wav")
        samples78 = [0] * (10 * SR)
        samples78[5 * SR] = 327
        write_pcm(c78, samples78, SR)
        check_rejected_line(tmp, "E uncapped fade", c78, [{"id": "A", "start": 4.5, "end": 6}], opts77,
                            ("shot A", "first sound 5.000000s", "window 4.300000-8.300000s",
                             "fade rounds", "Reduce --fade"), cap_advice)

        # 79. A short below-threshold gap is detected as part of a sound interval.
        c79 = os.path.join(tmp, "window79.wav")
        samples79 = [12000 if 10 * SR <= i < 12 * SR or 583200 <= i < 14 * SR
                     else 100 if 12 * SR <= i < 583200 else 0 for i in range(16 * SR)]
        write_pcm(c79, samples79, SR)
        check_rejected_line(tmp, "F below threshold", c79, [{"id": "A", "start": 12.02, "end": 12.10}], [],
                            ("shot A", "first sound 12.020000s", "window 11.320000-15.320000s",
                             "noise threshold", "Check the shot times", "--noise", "--min-silence"), cap_advice)

        # 80. A later invalid shot must stop the run before any earlier valid shot is written.
        shots80 = [{"id": "B", "start": 18.5, "end": 19}] + shots76
        check_rejected_line(tmp, "invalid second shot", c76, shots80, [], ("shot A",) + cap_advice)
        # 81. A capped line can lose its only qualifying sample to the fade, not the cap.
        c81 = os.path.join(tmp, "window81.wav")
        samples81 = [0] * 964800
        samples81[960000] = 327
        write_pcm(c81, samples81, SR)
        shots81 = [{"id": "A", "start": 20, "end": 20.1, "lead": 14.94}]
        check_rejected_line(tmp, "capped fade without cut sound", c81, shots81,
                            opts77 + ["--fade", "0.02"], ("fade rounds", "Reduce --fade"), cap_advice)
    except Exception as exc:  # report as failure, still clean up
        check("unexpected exception", False, repr(exc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        check("temp removed", not os.path.exists(tmp))
    print(f"RESULT pass={passed} fail={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
