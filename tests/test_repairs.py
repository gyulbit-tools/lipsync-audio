import array
import base64
import contextlib
import errno
import gc
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.environ.get('LIPSYNC_TEST_TOOL', os.path.join(ROOT, 'scripts', 'lipsync_audio.py'))
spec = importlib.util.spec_from_file_location('lipsync_audio', TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
defer_output_signals = getattr(tool, '_defer_output_signals', None) or tool._defer_sigint


class RepairTests(unittest.TestCase):
    def test_r7_json_encodings(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'shots.json')
            data = json.dumps([{'id': '후렴', 'start': 1, 'end': 2}], ensure_ascii=False)
            for encoding in ('utf-8', 'utf-8-sig', 'utf-16'):
                with self.subTest(encoding=encoding):
                    path.write_bytes(data.encode(encoding))
                    self.assertEqual(tool.load_shots(str(path))[0]['id'], '후렴')

    def test_r7_input_vocal_not_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, 'out')
            out.mkdir()
            vocal = out / 'song_vocal.wav'
            self._write_warning_fixture(vocal, [0] * 8000 + [12000] * 8000)
            shots = Path(tmp, 'shots.json')
            shots.write_text('[{"id":"A","start":1,"end":2}]', encoding='utf-8')
            old = out / 'old_vocal.wav'
            old.touch()
            result = self._cut(['--vocal', str(vocal), '--shots', str(shots), '--out', str(out), '--dry-run'])
            self.assertEqual(result.returncode, 0, result.stderr)
            warning = next(w['message'] for w in json.loads(result.stdout)['warnings'] if w['code'] == 'STALE_VOCAL')
            self.assertIn('old_vocal.wav', warning)
            self.assertNotIn('song_vocal.wav', warning)

    def test_r7_source_end_limits_tail(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as tmp:
                audio, shots, out = (Path(tmp, x) for x in ('v.wav', 'shots.json', 'out'))
                self._write_warning_fixture(audio, [0] * (2 * rate) + [12000] * (33 * rate // 10), rate)
                shots.write_text('[{"id":"A","start":2,"end":5.3}]', encoding='utf-8')
                result = self._cut(['--vocal', str(audio), '--mix', str(audio), '--shots', str(shots), '--out', str(out), '--search', '0'])
                self.assertEqual(result.returncode, 0, result.stderr)
                shot = json.loads((out / 'windows.json').read_text(encoding='utf-8'))['shots'][0]
                self.assertEqual(shot['samples']['keep_to'], 53 * rate // 10)
                self.assertEqual(shot['length_s'], 4)
                for name in ('A_vocal.wav', 'A_mix.wav'):
                    with wave.open(str(out / name), 'rb') as wav:
                        self.assertEqual(wav.getnframes(), 4 * rate)

    def test_r7_stereo_channels_and_warning(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as tmp:
                audio, shots, out = (Path(tmp, x) for x in ('v.wav', 'shots.json', 'out'))
                pcm = array.array('h', [0, 0]) * (4 * rate)
                for frame in range(rate, 2 * rate): pcm[2 * frame + 1] = 9000
                for frame in range(2 * rate, 3 * rate): pcm[2 * frame] = -7000
                with wave.open(str(audio), 'wb') as wav:
                    wav.setparams((2, 2, rate, 0, 'NONE', 'not compressed'))
                    wav.writeframes(pcm.tobytes())
                shots.write_text('[{"id":"A","start":1,"end":1.5},{"id":"B","start":2,"end":3}]', encoding='utf-8')
                result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--out', str(out), '--search', '0', '--fade', '0'])
                self.assertEqual(result.returncode, 0, result.stderr)
                report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
                a = report['shots'][0]
                warning = next(w['message'] for w in a['warnings'] if w['code'] == 'OTHER_LINE_IN_WINDOW')
                self.assertIn('2.000-3.000s', warning)
                for shot, frame, expected in ((a, rate + rate // 4, (0, 9000)), (report['shots'][1], 2 * rate + rate // 2, (-7000, 0))):
                    with wave.open(str(out / shot['vocal_file']), 'rb') as wav:
                        self.assertEqual(wav.getnchannels(), 2)
                        wav.setpos(frame - shot['samples']['window_start'])
                        self.assertEqual(tuple(array.array('h', wav.readframes(1))), expected)
                with wave.open(str(out / a['vocal_file']), 'rb') as wav:
                    wav.setpos(2 * rate - a['samples']['window_start'])
                    self.assertEqual(wav.readframes(rate), bytes(4 * rate))

    def test_r7_lead_window_and_guidance(self):
        rate = 48000
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            self._write_warning_fixture(audio, [0] * (2 * rate) + [12000] * (143 * rate // 10), rate)
            for lead, cut in ((0.7, False), (0.8, True)):
                shots.write_text(json.dumps([{'id': 'A', 'start': 2, 'end': 16.3, 'lead': lead}]), encoding='utf-8')
                result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run', '--search', '0'])
                self.assertEqual(result.returncode, 0, result.stderr)
                shot = json.loads(result.stdout)['shots'][0]
                self.assertEqual('TOO_LONG' in {w['code'] for w in shot['warnings']}, cut)
                if cut:
                    self.assertEqual(shot['samples']['line_end'] - shot['samples']['window_end'], rate // 10)
                    self.assertIn('4800 samples beyond', next(w['message'] for w in shot['warnings'] if w['code'] == 'TOO_LONG'))
        self.assertIn('15 s - actual lead_s', Path(ROOT, 'SKILL.md').read_text(encoding='utf-8'))

    def test_r7_documented_encoding_and_kept_margins(self):
        for name in ('README.md', 'README.ko.md', 'SKILL.md'):
            text = Path(ROOT, name).read_text(encoding='utf-8')
            displayed = text.split('```json\n', 1)[1].split('\n```', 1)[0]
            saved = re.search(r"\$json = @'\n(.*?)\n'@", text, re.DOTALL)
            self.assertIsNotNone(saved, name)
            self.assertEqual(json.loads(saved.group(1)), json.loads(displayed), name)
            self.assertIn('Out-File -LiteralPath .\\shots.json -Encoding UTF8 -NoClobber', text)
            self.assertIn('[keep_from, keep_to)', text)
            self.assertTrue('first four' in text or '처음 네' in text)
        for name in ('README.md', 'README.ko.md'):
            self.assertIn('-Raw -Encoding UTF8 | ConvertFrom-Json', Path(ROOT, name).read_text(encoding='utf-8'))

    def test_r8_shot_end_and_precision(self):
        rate = 48000
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            self._write_warning_fixture(audio, [0] * rate + [12000] * rate + [0] * (rate * 7 // 2), rate)
            shots.write_text('[{"id":"A","start":1,"end":7}]', encoding='utf-8')
            result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run'])
            self.assertEqual(result.returncode, 0, result.stderr)
            warnings = json.loads(result.stdout)['shots'][0]['warnings']
            self.assertTrue(any(w['code'] == 'PAST_END' and 'shot end' in w['message'] for w in warnings))
            shots.write_text('[{"id":"A","start":1,"end":5.5}]', encoding='utf-8')
            result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run'])
            warnings = json.loads(result.stdout)['shots'][0]['warnings']
            self.assertFalse(any('shot end' in w['message'] for w in warnings))

    def test_r9_reported_duration_is_a_valid_shot_end(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as tmp:
                audio, shots = (Path(tmp, name) for name in ('v.wav', 'shots.json'))
                total = 5 * rate + 1
                self._write_warning_fixture(audio, [0] * rate + [12000] * rate + [0] * (total - 2 * rate), rate)
                args = ['--vocal', str(audio), '--shots', str(shots), '--dry-run']
                shots.write_text('[{"id":"A","start":1,"end":2}]', encoding='utf-8')
                result = self._cut(args)
                self.assertEqual(result.returncode, 0, result.stderr)
                duration = json.loads(result.stdout)['duration_s']
                self.assertGreater(duration, total / rate)
                for end, warns in ((duration, False), (duration + 0.0000001, True), ((total + 0.5) / rate, True)):
                    with self.subTest(end=end):
                        shots.write_text(json.dumps([{'id': 'A', 'start': 1, 'end': end}]), encoding='utf-8')
                        result = self._cut(args)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        shot = json.loads(result.stdout)['shots'][0]
                        self.assertEqual(shot['samples']['given_end'], total + 1)
                        self.assertLess(shot['samples']['window_end'], total)
                        messages = [warning['message'] for warning in shot['warnings']
                                    if warning['code'] == 'PAST_END']
                        self.assertEqual(bool(messages), warns, messages)
                        if warns:
                            self.assertIn('1 sample', messages[0])

    def test_r8_partial_tail_and_padding(self):
        for rate in (44100, 48000):
            with self.subTest(rate=rate), tempfile.TemporaryDirectory() as tmp:
                audio, shots, out = (Path(tmp, n) for n in ('v.wav', 'shots.json', 'out'))
                self._write_warning_fixture(audio, [0] * (2 * rate) + [12000] * (325 * rate // 100) + [300] * (4 * rate // 100), rate)
                shots.write_text('[{"id":"A","start":2,"end":5.25}]', encoding='utf-8')
                result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--out', str(out), '--min-silence', '0.02', '--fade', '0'])
                self.assertEqual(result.returncode, 0, result.stderr)
                shot = json.loads((out / 'windows.json').read_text(encoding='utf-8'))['shots'][0]
                self.assertEqual(shot['samples']['keep_to'], 529 * rate // 100)
                self.assertEqual(shot['length_s'], 4)
                with wave.open(str(out / 'A_vocal.wav'), 'rb') as wav:
                    self.assertEqual(wav.getnframes(), 4 * rate)
                    wav.setpos(527 * rate // 100 - shot['samples']['window_start'])
                    self.assertEqual(array.array('h', wav.readframes(1))[0], 300)
                    wav.setpos(529 * rate // 100 - shot['samples']['window_start'])
                    self.assertEqual(wav.readframes(10), bytes(20))

    def test_r9_partial_tail_trim_boundary(self):
        for rate in (44100, 48000):
            for extra_sample in (0, 1):
                with self.subTest(rate=rate, extra_sample=extra_sample), tempfile.TemporaryDirectory() as tmp:
                    audio, shots, out = (Path(tmp, name) for name in ('v.wav', 'shots.json', 'out'))
                    tail = rate // 20 + round(rate / 1000) + extra_sample
                    pcm = [0] * (2 * rate) + [12000] * (325 * rate // 100) + [300] * tail
                    self._write_warning_fixture(audio, pcm, rate)
                    shots.write_text('[{"id":"A","start":2,"end":5.25}]', encoding='utf-8')
                    result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--out', str(out),
                                        '--min-silence', '0.02', '--fade', '0'])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    shot = json.loads((out / 'windows.json').read_text(encoding='utf-8'))['shots'][0]
                    self.assertEqual(shot['length_s'], 4 + extra_sample)
                    with wave.open(str(out / 'A_vocal.wav'), 'rb') as wav:
                        self.assertEqual(wav.getnframes(), (4 + extra_sample) * rate)

    def test_r8_fmt_parts_boundaries(self):
        rate = 8000
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            shots.write_text('[{"id":"A","start":1,"end":1.2},{"id":"B","start":2,"end":3.2}]', encoding='utf-8')
            for count in (4, 6):
                pcm = [0] * rate + [12000] * (rate // 5) + [0] * (4 * rate // 5)
                pcm += ([12000] * (rate // 10) + [0] * (rate // 10)) * count
                pcm += [0] * (2 * rate)
                self._write_warning_fixture(audio, pcm, rate)
                result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run', '--search', '0', '--tail', '0', '--min-silence', '0.05'])
                self.assertEqual(result.returncode, 0, result.stderr)
                shot = json.loads(result.stdout)['shots'][0]
                message = next(w['message'] for w in shot['warnings'] if w['code'] == 'OTHER_LINE_IN_WINDOW')
                for part in ('2.000-2.100s', '2.200-2.300s', '2.400-2.500s', '2.600-2.700s'):
                    self.assertIn(part, message)
                self.assertNotIn('2.800', message)
                self.assertEqual('(+2 more)' in message, count == 6)

    def test_r8_shortened_lead(self):
        rate = 48000
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            self._write_warning_fixture(audio, [0] * rate + [12000] * rate + [0] * (6 * rate // 10) + [12000] * (144 * rate // 10), rate)
            shots.write_text('[{"id":"A","start":2.6,"end":17,"lead":0.8}]', encoding='utf-8')
            result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run', '--search', '0'])
            self.assertEqual(result.returncode, 0, result.stderr)
            shot = json.loads(result.stdout)['shots'][0]
            self.assertAlmostEqual(shot['lead_s'], 0.55, places=3)
            self.assertNotIn('TOO_LONG', {w['code'] for w in shot['warnings']})

    def test_r8_documentation_contracts(self):
        for name in ('README.md', 'README.ko.md', 'SKILL.md'):
            text = Path(ROOT, name).read_text(encoding='utf-8')
            blocks = re.findall(r'```powershell\n(.*?)```', text, re.DOTALL)
            usage = next(block for block in blocks if '--dry-run' in block)
            self.assertIn('$skillDir = "$env:USERPROFILE\\.claude\\skills\\lipsync-audio"', usage)
            self.assertIn("(Join-Path $skillDir 'scripts\\lipsync_audio.py')", usage)
            def run_block(block):
                script = "$ErrorActionPreference = 'Stop'\nfunction py { $args | ConvertTo-Json -Compress }\n" + block
                encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
                return subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-EncodedCommand', encoded], capture_output=True, text=True)
            result = run_block(usage)
            self.assertEqual(result.returncode, 0, result.stderr)
            expected = str(Path(os.environ['USERPROFILE'], '.claude', 'skills', 'lipsync-audio', 'scripts', 'lipsync_audio.py'))
            self.assertIn(expected, json.loads(result.stdout))
            assignment, rest = usage.split('\n', 1)
            self.assertNotEqual(run_block(rest + '\n' + assignment).returncode, 0)
        self.assertIn('default requested lead', Path(ROOT, 'SKILL.md').read_text(encoding='utf-8'))

    def test_output_collision_checks_do_not_compare_all_pairs(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            opts = SimpleNamespace(vocal=os.path.join(tmp, 'v.wav'), shots=os.path.join(tmp, 'shots.json'),
                                   mix=os.path.join(tmp, 'mix.wav'), out=os.path.join(tmp, 'new'))
            shots = [{'file_id': f'{i:03}'} for i in range(50)]
            with mock.patch.object(tool, 'same_file', wraps=tool.same_file) as compare:
                tool.check_output_paths(opts, shots)
            self.assertLessEqual(compare.call_count, 4 * (1 + 2 * len(shots)))

    def test_stale_vocal_scan_does_not_compare_all_pairs(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = self._output_args(tmp)
            out = Path(tmp, 'out')
            out.mkdir()
            count = 50
            leftovers = [out / f'old{i:02}_vocal.wav' for i in range(count)]
            for path in leftovers:
                path.touch()
            shots = [{'id': f'new{i:02}', 'start': 1, 'end': 2} for i in range(count)]
            Path(args[3]).write_text(json.dumps(shots), encoding='utf-8')
            stdout, stderr = io.StringIO(), io.StringIO()
            with mock.patch.object(tool, 'same_file', wraps=tool.same_file) as compare, \
                 contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = tool.main(args + ['--out', str(out), '--search', '0', '--dry-run'])
            self.assertEqual(rc, 0, stderr.getvalue())
            warnings = [w['message'] for w in json.loads(stdout.getvalue()).get('warnings', [])
                        if w['code'] == 'STALE_VOCAL']
            self.assertEqual(len(warnings), 1)
            for path in leftovers:
                self.assertIn(repr(path.name), warnings[0])
            self.assertEqual(set(out.iterdir()), set(leftovers))
            self.assertLessEqual(compare.call_count, 2 * (1 + count))

    def test_output_path_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            not_dir = Path(tmp, 'file')
            not_dir.write_text('keep', encoding='utf-8')
            out = Path(tmp, 'out')
            out.mkdir()
            (out / 'windows.json').mkdir()
            for destination in ('', str(not_dir), str(not_dir / 'child'), str(out)):
                for flags in ([], ['--dry-run']):
                    result = self._cut(base + ['--out', destination] + flags)
                    self.assertEqual(result.returncode, 2, (destination, flags, result.stderr))
                    self.assertFalse((out / 'A_vocal.wav').exists())

    def test_minimum_lead_rounds_up_at_odd_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp, 'v.wav')
            with wave.open(str(audio), 'wb') as w:
                w.setparams((1, 2, 11025, 0, 'NONE', 'not compressed'))
                w.writeframes((array.array('h', [0]) * 22050 + array.array('h', [12000]) * 22050).tobytes())
            shots = Path(tmp, 'shots.json')
            shots.write_text('[{"id":"A","start":2,"end":3}]', encoding='utf-8')
            for lead_args in (['--lead', '0.5'], []):
                if not lead_args:
                    shots.write_text('[{"id":"A","start":2,"end":3,"lead":0.5}]', encoding='utf-8')
                result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run'] + lead_args)
                self.assertEqual(result.returncode, 0, result.stderr)
                shot = json.loads(result.stdout)['shots'][0]
                self.assertGreaterEqual(shot['samples']['first_sound'] - shot['samples']['window_start'], 5513)

    @unittest.skipUnless(os.name == 'nt', 'Windows executable search')
    def test_windows_rejects_batch_wrappers(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'ffmpeg.CMD').touch()
            with mock.patch.dict(os.environ, {'PATH': tmp, 'PATHEXT': '.CMD;.EXE'}):
                with self.assertRaises(tool.InputError):
                    tool.find_tool('ffmpeg')
                Path(tmp, 'ffmpeg.EXE').touch()
                self.assertEqual(os.path.normcase(tool.find_tool('ffmpeg')),
                                 os.path.normcase(os.path.join(tmp, 'ffmpeg.EXE')))

    @unittest.skipUnless(os.name == 'nt', 'Windows executable search')
    def test_empty_missing_and_quoted_windows_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.path.join(tmp, 'cwd')
            good = os.path.join(tmp, 'good')
            os.mkdir(cwd)
            os.mkdir(good)
            Path(cwd, 'ffmpeg.EXE').touch()
            Path(good, 'ffmpeg.EXE').touch()
            before = os.getcwd()
            try:
                os.chdir(cwd)
                with mock.patch.dict(os.environ, {'PATHEXT': '.EXE'}, clear=True):
                    for path in [None, '', good + ';']:
                        if path is None:
                            os.environ.pop('PATH', None)
                        else:
                            os.environ['PATH'] = path
                        if path == good + ';':
                            Path(good, 'ffmpeg.EXE').unlink()
                        with self.subTest(path=path), self.assertRaises(tool.InputError):
                            tool.find_tool('ffmpeg')
                    Path(good, 'ffmpeg.EXE').touch()
                    os.environ['PATH'] = '"' + good + '"'
                    self.assertEqual(os.path.normcase(tool.find_tool('ffmpeg')), os.path.normcase(os.path.join(good, 'ffmpeg.EXE')))
            finally:
                os.chdir(before)

    def test_nonstandard_two_channel_mix_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            vocal, mix, shots = [os.path.join(tmp, name) for name in ('vocal.wav', 'mix.wav', 'shots.json')]
            with wave.open(vocal, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 32000).tobytes())
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id': 'A', 'start': 1, 'end': 2}], f)
            subprocess.run([tool.find_tool('ffmpeg'), '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                'aevalsrc=0|0.4*sin(2*PI*80*t):s=8000:c=FC+LFE',
                '-t', '4', '-c:a', 'pcm_s16le', mix], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', vocal,
                '--mix', mix, '--shots', shots, '--dry-run'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn('CHANNEL_LAYOUT', [w['code'] for w in json.loads(p.stdout).get('warnings', [])])
            self.assertIn('BWF time references are not aligned', p.stderr.decode('utf-8'))
            self.assertIn(b'CHANNEL_LAYOUT', p.stderr)

    def test_short_silence_scan_memory(self):
        import tracemalloc
        pcm = array.array('h', [12000]) * 96000
        tracemalloc.start()
        try:
            sounds = tool.find_sounds(pcm, 1, 48000, -35, 0.00002)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(sounds, [(0, 96000)])
        self.assertLess(peak, 1024 * 1024)

    def test_short_pause_guidance(self):
        pcm = array.array('h', [0] * 8000 + [12000] * 3200 + [0] * 800 + [12000] * 4000)
        self.assertEqual(tool.find_sounds(pcm, 1, 8000, -25, 0.2)[0][0], 8000)
        self.assertEqual(tool.find_sounds(pcm, 1, 8000, -35, 0.08)[1][0], 12000)
        self.assertIn('reduce `--min-silence`', (Path(ROOT) / 'SKILL.md').read_text(encoding='utf-8'))
        self.assertIn('reduce `--min-silence`', (Path(ROOT) / 'README.md').read_text(encoding='utf-8'))
        self.assertIn('`--min-silence`를 줄', (Path(ROOT) / 'README.ko.md').read_text(encoding='utf-8'))

    def test_existing_output_hard_link_rejected(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            external = os.path.join(tmp, 'external.wav')
            out = os.path.join(tmp, 'out')
            os.mkdir(out)
            Path(external).write_bytes(b'untouched')
            os.link(external, os.path.join(out, 'A_vocal.wav'))
            opts = SimpleNamespace(vocal=os.path.join(tmp, 'input.wav'), shots=os.path.join(tmp, 'shots.json'),
                                   mix=None, out=out)
            with self.assertRaisesRegex(tool.InputError, 'multiple hard links'):
                tool.check_output_paths(opts, [{'file_id': 'A'}])
            self.assertEqual(Path(external).read_bytes(), b'untouched')
            os.unlink(os.path.join(out, 'A_vocal.wav'))
            tool.check_output_paths(opts, [{'file_id': 'A'}])

    def test_existing_output_symlink_rejected(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            external = Path(tmp, 'external.wav')
            external.write_bytes(b'untouched')
            out = Path(tmp, 'out')
            out.mkdir()
            try:
                os.symlink(str(external), str(out / 'A_vocal.wav'))
            except NotImplementedError as exc:
                self.skipTest(f'symbolic links are unavailable: {exc}')
            except OSError as exc:
                if (exc.errno in (errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP)
                        or getattr(exc, 'winerror', None) in (50, 1314)):
                    self.skipTest(f'cannot create a symbolic link: {exc}')
                raise
            opts = SimpleNamespace(vocal=os.path.join(tmp, 'input.wav'), shots=os.path.join(tmp, 'shots.json'),
                                   mix=None, out=str(out))
            with self.assertRaisesRegex(tool.InputError, 'symbolic link'):
                tool.check_output_paths(opts, [{'file_id': 'A'}])
            self.assertEqual(external.read_bytes(), b'untouched')

    def _output_args(self, tmp):
        audio = Path(tmp, 'input.wav')
        with wave.open(str(audio), 'wb') as w:
            w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            w.writeframes((array.array('h', [12000]) * 32000).tobytes())
        shots = Path(tmp, 'shots.json')
        shots.write_text('[{"id":"A","start":1,"end":2}]', encoding='utf-8')
        return ['--vocal', str(audio), '--shots', str(shots)]

    def _cut(self, args, cwd=None):
        return subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL] + args,
                              cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_relative_out_report_paths_resolve_from_report_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = self._output_args(tmp)
            result = self._cut(args + ['--out', 'out', '--mix', args[1]], cwd=tmp)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = Path(tmp, 'out', 'windows.json')
            shot = json.loads(report.read_text(encoding='utf-8'))['shots'][0]
            for key, name in (('vocal_file', 'A_vocal.wav'), ('mix_file', 'A_mix.wav')):
                with self.subTest(key=key):
                    self.assertEqual(shot[key], name)
                    with wave.open(str(report.parent / shot[key]), 'rb') as wav:
                        self.assertEqual(wav.getnframes(), 4 * wav.getframerate())

    def test_existing_regular_outputs_rejected_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            for name in ('A_vocal.wav', 'A_mix.wav', 'windows.json'):
                for flags in ([], ['--dry-run']):
                    with self.subTest(name=name, flags=flags):
                        out = Path(tmp, name + ('-preview' if flags else '-render'))
                        out.mkdir()
                        existing = out / name
                        existing.write_bytes(b'previous job')
                        result = self._cut(base + ['--out', str(out), '--mix', base[1]] + flags)
                        self.assertEqual(sorted(p.name for p in out.iterdir()), [name])
                        self.assertEqual(existing.read_bytes(), b'previous job')
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn(b'choose a new --out folder or move the existing files yourself',
                                      result.stderr)

    def test_removed_overwrite_options_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            for option in ('--overwrite', '--ov'):
                for mode in ([], ['--dry-run']):
                    with self.subTest(option=option, mode=mode):
                        out = Path(tmp, option + ('-preview' if mode else '-render'))
                        out.mkdir()
                        existing = out / 'A_vocal.wav'
                        existing.write_bytes(b'previous job')
                        result = self._cut(base + ['--out', str(out), option] + mode)
                        self.assertEqual(result.returncode, 2, result.stderr)
                        self.assertIn(b'unrecognized arguments', result.stderr)
                        self.assertEqual(list(out.iterdir()), [existing])
                        self.assertEqual(existing.read_bytes(), b'previous job')

    def test_outputs_created_after_preflight_are_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            preflight = tool.check_output_paths
            for name in ('A_vocal.wav', 'A_mix.wav', 'windows.json'):
                with self.subTest(name=name):
                    out = Path(tmp, name)
                    out.mkdir()
                    late = out / name

                    def create_after_check(opts, shots):
                        preflight(opts, shots)
                        late.write_bytes(b'other process')

                    args = base + ['--out', str(out), '--mix', base[1]]
                    with mock.patch.object(tool, 'check_output_paths', side_effect=create_after_check), \
                         mock.patch('sys.stderr'):
                        self.assertEqual(tool.main(args), 1)
                    self.assertEqual(late.read_bytes(), b'other process')
                    self.assertEqual(list(out.iterdir()), [late])

    def _failure_out(self, tmp, name):
        out = Path(tmp, name)
        out.mkdir()
        keep = out / 'notes.txt'
        keep.write_bytes(b'keep me')
        return out, keep

    @contextlib.contextmanager
    def _failing_wav_write(self, exc, at=2, on_fail=None, after_first=None):
        """WAV write number `at` (1 is A_vocal.wav, 2 is A_mix.wav) writes part of its frames, then raises exc."""
        real = wave.Wave_write.writeframes
        calls = []

        def writeframes(wf, data):
            calls.append(len(data))
            if len(calls) == at:
                real(wf, data[:64])
                if on_fail:
                    on_fail()
                raise exc
            real(wf, data)
            if len(calls) == 1 and after_first:
                after_first()

        with mock.patch.object(wave.Wave_write, 'writeframes', writeframes):
            yield calls

    def _failing_report_write(self, exc):
        """Text files the tool opens for writing take part of the text, then raise exc."""
        real_open = open

        class Partial:
            def __init__(self, file):
                self._file = file

            def __getattr__(self, name):
                return getattr(self._file, name)

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                self._file.close()

            def write(self, text):
                self._file.write(text[:10])
                self._file.flush()
                raise exc

        def fake_open(file, mode='r', *args, **kwargs):
            opened = real_open(file, mode, *args, **kwargs)
            return opened if 'b' in mode or 'r' in mode else Partial(opened)

        return mock.patch.object(tool, 'open', fake_open, create=True)

    def test_write_failure_rolls_back_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            for step in ('mix', 'report'):
                with self.subTest(step=step):
                    out, keep = self._failure_out(tmp, step)
                    args = base + ['--out', str(out), '--mix', base[1]]
                    error = OSError(errno.ENOSPC, 'simulated full disk')
                    stderr = io.StringIO()
                    fail = self._failing_wav_write(error) if step == 'mix' else self._failing_report_write(error)
                    with fail, contextlib.redirect_stderr(stderr):
                        self.assertEqual(tool.main(args), 1)
                    self.assertIn('simulated full disk', stderr.getvalue())
                    self.assertEqual(list(out.iterdir()), [keep])
                    self.assertEqual(keep.read_bytes(), b'keep me')
                    retry = self._cut(args)
                    self.assertEqual(retry.returncode, 0, retry.stderr)
                    self.assertTrue((out / 'windows.json').is_file())

    def test_interrupt_and_memory_error_roll_back_and_propagate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            cases = (('interrupt', KeyboardInterrupt, lambda: self._failing_wav_write(KeyboardInterrupt())),
                     ('memory', MemoryError, lambda: mock.patch.object(tool.json, 'dumps', side_effect=MemoryError)))
            for name, exc_type, fail in cases:
                with self.subTest(name=name):
                    out, keep = self._failure_out(tmp, name)
                    args = base + ['--out', str(out), '--mix', base[1]]
                    with fail(), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(exc_type):
                        tool.main(args)
                    self.assertEqual(list(out.iterdir()), [keep])

    def test_failing_stderr_does_not_stop_rollback(self):
        class FullStream(io.StringIO):
            def write(self, text):
                raise OSError(errno.ENOSPC, 'stderr volume is full')

        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            for linked in (False, True):
                with self.subTest(linked=linked):
                    out, keep = self._failure_out(tmp, f'linked-{linked}')
                    mix, link = out / 'A_mix.wav', Path(tmp, f'link-{linked}.wav')
                    # A second link makes rollback keep the mix and warn; the warning fails, cleanup goes on.
                    on_fail = (lambda: os.link(mix, link)) if linked else None
                    args = base + ['--out', str(out), '--mix', base[1]]
                    with self._failing_wav_write(OSError(errno.ENOSPC, 'simulated full disk'), on_fail=on_fail), \
                         mock.patch('sys.stderr', FullStream()):
                        try:
                            code = tool.main(args)
                        except OSError as exc:
                            code = exc
                    self.assertEqual(sorted(out.iterdir()), sorted([keep] + ([mix] if linked else [])))
                    self.assertEqual(code, 1)
                    if linked:
                        self.assertTrue(link.is_file())

    @unittest.skipUnless(os.name == 'nt', 'POSIX keeps a short window between the check and unlink (README Limits)')
    def test_file_replaced_during_rollback_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'out')
            vocal = out / 'A_vocal.wav'
            replacement = Path(tmp, 'replacement.wav')
            replacement.write_bytes(b'other job')
            armed, attempts = [], []
            real_lstat = os.lstat

            def lstat_then_replace(path, *args, **kwargs):
                result = real_lstat(path, *args, **kwargs)
                if armed and not attempts and Path(path) == vocal:
                    try:
                        os.replace(replacement, vocal)
                        attempts.append('replaced')
                    except OSError:
                        attempts.append('refused')
                return result

            args = base + ['--out', str(out), '--mix', base[1]]
            with self._failing_wav_write(OSError(errno.ENOSPC, 'simulated full disk'), on_fail=lambda: armed.append(1)), \
                 mock.patch.object(tool.os, 'lstat', lstat_then_replace), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tool.main(args), 1)
            kept = vocal if attempts == ['replaced'] else replacement
            self.assertTrue(kept.is_file(), f'the other job was deleted after {attempts}')
            self.assertEqual(kept.read_bytes(), b'other job')
            # The open output denies delete sharing, so the replacement could not land on it.
            self.assertEqual(attempts, ['refused'])

    def test_output_that_cannot_be_verified_is_kept_and_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'out')
            armed = []
            real_fstat = os.fstat

            def failing_fstat(fd):
                if armed:
                    raise OSError(errno.EIO, 'simulated I/O error')
                return real_fstat(fd)

            args = base + ['--out', str(out), '--mix', base[1]]
            stderr = io.StringIO()
            with self._failing_wav_write(OSError(errno.ENOSPC, 'simulated full disk'),
                                         after_first=lambda: armed.append(1)), \
                 mock.patch.object(tool.os, 'fstat', failing_fstat), contextlib.redirect_stderr(stderr):
                self.assertEqual(tool.main(args), 1)
            wavs = [out / 'A_vocal.wav', out / 'A_mix.wav']
            self.assertEqual(sorted(out.iterdir()), sorted([keep] + wavs))
            for path in wavs:
                self.assertIn(f'could not remove incomplete output {path}', stderr.getvalue())

    def test_report_encoding_failure_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            Path(base[3]).write_text('[{"id":"\\ud800","start":1,"end":2}]', encoding='utf-8')
            out, keep = self._failure_out(tmp, 'out')
            args = base + ['--out', str(out), '--mix', base[1]]
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    code = tool.main(args)
                except UnicodeError as exc:
                    code = exc
            self.assertEqual(code, 1)
            self.assertEqual(list(out.iterdir()), [keep])

    def test_rollback_keeps_outputs_it_cannot_identify(self):
        real_fstat = os.fstat

        def no_file_id(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, 0, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size,
                                   st.st_atime, st.st_mtime, st.st_ctime))

        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            for case in ('hard link', 'file id 0'):
                with self.subTest(case=case):
                    out, keep = self._failure_out(tmp, case)
                    vocal, mix = out / 'A_vocal.wav', out / 'A_mix.wav'
                    link = Path(tmp, 'link.wav')
                    args = base + ['--out', str(out), '--mix', base[1]]
                    stderr = io.StringIO()
                    error = OSError(errno.ENOSPC, 'simulated full disk')
                    if case == 'hard link':
                        fail = self._failing_wav_write(error, on_fail=lambda: os.link(vocal, link))
                        patch, expected = contextlib.nullcontext(), [vocal]
                    else:
                        fail = self._failing_wav_write(error)
                        patch, expected = mock.patch.object(tool.os, 'fstat', no_file_id), [vocal, mix]
                    with fail, patch, contextlib.redirect_stderr(stderr):
                        self.assertEqual(tool.main(args), 1)
                    self.assertEqual(sorted(out.iterdir()), sorted([keep] + expected))
                    for path in expected:
                        self.assertIn(f'did not remove changed or unverified output: {path}', stderr.getvalue())

    def test_rollback_cleanup_failure_warns_and_continues(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'out')
            mix = out / 'A_mix.wav'
            real_remove = tool._remove

            def deny_mix(path, fd):
                if Path(path) == mix:
                    raise PermissionError('simulated file in use')
                return real_remove(path, fd)

            args = base + ['--out', str(out), '--mix', base[1]]
            stderr = io.StringIO()
            with self._failing_wav_write(OSError(errno.ENOSPC, 'simulated full disk')), \
                 mock.patch.object(tool, '_remove', deny_mix), contextlib.redirect_stderr(stderr):
                self.assertEqual(tool.main(args), 1)
            self.assertEqual(sorted(out.iterdir()), sorted([keep, mix]))
            self.assertIn(f'could not remove incomplete output {mix}', stderr.getvalue())

    @contextlib.contextmanager
    def _failing_close(self, exc, at=2, after_close=True):
        """Close number `at` of an output file raises exc, after or before the real close; other closes work."""
        real_open = open
        calls = []

        class Closing:
            def __init__(self, file):
                self._file = file

            def __getattr__(self, name):
                return getattr(self._file, name)

            def close(self):
                calls.append(1)
                if len(calls) == at and not after_close:
                    raise exc
                self._file.close()
                if len(calls) == at:
                    raise exc

        def fake_open(file, mode='r', *args, **kwargs):
            opened = real_open(file, mode, *args, **kwargs)
            return opened if 'r' in mode else Closing(opened)

        with mock.patch.object(tool, 'open', fake_open, create=True):
            yield calls

    def test_close_failure_and_interrupt_roll_back_every_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            cases = (('close error', OSError(errno.EIO, 'simulated close error'), True),
                     ('interrupt', KeyboardInterrupt(), False))
            for name, exc, after_close in cases:
                with self.subTest(name=name):
                    out, keep = self._failure_out(tmp, name)
                    args = base + ['--out', str(out), '--mix', base[1]]
                    stderr = io.StringIO()
                    # Close 1 is A_vocal.wav and close 2 is A_mix.wav; windows.json is still open.
                    with self._failing_close(exc, after_close=after_close), contextlib.redirect_stderr(stderr):
                        if isinstance(exc, OSError):
                            self.assertEqual(tool.main(args), 1)
                        else:
                            with self.assertRaises(KeyboardInterrupt):
                                tool.main(args)
                    self.assertEqual(list(out.iterdir()), [keep], stderr.getvalue())
                    self.assertNotIn('WARN', stderr.getvalue())

    def test_posix_rollback_after_close_failure_unlinks_every_output(self):
        # Mock of the POSIX branch: os.name is 'posix' and unlink only records the path.
        with tempfile.TemporaryDirectory() as tmp:
            paths = [os.path.join(tmp, name) for name in ('A_vocal.wav', 'A_mix.wav', 'windows.json')]
            unlinked, created = [], []
            stderr = io.StringIO()
            with mock.patch.object(tool.os, 'name', 'posix'), \
                 mock.patch.object(tool.os, 'unlink', side_effect=unlinked.append), \
                 self._failing_close(OSError(errno.EIO, 'simulated close error')), \
                 contextlib.redirect_stderr(stderr):
                for path in paths:
                    tool.open_output(path, 'xb', created)
                with self.assertRaises(OSError):
                    tool.close_outputs(created)
                tool.rollback_outputs(created)
            self.assertEqual(sorted(unlinked), sorted(paths), stderr.getvalue())
            self.assertEqual(created, [])

    def test_output_registration_failure_leaves_no_file(self):
        class FullList(list):
            def append(self, item):
                raise MemoryError

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'A_vocal.wav')
            with self.assertRaises(MemoryError):
                tool.open_output(str(path), 'xb', FullList())
            gc.collect()
            self.assertFalse(path.exists())

    def test_posix_interrupt_after_creation_names_the_file(self):
        # Mock of the POSIX branch: open() creates the file, then the interrupt comes before the file is stored.
        real_open = open

        def open_then_interrupt(file, mode='r', *args, **kwargs):
            real_open(file, mode, *args, **kwargs).close()
            raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'A_vocal.wav')
            created = []
            stderr = io.StringIO()
            with mock.patch.object(tool.os, 'name', 'posix'), \
                 mock.patch.object(tool, 'open', open_then_interrupt, create=True), \
                 contextlib.redirect_stderr(stderr), self.assertRaises(KeyboardInterrupt):
                tool.open_output(path, 'xb', created)
            tool.rollback_outputs(created)
            self.assertTrue(os.path.exists(path))
            self.assertIn(f'did not remove unverified output: {path}', stderr.getvalue())
            # A file that was already there is another process's file: no warning names it.
            stderr = io.StringIO()
            with mock.patch.object(tool.os, 'name', 'posix'), contextlib.redirect_stderr(stderr), \
                 self.assertRaises(FileExistsError):
                tool.open_output(path, 'xb', [])
            self.assertEqual(stderr.getvalue(), '')

    @unittest.skipUnless(os.name == 'nt', 'descriptor hand-over in the Windows branch')
    def test_windows_open_failure_closes_descriptor_and_removes_output(self):
        import msvcrt
        real_open, real_get = open, msvcrt.get_osfhandle
        for case in ('before file object', 'file object closed', 'numbers reused'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, 'A_vocal.wav')
                other = Path(tmp, 'other.wav')
                other.write_bytes(b'other job')
                fds, handles, others = [], [], []

                def open_other():
                    # Opened with delete access, so a delete request on its handle would succeed.
                    handle = tool._kernel32.CreateFileW(str(other), tool._GENERIC_WRITE | tool._DELETE,
                                                        tool._FILE_SHARE_READ | tool._FILE_SHARE_WRITE, None,
                                                        3, tool._FILE_ATTRIBUTE_NORMAL, None)  # OPEN_EXISTING
                    self.assertNotEqual(handle, tool._INVALID_HANDLE)
                    others.append(msvcrt.open_osfhandle(handle, os.O_WRONLY))

                def failing_open(file, mode='r', *args, **kwargs):
                    fds.append(file)
                    if case != 'before file object':
                        real_open(file, mode, *args, **kwargs).close()
                    if case == 'numbers reused':
                        open_other()  # takes the lowest free descriptor number and a free handle number
                    raise MemoryError

                def open_osfhandle(handle, flags):
                    handles.append(handle)
                    return msvcrt.open_osfhandle(handle, flags)

                def get_osfhandle(fd):
                    # The other file got both numbers of the output, as a real reuse can give.
                    return handles[0] if others and fd == others[0] else real_get(fd)

                fake_msvcrt = mock.Mock(open_osfhandle=open_osfhandle, get_osfhandle=get_osfhandle)
                stderr = io.StringIO()
                try:
                    with mock.patch.object(tool, 'open', failing_open, create=True), \
                         mock.patch.object(tool, 'msvcrt', fake_msvcrt), \
                         contextlib.redirect_stderr(stderr), self.assertRaises(MemoryError):
                        tool.open_output(path, 'xb', [])
                    for fd in others:
                        os.fstat(fd)  # the other file's descriptor is still open
                finally:
                    for fd in others:
                        os.close(fd)
                self.assertEqual(other.read_bytes(), b'other job')
                if fds[0] not in others:
                    with self.assertRaises(OSError):
                        os.fstat(fds[0])  # the output's descriptor was closed
                self.assertFalse(os.path.exists(path))
                self.assertEqual(stderr.getvalue(), '')

    def test_interrupt_while_closing_kept_descriptors_closes_the_rest(self):
        real_close = os.close
        calls = []

        def interrupted_close(fd):
            real_close(fd)
            calls.append(fd)
            if len(calls) == 1:
                raise KeyboardInterrupt  # arrives when the first close returns

        with tempfile.TemporaryDirectory() as tmp:
            paths = [os.path.join(tmp, name) for name in ('A_vocal.wav', 'A_mix.wav', 'windows.json')]
            created = []
            for path in paths:
                tool.open_output(path, 'xb', created).write(b'done')
            entries = list(created)
            with mock.patch.object(tool.os, 'close', interrupted_close), self.assertRaises(KeyboardInterrupt):
                tool.close_outputs(created)
            tool.rollback_outputs(created)
            self.assertEqual(created, [])
            kept = [entry[2] for entry in entries]
            self.assertEqual(sorted(calls), sorted(kept))
            for fd in kept:
                with self.assertRaises(OSError):
                    os.fstat(fd)
            for path in paths:
                self.assertEqual(Path(path).read_bytes(), b'done')
                os.remove(path)  # no descriptor holds the output open

    @unittest.skipUnless(os.name == 'nt' and hasattr(signal, 'raise_signal'), 'Windows SIGINT and handle hand-over')
    def test_sigint_after_windows_handle_handoff_defers_until_registration(self):
        self._check_signal_after_windows_handoff(signal.SIGINT, KeyboardInterrupt)

    @unittest.skipUnless(os.name == 'nt' and hasattr(signal, 'raise_signal'), 'Windows SIGTERM and handle hand-over')
    def test_r6_sigterm_after_windows_handle_handoff_defers_until_registration(self):
        with self._signal_policy(signal.SIGTERM, self._exit_on_signal):
            self._check_signal_after_windows_handoff(signal.SIGTERM, SystemExit)

    def _check_signal_after_windows_handoff(self, signum, exception):
        real_handoff = tool.msvcrt.open_osfhandle
        rollback = tool.rollback_outputs
        previous = signal.getsignal(signum)
        fds, registered = [], []

        def interrupted_handoff(handle, flags):
            fd = real_handoff(handle, flags)
            fds.append(fd)
            signal.raise_signal(signum)
            return fd

        def observe_rollback(created):
            try:
                for _, file, fd in created:
                    if file is not None:
                        self.assertEqual(file.fileno(), fd)
                        os.fstat(fd)  # The CRT descriptor still points to a valid handle.
                        registered.append(fd)
            finally:
                rollback(created)

        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'handoff')
            try:
                msvcrt = mock.Mock(wraps=tool.msvcrt, open_osfhandle=interrupted_handoff)
                with mock.patch.object(tool, 'msvcrt', msvcrt), \
                     mock.patch.object(tool, 'rollback_outputs', observe_rollback), \
                     mock.patch.object(wave.Wave_write, 'writeframes') as write, \
                     self.assertRaises(exception):
                    tool.main(base + ['--out', str(out)])
                write.assert_not_called()
                self.assertIs(signal.getsignal(signum), previous)
                self.assertEqual(len(fds), 1)
                self.assertEqual(registered, fds)
                self.assertEqual(list(out.iterdir()), [keep])
                with self.assertRaises(OSError):
                    os.fstat(fds[0])
            finally:
                for fd in fds:
                    if fd not in registered:
                        with contextlib.suppress(OSError):
                            os.close(fd)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_sigint_after_commit_defers_until_descriptors_close(self):
        self._check_signal_after_commit(signal.SIGINT, KeyboardInterrupt)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGTERM delivery')
    def test_r6_sigterm_after_commit_defers_until_descriptors_close(self):
        with self._signal_policy(signal.SIGTERM, self._exit_on_signal):
            self._check_signal_after_commit(signal.SIGTERM, SystemExit)

    def _check_signal_after_commit(self, signum, exception):
        close = tool._close_descriptors
        previous = signal.getsignal(signum)
        pending, descriptors = [], []

        def interrupt_before_close(fds):
            pending.append(fds)
            descriptors.extend(fds)
            signal.raise_signal(signum)
            close(fds)

        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'finalize')
            try:
                with mock.patch.object(tool, '_close_descriptors', interrupt_before_close), \
                     mock.patch.object(signal, 'signal', wraps=signal.signal) as install, \
                     self.assertRaises(exception):
                    tool.main(base + ['--out', str(out), '--mix', base[1]])
                self.assertIs(signal.getsignal(signum), previous)
                self.assertEqual(len(descriptors), 3)
                for fd in descriptors:
                    with self.assertRaises(OSError):
                        os.fstat(fd)
                installs = [args[1] for args, _ in install.call_args_list if args[0] == signum]
                self.assertEqual(len(installs), 2)  # One installation and one restoration.
                self.assertIs(installs[-1], previous)
                report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
                shot, = report['shots']
                for key in ('vocal_file', 'mix_file'):
                    with wave.open(str(out / shot[key]), 'rb') as wav:
                        self.assertEqual(wav.getnframes(), wav.getframerate() * shot['length_s'])
                self.assertEqual(keep.read_bytes(), b'keep me')
            finally:
                for fds in pending:
                    close(fds)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_sigint_during_failed_write_rollback_defers_until_all_outputs_are_removed(self):
        self._check_signal_during_rollback(signal.SIGINT, KeyboardInterrupt)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGTERM delivery')
    def test_r6_sigterm_during_failed_write_rollback_defers_until_all_outputs_are_removed(self):
        with self._signal_policy(signal.SIGTERM, self._exit_on_signal):
            self._check_signal_during_rollback(signal.SIGTERM, SystemExit)

    def _check_signal_during_rollback(self, signum, exception):
        rollback = tool.rollback_outputs
        remove = tool._remove_created
        previous = signal.getsignal(signum)

        def interrupt_after_removal(path, fd):
            removed = remove(path, fd)
            if point == 'after removal' and os.path.basename(path) == 'windows.json':
                signal.raise_signal(signum)
            return removed

        def observe_rollback(created):
            pending.append(created)
            fds.extend(file.fileno() for _, file, _ in created)
            if point == 'before rollback':
                signal.raise_signal(signum)
            with mock.patch.object(tool, '_remove_created', interrupt_after_removal):
                rollback(created)

        for point in ('before rollback', 'after removal'):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as tmp:
                pending, fds = [], []
                base = self._output_args(tmp)
                out, keep = self._failure_out(tmp, 'rollback')
                error = OSError(errno.ENOSPC, 'simulated full disk')
                try:
                    with self._failing_report_write(error), \
                         mock.patch.object(tool, 'rollback_outputs', observe_rollback), \
                         self.assertRaises(exception):
                        tool.main(base + ['--out', str(out), '--mix', base[1]])
                    self.assertIs(signal.getsignal(signum), previous)
                    self.assertEqual(pending, [[]])
                    self.assertEqual(len(fds), 3)
                    for fd in fds:
                        with self.assertRaises(OSError):
                            os.fstat(fd)
                    self.assertEqual(list(out.iterdir()), [keep])
                    self.assertEqual(keep.read_bytes(), b'keep me')
                finally:
                    for created in pending:
                        rollback(created)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_sigint_during_wav_write_interrupts_immediately_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'write')

            calls = []

            def caller_handler(signum, frame):
                calls.append(signum)
                raise KeyboardInterrupt

            def interrupt_write(wf, data):
                signal.raise_signal(signal.SIGINT)
                self.fail('SIGINT returned to the WAV writer')

            previous = signal.signal(signal.SIGINT, caller_handler)
            try:
                with mock.patch.object(wave.Wave_write, 'writeframes', interrupt_write), \
                     self.assertRaises(KeyboardInterrupt):
                    tool.main(base + ['--out', str(out)])
                self.assertIs(signal.getsignal(signal.SIGINT), caller_handler)
            finally:
                signal.signal(signal.SIGINT, previous)
            self.assertEqual(calls, [signal.SIGINT])
            self.assertEqual(list(out.iterdir()), [keep])

    @contextlib.contextmanager
    def _signal_policy(self, signum, handler):
        previous = signal.signal(signum, handler)
        try:
            yield
        finally:
            signal.signal(signum, previous)

    @contextlib.contextmanager
    def _unexpected_sigint_is_failure(self):
        try:
            yield
        except KeyboardInterrupt:
            self.fail('unexpected KeyboardInterrupt from deferred SIGINT')

    @staticmethod
    def _exit_on_signal(signum, frame):
        raise SystemExit(37)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous signal delivery')
    def test_r6_restores_handler_if_signal_raises_just_after_installation(self):
        install = signal.signal
        with self._signal_policy(signal.SIGINT, signal.default_int_handler), \
             self._signal_policy(signal.SIGTERM, self._exit_on_signal):
            previous = signal.getsignal(signal.SIGINT)

            def interrupt_install(signum, handler):
                replaced = install(signum, handler)
                if signum == signal.SIGINT and handler is not previous:
                    signal.raise_signal(signal.SIGTERM)
                return replaced

            with mock.patch.object(signal, 'signal', interrupt_install), self.assertRaisesRegex(SystemExit, '37'):
                with defer_output_signals():
                    self.fail('installation was interrupted')
            self.assertIs(signal.getsignal(signal.SIGINT), previous)
            with self.assertRaises(KeyboardInterrupt):
                signal.raise_signal(signal.SIGINT)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_r6_ignored_sigint_stays_ignored(self):
        with self._unexpected_sigint_is_failure(), self._signal_policy(signal.SIGINT, signal.SIG_IGN), \
             defer_output_signals() as allow:
            signal.raise_signal(signal.SIGINT)
            with allow():
                self.assertEqual(signal.getsignal(signal.SIGINT), signal.SIG_IGN)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_r6_returning_handler_resumes_at_checkpoint_and_runs_after_restoration(self):
        calls = []

        def handler(signum, frame):
            calls.append((signum, signal.getsignal(signum) is handler))

        with self._unexpected_sigint_is_failure(), self._signal_policy(signal.SIGINT, handler):
            with defer_output_signals() as allow:
                signal.raise_signal(signal.SIGINT)
                self.assertEqual(calls, [])
                with allow():
                    self.assertEqual([signum for signum, _ in calls], [signal.SIGINT])
                signal.raise_signal(signal.SIGINT)
                self.assertEqual(len(calls), 1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[-1], (signal.SIGINT, True))

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_r6_pending_sigint_does_not_replace_active_system_exit(self):
        calls = []

        def handler(signum, frame):
            calls.append(signum)
            raise KeyboardInterrupt

        stopped = SystemExit(37)
        with self._unexpected_sigint_is_failure(), self._signal_policy(signal.SIGINT, handler):
            with self.assertRaises(SystemExit) as raised, defer_output_signals():
                signal.raise_signal(signal.SIGINT)
                raise stopped
            self.assertIs(raised.exception, stopped)
            self.assertEqual(calls, [signal.SIGINT])
            self.assertIs(signal.getsignal(signal.SIGINT), handler)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_r6_nested_deferral_keeps_outer_section_protected(self):
        outer_finished = False
        with self._signal_policy(signal.SIGINT, signal.default_int_handler):
            with self.assertRaises(KeyboardInterrupt):
                with defer_output_signals():
                    with defer_output_signals():
                        signal.raise_signal(signal.SIGINT)
                    outer_finished = True
            self.assertTrue(outer_finished)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    @unittest.skipUnless(hasattr(signal, 'raise_signal'), 'requires synchronous SIGINT delivery')
    def test_r6_sigint_during_real_wave_initialization_rolls_back(self):
        set_channels = wave.Wave_write.setnchannels
        calls = []
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out, keep = self._failure_out(tmp, 'wave-init')

            def interrupt_initialization(writer, channels):
                calls.append(writer)
                signal.raise_signal(signal.SIGINT)
                set_channels(writer, channels)

            with self._signal_policy(signal.SIGINT, signal.default_int_handler), \
                 mock.patch.object(wave.Wave_write, 'setnchannels', interrupt_initialization), \
                 mock.patch.object(wave.Wave_write, 'writeframes') as write, \
                 self.assertRaises(KeyboardInterrupt):
                tool.main(base + ['--out', str(out)])
            self.assertEqual(len(calls), 1)
            write.assert_not_called()
            self.assertEqual(list(out.iterdir()), [keep])

    def test_sigint_deferral_passes_through_without_access_to_signal_handlers(self):
        def run_body(entered):
            with defer_output_signals():
                entered.set()

        entered = threading.Event()
        with mock.patch.object(signal, 'signal', side_effect=ValueError('unavailable')) as install:
            run_body(entered)
        self.assertTrue(entered.is_set())
        install.assert_called_once()

        entered.clear()
        with mock.patch.object(signal, 'signal') as install:
            worker = threading.Thread(target=run_body, args=(entered,))
            worker.start()
            worker.join()
        self.assertTrue(entered.is_set())
        install.assert_not_called()

    def test_unwritable_stderr_keeps_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out = Path(tmp, 'out')
            out.mkdir()
            (out / 'old_vocal.wav').write_bytes(b'old')  # a STALE_VOCAL warning in a successful dry-run
            runs = (('missing vocal', ['--vocal', str(Path(tmp, 'missing.wav'))] + base[2:] + ['--dry-run'], 2),
                    ('usage error', base[:2] + ['--dry-run'], 2),
                    ('warnings', base + ['--out', str(out), '--dry-run'], 0))
            for name, args, code in runs:
                with self.subTest(name=name):
                    read_end, write_end = os.pipe()
                    os.close(read_end)  # every write to the child's stderr fails
                    try:
                        p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL] + args,
                                           stdout=subprocess.PIPE, stderr=write_end)
                    finally:
                        os.close(write_end)
                    self.assertEqual(p.returncode, code)

    def test_failing_stderr_keeps_input_error_and_success_exit_codes(self):
        class FullStream(io.StringIO):
            def write(self, text):
                raise OSError(errno.ENOSPC, 'stderr volume is full')

        with tempfile.TemporaryDirectory() as tmp:
            base = self._output_args(tmp)
            out = Path(tmp, 'out')
            out.mkdir()
            (out / 'old_vocal.wav').write_bytes(b'old')  # a STALE_VOCAL warning in a successful run
            runs = (('input error', ['--vocal', str(Path(tmp, 'missing.wav'))] + base[2:] + ['--dry-run'], 2),
                    ('warnings', base + ['--out', str(out)], 0))
            for name, args, code in runs:
                with self.subTest(name=name):
                    with mock.patch('sys.stderr', FullStream()), contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(tool.main(args), code)
            report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
            self.assertEqual([w['code'] for w in report['warnings']], ['STALE_VOCAL'])

    def test_open_file_limit_is_raised_for_outputs_held_open(self):
        from types import SimpleNamespace
        for limits, expected in (((256, 1024), [(365, 1024)]), ((256, 300), [(300, 300)]),
                                 ((4096, 4096), []), ((-1, -1), [])):
            with self.subTest(limits=limits):
                calls = []
                fake = SimpleNamespace(RLIMIT_NOFILE=7, RLIM_INFINITY=-1, getrlimit=lambda kind: limits,
                                       setrlimit=lambda kind, value: calls.append(value))
                with mock.patch.dict(sys.modules, {'resource': fake}):
                    tool._allow_open_files(301)
                self.assertEqual(calls, expected)

    def test_stale_vocal_warning_preserves_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = self._output_args(tmp)
            out = Path(tmp, 'out')
            out.mkdir()
            args += ['--out', str(out)]
            stale = out / 'B_vocal.wav'
            stale.write_bytes(b'previous vocal')
            (out / 'folder_vocal.wav').mkdir()
            (out / 'B_mix.wav').write_bytes(b'previous mix')

            preview = self._cut(args + ['--dry-run'])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertFalse((out / 'windows.json').exists())
            self._assert_stale_vocal(json.loads(preview.stdout), preview.stderr)

            result = self._cut(args)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = out / 'windows.json'
            self._assert_stale_vocal(json.loads(report.read_text(encoding='utf-8')), result.stderr)

            repeat = self._cut(args + ['--dry-run'])
            self.assertEqual(repeat.returncode, 2, repeat.stderr)
            self.assertEqual(stale.read_bytes(), b'previous vocal')

    def _assert_stale_vocal(self, report, stderr):
        warnings = [w for w in report.get('warnings', []) if w['code'] == 'STALE_VOCAL']
        self.assertEqual(len(warnings), 1)
        self.assertIn('B_vocal.wav', warnings[0]['message'])
        self.assertIn(b'WARN - STALE_VOCAL', stderr)

    def test_duplicate_json_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            shots = Path(tmp) / 'shots.json'
            shots.write_text('{"shots":[{"id":"intro","start":0,"end":1}],"shots":[{"id":"outro","start":1,"end":2}]}', encoding='utf-8')
            with self.assertRaises(tool.InputError):
                tool.load_shots(str(shots))
            shots.write_text('{"shots":[{"id":"intro","start":0,"end":1}]}', encoding='utf-8')
            self.assertEqual(tool.load_shots(str(shots))[0]['id'], 'intro')

    def test_readme_time_and_command_contracts(self):
        en = (Path(ROOT) / 'README.md').read_text(encoding='utf-8')
        ko = (Path(ROOT) / 'README.ko.md').read_text(encoding='utf-8')
        for text, forbidden in [(en, 'ffmpeg drops the encoder delay'),
                                (ko, '앞 인코더 지연을 버린'),
                                (en, 'round(seconds x sample_rate)` gives the sample number back'),
                                (ko, '`round(초 x sample_rate)`로 표본 번호가 돌아와요'),
                                (en, '[--mix "mix.wav"] [--dry-run]'),
                                (ko, '[--mix "mix.wav"] [--dry-run]')]:
            with self.subTest(forbidden=forbidden):
                self.assertFalse(forbidden in text, forbidden)
        self.assertIn('delay metadata', en)
        self.assertIn('지연 정보', ko)

    def test_decode_disables_interactive_quit(self):
        with mock.patch.object(tool, 'run', return_value=(b'', '')) as run:
            tool.decode('ffmpeg', 'audio.wav', 8000, 1)
        self.assertIn('-nostdin', run.call_args[0][0])

    def test_fade_reaches_source_end_before_padding(self):
        pcm = array.array('h', [12000] * 16000)
        out = tool._render_pcm(pcm, 1, 16000, 8000, 32000, (8000, 16800), 160)
        self.assertLess(out[7999], 12000)
        self.assertEqual(out[8000], 0)
        self.assertEqual(out[7000], 12000)

    def test_readme_test_commands_include_regressions(self):
        for filename, heading in [('README.md', '## Test'), ('README.ko.md', '## 시험')]:
            text = (Path(ROOT) / filename).read_text(encoding='utf-8')
            command = text.split(heading, 1)[1].split('```powershell', 1)[1].split('```', 1)[0]
            self.assertIn('tests\\run_tests.py', command)
            self.assertIn('tests\\test_repairs.py', command)
            self.assertIn('$LASTEXITCODE', command)

    @unittest.skipUnless(os.name == 'nt', 'Windows executable search')
    def test_find_tool_old_python_which(self):
        with tempfile.TemporaryDirectory() as tmp:
            wanted = os.path.join(tmp, 'ffmpeg.EXE')
            Path(wanted).touch()
            def old_which(candidate):
                return candidate if os.path.isfile(candidate) else None
            with mock.patch.dict(os.environ, {'PATH': tmp, 'PATHEXT': '.EXE;.CMD'}, clear=False), \
                 mock.patch.object(tool.shutil, 'which', side_effect=old_which):
                self.assertEqual(os.path.normcase(tool.find_tool('ffmpeg')), os.path.normcase(wanted))

    def test_multichannel_mix_warns_of_possible_channel_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            vocal = os.path.join(tmp, 'vocal.wav')
            mix = os.path.join(tmp, 'mix.wav')
            shots = os.path.join(tmp, 'shots.json')
            with wave.open(vocal, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 16000).tobytes())
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id': 'A', 'start': 0.5, 'end': 1}], f)
            subprocess.run([tool.find_tool('ffmpeg'), '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                            'aevalsrc=0.4|0.4|0.4|0.4:s=8000:c=3.1', '-t', '2', '-c:a', 'pcm_s16le', mix], check=True)
            p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', vocal,
                                '--mix', mix, '--shots', shots, '--dry-run'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, p.stderr)
            warnings = json.loads(p.stdout).get('warnings', [])
            self.assertIn('CHANNEL_LAYOUT', [w['code'] for w in warnings])
            self.assertIn(b'CHANNEL_LAYOUT', p.stderr)
            p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', vocal,
                                '--shots', shots, '--dry-run'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn('CHANNEL_LAYOUT', [w['code'] for w in json.loads(p.stdout).get('warnings', [])])

    def test_optional_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, 'audio.wav')
            shots = os.path.join(tmp, 'shots.json')
            with wave.open(audio, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 16000).tobytes())
            def invoke(lead, extra):
                shot = {'id': 'A', 'start': 0.5, 'end': 1}
                if lead:
                    shot['lead'] = None
                with open(shots, 'w', encoding='utf-8') as f:
                    json.dump([shot], f)
                return subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', audio,
                                       '--shots', shots, '--dry-run'] + extra,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode
            self.assertEqual(invoke(False, []), 0)
            with self.subTest('empty mix'):
                self.assertEqual(invoke(False, ['--mix', '']), 2)
            with self.subTest('null lead'):
                self.assertEqual(invoke(True, []), 2)

    def test_minimum_lead_sample_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            shots = os.path.join(tmp, 'shots.json')
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id': 'A', 'start': 1.49, 'end': 2.3}], f)
            for gap, shortened in [(5512, False), (5513, True)]:
                with self.subTest(gap=gap):
                    audio = os.path.join(tmp, 'audio.wav')
                    pcm = [12000] * 11025 + [0] * gap + [12000] * 11025
                    with wave.open(audio, 'wb') as w:
                        w.setparams((1, 2, 11025, 0, 'NONE', 'not compressed'))
                        w.writeframes(array.array('h', pcm).tobytes())
                    p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', audio,
                                        '--shots', shots, '--dry-run'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    result = json.loads(p.stdout)['shots'][0]
                    self.assertEqual('LEAD_SHORTENED' in {w['code'] for w in result['warnings']}, shortened)
    @unittest.skipUnless(os.name == 'nt', 'Windows executable search')
    def test_find_tool_uses_explicit_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = os.path.join(tmp, 'cwd')
            pathdir = os.path.join(tmp, 'path')
            os.mkdir(cwd)
            os.mkdir(pathdir)
            open(os.path.join(cwd, 'ffmpeg.EXE'), 'wb').close()
            original_cwd = os.getcwd()
            old_path = os.environ.get('PATH')
            old_no_cwd = os.environ.pop('NoDefaultCurrentDirectoryInExePath', None)
            try:
                os.chdir(cwd)
                os.environ['PATH'] = pathdir
                with self.assertRaises(tool.InputError):
                    tool.find_tool('ffmpeg')
                wanted = os.path.join(pathdir, 'ffmpeg.EXE')
                open(wanted, 'wb').close()
                self.assertEqual(os.path.normcase(tool.find_tool('ffmpeg')), os.path.normcase(wanted))
            finally:
                os.chdir(original_cwd)
                if old_path is None:
                    os.environ.pop('PATH', None)
                else:
                    os.environ['PATH'] = old_path
                if old_no_cwd is not None:
                    os.environ['NoDefaultCurrentDirectoryInExePath'] = old_no_cwd
    def test_dash_audio_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio = os.path.join(tmp, '-intro.wav')
            shots = os.path.join(tmp, 'shots.json')
            with wave.open(audio, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 16000).tobytes())
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id': 'A', 'start': 0.5, 'end': 1}], f)
            for path in [audio, '-intro.wav']:
                with self.subTest(path=path):
                    p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal=' + path,
                                        '--shots', shots, '--dry-run'], cwd=tmp,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', audio,
                                        '--mix=' + path, '--shots', shots, '--dry-run'], cwd=tmp,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    self.assertEqual(p.returncode, 0, p.stderr)

    def test_big_endian_wave_writer(self):
        class BigEndianSamples:
            def __init__(self):
                self.value = b'\x12\x34'
            def byteswap(self):
                self.value = self.value[::-1]
            def tobytes(self):
                return self.value
        class Writer:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def setnchannels(self, value):
                pass
            def setsampwidth(self, value):
                pass
            def setframerate(self, value):
                pass
            def writeframes(self, data):
                self.output = data[::-1]  # wave swaps native big-endian 16-bit samples
        writer = Writer()
        with mock.patch.object(tool, '_render_pcm', return_value=BigEndianSamples()), \
             mock.patch.object(tool, 'open_output', return_value=io.BytesIO()), \
             mock.patch.object(tool.wave, 'open', return_value=writer), \
             mock.patch.object(tool.sys, 'byteorder', 'big'):
            tool.render('unused', None, 1, 8000, 1, 0, 1, created=[])
        self.assertEqual(writer.output, b'\x34\x12')
    def test_fade_one_and_two_edges(self):
        pcm = array.array('h', [12000] * 500)
        one = tool._render_pcm(pcm, 1, 500, 0, 500, (0, 240), 160)
        both = tool._render_pcm(pcm, 1, 500, 0, 500, (100, 340), 160)
        self.assertLess(one[80], 12000)
        self.assertEqual(one[79], 12000)
        self.assertGreater(both[219], 11000)
        self.assertGreater(both[220], 11000)
        self.assertLess(both[100], 12000)
        self.assertLess(both[339], 12000)


    def test_empty_id_documented(self):
        self.assertEqual(tool.safe_id(''), 'shot')
        self.assertEqual(tool.safe_id('shot'), 'shot')
        self.assertIn('An empty id becomes `shot`', (Path(ROOT) / 'README.md').read_text(encoding='utf-8'))
        self.assertIn('빈 id는 `shot`', (Path(ROOT) / 'README.ko.md').read_text(encoding='utf-8'))

    def test_skill_silent_and_truncated_overlap_description(self):
        text = (Path(ROOT) / 'SKILL.md').read_text(encoding='utf-8')
        self.assertIn('`PAST_END` can still occur', text)
        self.assertIn('nonzero vocal output remains in each shot after cutting and 16-bit fade rounding', text)

    def test_blocked_extension_message(self):
        cfg = {'search': 8000, 'search_sec': 1.0, 'lead_sec': .7, 'lead': 5600,
               'margin': 400, 'lead_min': 4000, 'tail': 800, 'trim': 8, 'pre_keep': 400}
        shot = {'id': 'A', 'S': 28000, 'E': 31200, 'start': 3.5, 'end': 3.9,
                'lead': None, 'file_id': 'A'}
        other = {'id': 'B', 'S': 20000, 'E': 24000}
        source = memoryview(array.array('h', [0]) * 16000 + array.array('h', [12000]) * 16000
                            + array.array('h', [0]) * 48000)
        result = tool.plan_shot(shot, [(16000, 32000)], source, 1, 80000, 8000, cfg, [other])
        message = next(w['message'] for w in result['warnings'] if w['code'] == 'NO_ONSET_FOUND')
        self.assertIn('extension overlaps shot B', message)
        self.assertIn('extension would not overlap another shot', (Path(ROOT) / 'README.md').read_text(encoding='utf-8'))
        self.assertIn('확장 구간이 다른 샷', (Path(ROOT) / 'README.ko.md').read_text(encoding='utf-8'))

    def test_test_runner_uses_utf8_child_and_strict_decoding(self):
        path = os.environ.get('LIPSYNC_TEST_RUNNER', os.path.join(ROOT, 'tests', 'run_tests.py'))
        runner_spec = importlib.util.spec_from_file_location('test_runner', path)
        runner = importlib.util.module_from_spec(runner_spec)
        runner_spec.loader.exec_module(runner)
        runner.TOOL = TOOL
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = os.path.join(tmp, 'audio.wav'), os.path.join(tmp, 'shots.json')
            with wave.open(audio, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 16000).tobytes())
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id': '후렴🎵', 'start': 0.5, 'end': 1}], f, ensure_ascii=False)
            rc, output, err = runner.run_tool(['--vocal', audio, '--shots', shots, '--dry-run'])
            self.assertEqual(rc, 0, err)
            self.assertEqual(json.loads(output)['shots'][0]['id'], '후렴🎵')
        fake = mock.Mock(returncode=0, stdout='후렴🎵'.encode('utf-8'), stderr=b'')
        with mock.patch.object(runner.subprocess, 'run', return_value=fake) as run:
            rc, text, _ = runner.run_tool([])
            self.assertEqual((rc, text), (0, '후렴🎵'))
            self.assertIn('utf8', run.call_args[0][0])
            self.assertIn('-X', run.call_args[0][0])
        fake.stdout = b'\xff'
        with mock.patch.object(runner.subprocess, 'run', return_value=fake):
            with self.assertRaises(UnicodeDecodeError):
                runner.run_tool([])

    def test_r5_python37_mock_access(self):
        source = Path(__file__).read_text(encoding='utf-8')
        self.assertFalse('call_args' + '.args' in source)

    def test_r5_audio_path_preserves_symlink_parent(self):
        with mock.patch.object(tool.os.path, 'realpath', return_value='resolved-audio') as resolve, \
             mock.patch.object(tool, 'run', return_value=(b'sample_rate=8000\nchannels=1\n', '')) as run:
            tool.probe_format('ffprobe', 'link/../audio.wav')
            resolve.assert_called_with('link/../audio.wav')
            self.assertEqual(run.call_args[0][0][-1], 'resolved-audio')

    def test_r5_ffreport_is_not_in_child_environment(self):
        fake = mock.Mock(returncode=0, stdout=b'', stderr=b'')
        with mock.patch.dict(os.environ, {'FFREPORT': 'file=report.log'}, clear=False), \
             mock.patch.object(tool.subprocess, 'run', return_value=fake) as run:
            tool.run(['ffmpeg'])
        self.assertNotIn('FFREPORT', run.call_args[1]['env'])

    def test_r5_fade_source_end_and_docs(self):
        pcm = array.array('h', [12000] * 16000)
        out = tool._render_pcm(pcm, 1, 16000, 8000, 32000, (8000, 16800), 160)
        self.assertEqual(out[7840], round(12000 * 160 / 161))
        self.assertEqual(out[7920], round(12000 * 80 / 161))
        self.assertEqual(out[7999], round(12000 / 161))
        for filename in ('README.md', 'README.ko.md', 'SKILL.md'):
            self.assertIn('min(keep_to, source end)', (Path(ROOT) / filename).read_text(encoding='utf-8'))

    def test_r5_dash_path_documented(self):
        for filename in ('README.md', 'README.ko.md', 'SKILL.md'):
            text = (Path(ROOT) / filename).read_text(encoding='utf-8')
            self.assertIn('--vocal=-intro.wav', text)
            self.assertIn('--mix=-intro.wav', text)

    def test_r5_readme_test_command_branch(self):
        import re
        pattern = re.compile(r'if\s*\(\s*\$LASTEXITCODE\s+-eq\s+0\s*\)\s*\{[^}]*tests\\test_repairs\.py\s*\}', re.I)
        for filename, heading in [('README.md', '## Test'), ('README.ko.md', '## 시험')]:
            text = (Path(ROOT) / filename).read_text(encoding='utf-8')
            command = text.split(heading, 1)[1].split('```powershell', 1)[1].split('```', 1)[0]
            self.assertRegex(command, pattern)
            self.assertIsNone(pattern.search(command.replace('-eq 0', '-ne 0')))

    def test_r5_stale_mix_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots, out = [os.path.join(tmp, x) for x in ('v.wav', 'shots.json', 'out')]
            os.mkdir(out)
            with wave.open(audio, 'wb') as w:
                w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                w.writeframes(array.array('h', [12000] * 16000).tobytes())
            Path(shots).write_text('[{"id":"A","start":0.5,"end":1}]', encoding='utf-8')
            stale = Path(out) / 'A_mix.wav'
            stale.write_bytes(b'old mix')
            args = [sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', audio,
                    '--shots', shots, '--out', out, '--dry-run']
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('STALE_MIX', [w['code'] for w in json.loads(result.stdout).get('warnings', [])])
            self.assertEqual(stale.read_bytes(), b'old mix')
            self.assertIn(b'WARN - STALE_MIX:', result.stderr)

            rendered = subprocess.run(args[:-1], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(rendered.returncode, 0, rendered.stderr)
            report = json.loads((Path(out) / 'windows.json').read_text(encoding='utf-8'))
            self.assertIn('STALE_MIX', [w['code'] for w in report.get('warnings', [])])
            self.assertIn(b'WARN - STALE_MIX:', rendered.stderr)
            self.assertEqual(stale.read_bytes(), b'old mix')
            (Path(out) / 'windows.json').unlink()
            (Path(out) / 'A_vocal.wav').unlink()

            other = stale.rename(Path(out) / 'B_mix.wav')
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('STALE_MIX', [w['code'] for w in json.loads(result.stdout).get('warnings', [])])
            self.assertNotIn(b'STALE_MIX', result.stderr)
            self.assertEqual(other.read_bytes(), b'old mix')

            other.rename(stale)
            Path(shots).write_text('[{"id":"A","start":3,"end":4}]', encoding='utf-8')
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn(b'is past the end of the stem', result.stderr)
            self.assertNotIn(b'STALE_MIX', result.stderr)
            self.assertFalse(result.stdout)
            self.assertEqual(stale.read_bytes(), b'old mix')

    def test_r10_numeric_id_preview_and_saved_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots, out = (Path(tmp, name) for name in ('v.wav', 'shots.json', 'out'))
            self._write_warning_fixture(audio, [12000] * 16000)
            shots.write_text('[{"id":2.50,"start":0.5,"end":1}]', encoding='utf-8')
            args = ['--vocal', str(audio), '--shots', str(shots), '--out', str(out)]
            preview = self._cut(args + ['--dry-run'])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertEqual(json.loads(preview.stdout)['shots'][0]['id'], '2.5')
            actual = self._cut(args)
            self.assertEqual(actual.returncode, 0, actual.stderr)
            shot = json.loads((out / 'windows.json').read_text(encoding='utf-8'))['shots'][0]
            self.assertEqual(shot['id'], '2.5')
            self.assertEqual(shot['vocal_file'], '2_5_vocal.wav')
            self.assertTrue((out / '2_5_vocal.wav').is_file())

    def test_r5_mix_start_reference_guidance(self):
        for filename in ('README.md', 'README.ko.md', 'SKILL.md'):
            self.assertIn('BWF', (Path(ROOT) / filename).read_text(encoding='utf-8'))



    def test_real_silence_in_joined_intervals(self):
        pcm = [0] * 8000 + [12000] * 8000 + [0] * 800 + [12000] * 7200
        self._assert_shared_pcm(pcm, 2.1, '0', 'no sound in the shared part')

    def test_fade_can_round_the_entire_shared_output_to_zero(self):
        pcm = [0] * 8000 + [12000] * 8000 + [1] * 80 + [12000] * 7920
        self._assert_shared_pcm(pcm, 2.01, '0.02', 'audible here: none;')

    def _assert_shared_pcm(self, pcm, end, fade, expected):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots, out = (Path(tmp, name) for name in ('a.wav', 'shots.json', 'out'))
            self._write_warning_fixture(audio, pcm + [0] * 16000)
            shots.write_text(json.dumps([{'id': 'A', 'start': 1, 'end': end},
                                         {'id': 'B', 'start': 2, 'end': 3}]), encoding='utf-8')
            args = ['--vocal', str(audio), '--shots', str(shots), '--out', str(out),
                    '--search', '0', '--fade', fade, '--noise', '-90', '--tail', '0', '--pre-keep', '0']
            preview = self._cut(args + ['--dry-run'])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            actual = self._cut(args)
            self.assertEqual(actual.returncode, 0, actual.stderr)
            report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
            for planned, cut in zip(json.loads(preview.stdout)['shots'], report['shots']):
                with self.subTest(shot=cut['id']):
                    self.assertEqual(planned['warnings'], cut['warnings'])
                    with wave.open(str(out / cut['vocal_file']), 'rb') as wav:
                        wav.setpos(16000 - cut['samples']['window_start'])
                        frames = round(end * 8000) - 16000
                        self.assertEqual(wav.readframes(frames), bytes(2 * frames))
                    message = next(w['message'] for w in cut['warnings'] if w['code'] == 'OVERLAP_LINES')
                    self.assertIn(expected, message)
                    if expected.startswith('audible here'):
                        self.assertIn(f"audible in shot {'B' if cut['id'] == 'A' else 'A'}: none", message)

    def test_other_line_silent_inside_window_is_not_reported_as_muted(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = (Path(tmp, name) for name in ('a.wav', 'shots.json'))
            pcm = [0] * 13600 + [12000] * 2400 + [0] * 22400 + [12000] * 800
            pcm += [0] * 800 + [12000] * 2400 + [0] * 24000
            self._write_warning_fixture(audio, pcm)
            shots.write_text(json.dumps([{'id': 'A', 'start': 1.7, 'end': 2},
                                         {'id': 'B', 'start': 4.9, 'end': 5.3}]), encoding='utf-8')
            preview = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run',
                                 '--search', '0', '--tail', '0', '--fade', '0'])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            shot = json.loads(preview.stdout)['shots'][0]
            self.assertEqual(shot['samples']['window_end'], 40000)
            self.assertNotIn('OTHER_LINE_IN_WINDOW', {w['code'] for w in shot['warnings']})

    def test_silent_lead_in_joined_interval(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = (Path(tmp, name) for name in ('a.wav', 'shots.json'))
            pcm = [0] * 8000 + [12000] * 8000 + [0] * 6000 + [12000] * 10000 + [0] * 8000
            self._write_warning_fixture(audio, pcm)
            shots.write_text('[{"id":"A","start":2.75,"end":4}]', encoding='utf-8')
            preview = self._cut(['--vocal', str(audio), '--shots', str(shots),
                                 '--dry-run', '--search', '0', '--min-silence', '0.8'])
            self.assertEqual(preview.returncode, 0, preview.stderr)
            shot = json.loads(preview.stdout)['shots'][0]
            self.assertTrue(shot['lead_silent_in_source'])
            self.assertNotIn('NO_LEAD_SILENCE', {w['code'] for w in shot['warnings']})

    def test_blocked_tail_does_not_add_a_second(self):
        rate = 48000
        shots_data = [{'id': 'A', 'start': 2, 'end': 5.3}, {'id': 'B', 'start': 5.3, 'end': 7}]
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            shots.write_text(json.dumps(shots_data), encoding='utf-8')
            for label, gap, expected_length in (('blocked', 0, 4), ('free', rate // 4, 5)):
                with self.subTest(tail=label):
                    pcm = [0] * (2 * rate) + [12000] * (33 * rate // 10)
                    pcm += [0] * gap + [12000] * (27 * rate // 10 - gap)
                    self._write_warning_fixture(audio, pcm, rate)
                    out = Path(tmp, label)
                    result = self._cut(['--vocal', str(audio), '--mix', str(audio), '--shots', str(shots),
                                        '--out', str(out), '--search', '0'])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
                    shot = report['shots'][0]
                    self.assertEqual(shot['samples']['keep_to'] - shot['samples']['line_end'],
                                     rate // 10 if gap else 0)
                    self.assertEqual(shot['length_s'], expected_length)
                    for name in ('A_vocal.wav', 'A_mix.wav'):
                        with wave.open(str(out / name), 'rb') as wav:
                            self.assertEqual(wav.getnframes(), expected_length * rate)

    def test_muted_line_times_include_quiet_pcm_inside_line(self):
        rate = 8000
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            pcm = [0] * 8000 + [12000] * 4000 + [0] * 4000 + [12000] * 2400
            pcm += [500] * 8000 + [12000] * 3200 + [0] * 16000
            self._write_warning_fixture(audio, pcm, rate)
            for end, code in ((1.5, 'OTHER_LINE_IN_WINDOW'), (2.1, 'OVERLAP_LINES')):
                with self.subTest(code=code):
                    shots.write_text(json.dumps([{'id': 'A', 'start': 1, 'end': end},
                                                 {'id': 'B', 'start': 2, 'end': 3.7}]), encoding='utf-8')
                    out = Path(tmp, code)
                    result = self._cut(['--vocal', str(audio), '--shots', str(shots),
                                        '--out', str(out), '--search', '0'])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    report = json.loads((out / 'windows.json').read_text(encoding='utf-8'))
                    for shot, sample in zip(report['shots'], (0, 500)):
                        with wave.open(str(out / (shot['id'] + '_vocal.wav')), 'rb') as wav:
                            wav.setpos(18400 - shot['samples']['window_start'])
                            self.assertEqual(array.array('h', wav.readframes(rate)),
                                             array.array('h', [sample]) * rate)
                    warning = next(w['message'] for w in report['shots'][0]['warnings'] if w['code'] == code)
                    self.assertIn('2.000-3.700s' if end == 1.5 else '2.100-3.700s', warning)

    def test_lead_shortening_and_muted_background_both_warn(self):
        with tempfile.TemporaryDirectory() as tmp:
            audio, shots = Path(tmp, 'v.wav'), Path(tmp, 'shots.json')
            pcm = [0] * 4000 + [12000] * 4000 + [64] * 4800 + [12000] * 3200 + [0] * 24000
            self._write_warning_fixture(audio, pcm)
            shots.write_text('[{"id":"A","start":1.6,"end":2}]', encoding='utf-8')
            result = self._cut(['--vocal', str(audio), '--shots', str(shots), '--dry-run'])
            self.assertEqual(result.returncode, 0, result.stderr)
            shot = json.loads(result.stdout)['shots'][0]
            self.assertEqual(shot['lead_s'], 0.55)
            self.assertTrue({'NO_LEAD_SILENCE', 'LEAD_SHORTENED'} <= {w['code'] for w in shot['warnings']})

    def test_powershell_pipeline_encoding_is_documented(self):
        for name in ('README.md', 'README.ko.md', 'SKILL.md'):
            with self.subTest(document=name):
                text = Path(ROOT, name).read_text(encoding='utf-8')
                self.assertTrue('[Console]::OutputEncoding' in text and 'UTF8Encoding' in text)

    def test_no_sound_documentation_identifies_both_outputs(self):
        for name in ('README.md', 'README.ko.md', 'SKILL.md'):
            with self.subTest(document=name):
                text = Path(ROOT, name).read_text(encoding='utf-8')
                warning = next(line for line in text.splitlines() if '- `NO_SOUND`:' in line)
                self.assertIn('*_vocal.wav', warning)
                self.assertIn('*_mix.wav', warning)

    def _write_warning_fixture(self, audio, pcm, rate=8000):
        with wave.open(str(audio), 'wb') as wav:
            wav.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
            wav.writeframes(array.array('h', pcm).tobytes())

    def test_short_mix_warns_about_padding(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, duration in [('v.wav', 10), ('m.wav', 2), ('long.wav', 10)]:
                with wave.open(os.path.join(tmp, name), 'wb') as w:
                    w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                    w.writeframes(array.array('h', [12000]*(8000*duration)).tobytes())
            shots = os.path.join(tmp, 'shots.json')
            with open(shots, 'w', encoding='utf-8') as f:
                json.dump([{'id':'A','start':5,'end':6}], f)
            for name, expected in [('m.wav', True), ('long.wav', False)]:
                p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', os.path.join(tmp, 'v.wav'),
                    '--mix', os.path.join(tmp, name), '--shots', shots, '--dry-run'], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(p.returncode, 0, p.stderr)
                warnings = json.loads(p.stdout)['shots'][0]['warnings']
                self.assertEqual(any(w['code'] == 'PAST_END' and 'mix' in w['message'] for w in warnings), expected)
                out = os.path.join(tmp, 'out-' + name)
                p = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', TOOL, '--vocal', os.path.join(tmp, 'v.wav'),
                    '--mix', os.path.join(tmp, name), '--shots', shots, '--out', out], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                self.assertEqual(p.returncode, 0, p.stderr)
                with wave.open(os.path.join(out, 'A_mix.wav'), 'rb') as w:
                    samples = array.array('h', w.readframes(w.getnframes()))
                self.assertEqual(len(samples), 32000)
                self.assertEqual(all(x == 0 for x in samples), expected)



    def test_rate_change_documentation_matches_decoded_pcm(self):
        with tempfile.TemporaryDirectory() as tmp:
            ffmpeg = tool.find_tool('ffmpeg')
            segments = []
            for i, rate in enumerate((48000, 24000, 48000)):
                path = os.path.join(tmp, f'{i}.aac')
                subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    f'sine=frequency=440:sample_rate={rate}:duration=0.5', '-c:a', 'aac', '-f', 'adts', path], check=True)
                segments.append(path)
            joined = os.path.join(tmp, 'joined.aac')
            with open(joined, 'wb') as out:
                for path in segments:
                    out.write(Path(path).read_bytes())
            def frames(path):
                result = subprocess.run([ffmpeg, '-hide_banner', '-loglevel', 'error', '-i', path,
                    '-ac', '1', '-ar', '48000', '-f', 's16le', '-'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
                return len(result.stdout) // 2
            self.assertNotEqual(frames(joined), sum(frames(path) for path in segments))
            self.assertIn('sample-rate changes can alter the decoded sample count', (Path(ROOT) / 'README.md').read_text(encoding='utf-8'))
            self.assertIn('표본율 전환에서 디코딩된 표본 수가 달라질 수', (Path(ROOT) / 'README.ko.md').read_text(encoding='utf-8'))



if __name__ == '__main__':
    unittest.main()
