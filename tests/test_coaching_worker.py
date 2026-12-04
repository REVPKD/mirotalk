import importlib.util
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import wave


spec = importlib.util.spec_from_file_location(
    'coaching_worker', Path(__file__).resolve().parents[1] / 'scripts' / 'coaching-worker.py'
)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class RecordingOutageTest(unittest.TestCase):
    def write_wav(self, path, duration_ms):
        with wave.open(str(path), 'wb') as wav:
            wav.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            wav.writeframes(bytes((17, 1)) * (duration_ms * 8))

    def test_short_tracks_are_partial_even_if_manifest_claims_full_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            duration = 720000
            people = ('first', 'second')
            for name in people:
                self.write_wav(folder / (name + '.wav'), 1000)
            for end in (1000, duration):
                with self.subTest(manifest_end=end):
                    session = {'durationMs': duration, 'segments': [
                        {'id': name, 'name': name, 'participant': name, 'offsetMs': 0, 'endMs': end}
                        for name in people
                    ], 'audioExpected': [
                        {'participant': name, 'startMs': 0, 'endMs': duration} for name in people
                    ]}
                    self.assertEqual(worker.audio_status(folder, session), 'partial')

    def test_track_coverage_combines_segments_but_counts_gaps(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            self.write_wav(folder / 'first.wav', 4900)
            self.write_wav(folder / 'second.wav', 4900)
            segments = [
                {'id': 'first', 'name': 'First', 'participant': 'a', 'offsetMs': 100, 'endMs': 5000},
                {'id': 'second', 'name': 'First', 'participant': 'a', 'offsetMs': 5000, 'endMs': 10000},
            ]
            session = {'durationMs': 10000, 'segments': segments, 'audioExpected': [
                {'participant': 'a', 'startMs': 0, 'endMs': 10000},
            ]}
            self.assertEqual(worker.audio_status(folder, session), 'done')
            segments[1]['offsetMs'] = 3000  # Overlapping samples cannot fill the missing tail.
            self.assertEqual(worker.audio_status(folder, session), 'partial')

    def test_truncated_wav_header_does_not_count_missing_samples(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            path = folder / 'first.wav'
            self.write_wav(path, 5000)
            with path.open('r+b') as wav:
                wav.truncate(path.stat().st_size - 4000 * 16)
            session = {'durationMs': 5000, 'segments': [
                {'id': 'first', 'name': 'First', 'participant': 'a', 'offsetMs': 0, 'endMs': 5000},
            ], 'audioExpected': [
                {'participant': 'a', 'startMs': 0, 'endMs': 5000},
            ]}
            self.assertEqual(worker.audio_status(folder, session), 'partial')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_interrupted_wav_can_be_mixed_after_it_stops_growing(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            partial = folder / 'first.wav.part'
            with wave.open(str(partial), 'wb') as wav:
                wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
                wav.writeframes(b'\x00\x00' * 4800)
            old = time.time() - worker.PARTIAL_SETTLE_SECONDS - 1
            os.utime(partial, (old, old))
            session = {'durationMs': 100, 'segments': [
                {'id': 'first', 'name': 'First', 'offsetMs': 0, 'endMs': 100, 'interrupted': True},
            ]}
            with patch.object(worker, 'make_transcript'):
                worker.process_session(folder, session, Mock(), Mock(), False)
            self.assertEqual(worker.read_state(folder)['jobs']['mix']['status'], 'partial')
            self.assertGreater((folder / worker.ARTIFACTS['mix']).stat().st_size, 0)

    def test_missing_source_preserves_published_files_and_still_logs_call(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            session = {'durationMs': 600001, 'segments': [
                {'id': 'first', 'name': 'First', 'offsetMs': 0, 'endMs': 100, 'interrupted': True},
            ]}
            state = worker.read_state(folder)
            for name, file in worker.ARTIFACTS.items():
                (folder / file).write_bytes(b'recovered output')
                state['jobs'][name]['status'] = 'partial'
            worker.write_json(folder / 'worker.json', state)
            model, baserow = Mock(), Mock()
            baserow.return_value.sync.return_value = 22
            for _ in range(2):
                worker.process_session(folder, session, model, baserow, False)
            jobs = worker.read_state(folder)['jobs']
            for name, file in worker.ARTIFACTS.items():
                self.assertEqual(jobs[name]['status'], 'unavailable')
                self.assertEqual((folder / file).read_bytes(), b'recovered output')
                self.assertEqual(jobs[name]['attempts'], 1)
            model.assert_not_called()
            baserow.return_value.sync.assert_called_once_with(session)
            self.assertEqual(jobs['baserow']['rowId'], 22)

    def test_one_missing_participant_keeps_recovered_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            session = {'durationMs': 1000, 'segments': [
                {'id': 'first', 'name': 'First', 'participant': 'a', 'offsetMs': 0, 'endMs': 1000},
            ], 'audioExpected': [
                {'participant': 'a', 'startMs': 0, 'endMs': 1000},
                {'participant': 'b', 'startMs': 0, 'endMs': 1000},
            ]}
            self.write_wav(folder / 'first.wav', 1000)
            with patch.object(worker, 'make_mix') as mix, patch.object(worker, 'make_transcript') as transcript:
                worker.process_session(folder, session, Mock(), Mock(), False)
            mix.assert_called_once()
            transcript.assert_called_once()
            jobs = worker.read_state(folder)['jobs']
            self.assertEqual(jobs['mix']['status'], 'partial')
            self.assertEqual(jobs['transcript']['status'], 'partial')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg is not installed')
    def test_partial_rescan_preserves_completed_exports(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            wav_path = folder / 'speaker.wav'
            duration = 5000
            self.write_wav(wav_path, duration)
            session = {'durationMs': duration, 'segments': [
                {'id': 'speaker', 'name': 'Speaker', 'participant': 'a', 'offsetMs': 0, 'endMs': duration},
            ], 'audioExpected': [
                {'participant': 'a', 'startMs': 0, 'endMs': duration},
            ]}
            calls = 0

            def write_transcript(*_args):
                nonlocal calls
                calls += 1
                worker.write_json(folder / worker.ARTIFACTS['transcript'], {'segments': [{'text': 'full'}]})

            with patch.object(worker, 'make_transcript', side_effect=write_transcript):
                worker.process_session(folder, session, Mock(), Mock(), False)
            mix_bytes = (folder / worker.ARTIFACTS['mix']).read_bytes()
            transcript_bytes = (folder / worker.ARTIFACTS['transcript']).read_bytes()
            self.assertEqual(worker.read_state(folder)['jobs']['mix']['status'], 'done')
            self.assertEqual(calls, 1)

            self.write_wav(wav_path, 1000)
            with patch.object(worker, 'make_transcript', side_effect=write_transcript):
                worker.process_session(folder, session, Mock(), Mock(), False)
            jobs = worker.read_state(folder)['jobs']
            self.assertEqual(jobs['mix']['status'], 'done')
            self.assertEqual(jobs['transcript']['status'], 'done')
            self.assertEqual(calls, 1)
            self.assertEqual((folder / worker.ARTIFACTS['mix']).read_bytes(), mix_bytes)
            self.assertEqual((folder / worker.ARTIFACTS['transcript']).read_bytes(), transcript_bytes)
