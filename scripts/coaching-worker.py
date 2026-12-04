#!/usr/bin/env python3
"""Process finalized coaching archives. Run with --help for the operator CLI."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid
import wave
import zipfile


JOBS = ('mix', 'transcript', 'baserow')
ARTIFACTS = {'mix': 'mix.m4a', 'transcript': 'transcript.json'}
ROW_THRESHOLD_MS = 600_000
PARTIAL_SETTLE_SECONDS = 60
MAX_COVERAGE_GAP_MS = 1000
TEMP_PREFIX = '.worker-tmp-'


class WorkerError(Exception):
    """An operator-facing error whose text contains no archive or credential data."""


class ArchiveBusy(WorkerError):
    pass


def file_kind(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
        return 'link'  # Includes Windows junctions and other reparse points.
    if stat.S_ISREG(info.st_mode):
        return 'file'
    if stat.S_ISDIR(info.st_mode):
        return 'dir'
    return 'other'


def archive_root():
    value = os.environ.get('COACHING_ARCHIVE_DIR')
    if not value:
        raise WorkerError('Set COACHING_ARCHIVE_DIR to the private archive directory.')
    root = Path(value).absolute()
    if file_kind(root) != 'dir':
        raise WorkerError('COACHING_ARCHIVE_DIR must be an existing directory.')
    root = root.resolve()
    if os.name == 'posix' and root.stat().st_mode & 0o077:
        raise WorkerError('The archive directory must deny group and public access (chmod 700).')
    return root


@contextmanager
def archive_lock(root):
    # Never unlink the lock file: another process could otherwise lock a new inode.
    path = root / '.coaching-worker.lock'
    if file_kind(path) not in (None, 'file'):
        raise WorkerError('The archive lock path is not a regular file.')
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt

            def lock(mode):
                handle.seek(0)
                msvcrt.locking(handle.fileno(), mode, 1)

            acquire, release = msvcrt.LK_NBLCK, msvcrt.LK_UNLCK
        else:
            import fcntl

            def lock(mode):
                fcntl.flock(handle, mode)

            acquire, release = fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN
        try:
            lock(acquire)
        except OSError:
            raise ArchiveBusy('The coaching archive is busy; try again.') from None
        try:
            yield
        finally:
            lock(release)


def valid_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def session_dirs(root):
    return sorted(p for p in root.iterdir() if valid_uuid(p.name) and file_kind(p) == 'dir')


def read_json(path):
    if file_kind(path) != 'file':
        raise WorkerError('An archive JSON file is missing or not a regular file.')
    try:
        with path.open(encoding='utf-8') as stream:
            value = json.load(stream)
    except (ValueError, RecursionError):
        raise WorkerError('An archive JSON file is invalid.') from None
    if not isinstance(value, dict):
        raise WorkerError('An archive JSON file must contain an object.')
    return value


def load_session(folder):
    if file_kind(folder) != 'dir' or file_kind(folder / 'session.json') is None:
        return None
    session = read_json(folder / 'session.json')
    if session.get('finalized') is not True:
        return None
    if session.get('id') != folder.name:
        raise WorkerError('A finalized manifest has a mismatched session ID.')
    duration = session.get('durationMs')
    if type(duration) is not int or duration < 0:
        raise WorkerError('A finalized manifest has an invalid durationMs.')
    return session


def wav_duration_ms(path):
    try:
        with wave.open(str(path), 'rb') as wav:
            frame_size = wav.getnchannels() * wav.getsampwidth()
            frames = wav.getnframes()
            if frames:
                wav.setpos(frames - 1)
                if len(wav.readframes(1)) != frame_size:
                    # A truncated file can advertise samples that never reached disk.
                    low, high = 0, frames - 1
                    while low < high:
                        middle = (low + high) // 2
                        wav.setpos(middle)
                        if len(wav.readframes(1)) == frame_size:
                            low = middle + 1
                        else:
                            high = middle
                    frames = low
            return frames * 1000 // wav.getframerate()
    except (wave.Error, EOFError):
        raise WorkerError('A WAV track is unreadable.') from None


def track_files(folder, session):
    segments = session.get('segments')
    if not isinstance(segments, list):
        raise WorkerError('A finalized manifest has an invalid segment list.')
    seen = set()
    for seg in segments:
        if not isinstance(seg, dict):
            raise WorkerError('A finalized manifest has an invalid segment.')
        track_id, start, end = (seg.get(k) for k in ('id', 'offsetMs', 'endMs'))
        if (not isinstance(track_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,120}', track_id)
                or track_id.lower() in seen or not isinstance(seg.get('name'), str)
                or type(start) is not int or type(end) is not int or not 0 <= start <= end):
            raise WorkerError('A finalized manifest has an invalid segment.')
        seen.add(track_id.lower())
        end = min(end, session['durationMs'])
        if start >= end:
            continue
        path = folder / (track_id + '.wav')
        kind = file_kind(path)
        interrupted = session.get('interrupted') is True or seg.get('interrupted') is True
        if kind is None and interrupted:
            partial = path.with_suffix('.wav.part')
            partial_kind = file_kind(partial)
            if partial_kind == 'file':
                if time.time() - partial.stat().st_mtime <= PARTIAL_SETTLE_SECONDS:
                    raise WorkerError('An interrupted WAV is still settling; will retry.')
                path, kind = partial, partial_kind
            elif partial_kind is not None:
                raise WorkerError('An interrupted WAV is not a regular file.')
        if kind is None and (seg.get('failed') is True or interrupted):
            continue  # Node recorded a failed offer or an unsuccessful recorder stop.
        if kind != 'file':
            raise WorkerError('A finalized audio track is missing or not a regular file.')
        end = min(end, start + wav_duration_ms(path))
        if start < end:
            yield seg, path, start, end


def sync_directory(folder):
    if os.name == 'posix':
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def temporary_file(folder, suffix):
    fd, filename = tempfile.mkstemp(prefix=TEMP_PREFIX, suffix=suffix, dir=folder)
    os.close(fd)
    path = Path(filename)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def publish(temp, destination):
    with temp.open('r+b') as stream:
        os.fsync(stream.fileno())
    os.replace(temp, destination)
    sync_directory(destination.parent)


def write_json(path, value):
    with temporary_file(path.parent, '.json') as temp:
        with temp.open('w', encoding='utf-8', newline='\n') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
        publish(temp, path)


def seconds(ms):
    return f'{ms // 1000}.{ms % 1000:03d}'


def ffmpeg(args, cwd):
    executable = shutil.which('ffmpeg')
    if not executable:
        raise WorkerError('FFmpeg is missing from PATH.')
    try:
        subprocess.run(
            [str(Path(executable).absolute()), '-nostdin', '-hide_banner', '-loglevel', 'error',
             '-xerror', '-y', *args], cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        raise WorkerError('FFmpeg failed; check the local WAV inputs, disk and FFmpeg build.') from None


def has_coverage(start, end, intervals):
    cursor, missing = start, 0
    for left, right in sorted(intervals):
        left, right = max(start, left), min(end, right)
        if right <= max(cursor, left):
            continue
        missing += max(0, left - cursor)
        cursor = right
    missing += end - cursor
    # Allow setup and packet timing jitter, but not most of a short window.
    return missing <= min(MAX_COVERAGE_GAP_MS, (end - start) // 10)


def audio_status(folder, session):
    tracks = list(track_files(folder, session))
    if not tracks:
        return 'unavailable'
    windows = session.get('audioExpected', [])
    if not isinstance(windows, list):
        raise WorkerError('A finalized manifest has invalid audio coverage metadata.')
    partial = session.get('interrupted') or any(seg.get('failed') or seg.get('interrupted') for seg in session['segments'])
    coverage = {}
    by_id = {}
    for seg, _, start, end in tracks:
        coverage.setdefault(seg.get('participant'), []).append((start, end))
        by_id[seg['id']] = [(start, end)]
    if not windows:  # Older manifests only describe the announced track intervals.
        for seg in session['segments']:
            start, end = seg['offsetMs'], min(seg['endMs'], session['durationMs'])
            if start < end and not has_coverage(start, end, by_id.get(seg['id'], [])):
                partial = True
    for window in windows:
        if (not isinstance(window, dict) or not isinstance(window.get('participant'), str)
                or type(window.get('startMs')) is not int or type(window.get('endMs')) is not int
                or not 0 <= window['startMs'] <= window['endMs']):
            raise WorkerError('A finalized manifest has an invalid audio coverage window.')
        if not has_coverage(window['startMs'], window['endMs'], coverage.get(window['participant'], [])):
            partial = True
    return 'partial' if partial else 'done'


def make_mix(folder, session):
    duration = session['durationMs']
    if not duration:
        return
    tracks = list(track_files(folder, session))
    with temporary_file(folder, '.m4a') as output, temporary_file(folder, '.filter') as graph:
        if tracks:
            inputs, chains, pads = [], [], []
            for i, (_, path, start, end) in enumerate(tracks):
                inputs.extend(('-protocol_whitelist', 'file', '-f', 'wav', '-i', './' + path.name))
                pads.append(f'[a{i}]')
                chains.append(
                    f'[{i}:a:0]atrim=duration={seconds(end - start)},asetpts=PTS-STARTPTS,'
                    f'aformat=sample_rates=48000:channel_layouts=mono,adelay={start}:all=1{pads[-1]}'
                )
            chains.append(''.join(pads) + f'amix=inputs={len(pads)}:normalize=0,'
                          'alimiter=limit=0.95:level=0:latency=1,apad[out]')
            graph.write_text(';\n'.join(chains), encoding='ascii')
            inputs.extend(('-filter_complex_script', graph.name, '-map', '[out]'))
        else:
            raise WorkerError('No audio tracks were captured.')
        ffmpeg([*inputs, '-t', seconds(duration), '-map_metadata', '-1', '-vn', '-c:a', 'aac',
                '-b:a', '96k', '-movflags', '+faststart', output.name], folder)
        if not output.stat().st_size:
            raise WorkerError('FFmpeg produced an empty mix.')
        publish(output, folder / ARTIFACTS['mix'])


def load_model(download=False):
    configured = os.environ.get('COACHING_WHISPER_MODEL_DIR')
    revision = os.environ.get('COACHING_WHISPER_MODEL_REVISION', '').strip().lower()
    if not configured and not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise WorkerError('Set COACHING_WHISPER_MODEL_REVISION to a full 40-hex commit SHA or set a pinned COACHING_WHISPER_MODEL_DIR.')
    try:
        from faster_whisper import WhisperModel, download_model
    except (ImportError, OSError):
        raise WorkerError('Install the worker requirements to enable transcription.') from None
    try:
        if configured:
            location = Path(configured).resolve()
        else:
            location = Path(download_model('small', revision=revision, local_files_only=not download))
        # A missing tokenizer would otherwise make faster-whisper contact Hugging Face.
        if not (location / 'tokenizer.json').is_file():
            raise WorkerError('The local Whisper small model is missing tokenizer.json.')
        return WhisperModel(str(location), device='cpu', compute_type='int8', cpu_threads=3,
                            num_workers=1, local_files_only=True)
    except WorkerError:
        raise
    except Exception:
        raise WorkerError('Cannot load the local Whisper small model; run preflight for setup.') from None


def make_transcript(folder, session, model):
    merged = []
    tracks = list(track_files(folder, session))
    if not tracks:
        raise WorkerError('No audio tracks were captured.')
    for seg, path, start, end in tracks:
        try:
            whisper = model()
            from faster_whisper.audio import decode_audio

            audio = decode_audio(str(path), sampling_rate=16000)[:(end - start) * 16]
            if not audio.size:
                raise WorkerError('A WAV track contains no samples.')
            chunks, _ = whisper.transcribe(audio, vad_filter=True)
            for chunk in chunks:
                start_ms = max(start, start + round(chunk.start * 1000))
                end_ms = min(end, start + round(chunk.end * 1000))
                text = chunk.text.strip()
                if end_ms > start_ms and text:
                    merged.append({'segmentId': seg['id'], 'name': seg['name'],
                                   'startMs': start_ms, 'endMs': end_ms, 'text': text})
        except WorkerError:
            raise
        except Exception:
            raise WorkerError('Local transcription failed for a WAV track.') from None
    merged.sort(key=lambda line: (line['startMs'], line['endMs'], line['segmentId']))
    write_json(folder / ARTIFACTS['transcript'], {'segments': merged})


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Do not forward the database token or client details.


class Baserow:
    def __init__(self):
        base = os.environ.get('COACHING_BASEROW_URL', '').strip().rstrip('/')
        table = os.environ.get('COACHING_BASEROW_TABLE', '').strip()
        self.token = os.environ.get('COACHING_BASEROW_TOKEN', '').strip()
        if not base or not re.fullmatch(r'[1-9][0-9]*', table) or not self.token:
            raise WorkerError('Set COACHING_BASEROW_URL, COACHING_BASEROW_TABLE and COACHING_BASEROW_TOKEN.')
        try:
            parsed = urlsplit(base)
            host = parsed.hostname
            parsed.port  # Validate the optional port.
        except ValueError:
            raise WorkerError('Invalid Baserow URL.') from None
        loopback = parsed.scheme == 'http' and host in ('localhost', '127.0.0.1', '::1')
        if (not host or (parsed.scheme != 'https' and not loopback) or parsed.username is not None
                or parsed.query or parsed.fragment):
            raise WorkerError('Use an HTTPS Baserow URL (HTTP is allowed for loopback only).')
        api = base if parsed.path.endswith('/api') else base + '/api'
        self.fields_url = f'{api}/database/fields/table/{table}/'
        self.rows_url = f'{api}/database/rows/table/{table}/'
        self.names = [os.environ.get('COACHING_BASEROW_' + env, default).strip() for env, default in (
            ('CALL_ID_FIELD', 'Call ID'), ('EMAIL_FIELD', 'Client email'),
            ('START_TIME_FIELD', 'Start time'), ('DURATION_FIELD', 'Duration seconds'),
        )]
        if not all(self.names) or len(set(self.names)) != len(self.names) or 'id' in self.names:
            raise WorkerError('Use four distinct Baserow field names other than the reserved name id.')
        self.fields = None
        self.opener = build_opener(NoRedirect())

    def request(self, url, params=None, payload=None):
        if params:
            url += '?' + urlencode(params)
        try:
            request = Request(url, data=None if payload is None else json.dumps(payload).encode('utf-8'),
                              headers={'Authorization': 'Token ' + self.token,
                                       'Accept': 'application/json', 'Content-Type': 'application/json'})
            with self.opener.open(request, timeout=20) as response:
                data = response.read(2_000_001)
            if len(data) > 2_000_000:
                raise WorkerError('Baserow returned an oversized response.')
            return json.loads(data)
        except HTTPError as exc:
            code = exc.code
            exc.close()
            raise WorkerError(f'Baserow returned HTTP {code}.') from None
        except (URLError, HTTPException, OSError, ValueError, RecursionError):
            raise WorkerError('Baserow request failed or returned invalid JSON.') from None

    def load_fields(self):
        fields = self.request(self.fields_url)
        if not isinstance(fields, list):
            raise WorkerError('Baserow returned an invalid field schema.')
        by_name = {f['name']: f for f in fields if isinstance(f, dict) and isinstance(f.get('name'), str)}
        accepted = ({'text'}, {'text', 'email'}, {'text', 'date'}, {'number', 'text'})
        self.fields = None
        selected = [by_name.get(name, {}) for name in self.names]
        for field, types in zip(selected, accepted):
            if (type(field.get('id')) is not int or field.get('type') not in types
                    or (field['type'] == 'date' and not field.get('date_include_time'))):
                raise WorkerError('Baserow fields are missing or have incompatible types.')
        self.fields = selected

    def lookup(self, call_id):
        if self.fields is None:
            self.load_fields()
        id_field = self.fields[0]['id']
        key = f'field_{id_field}'
        response = self.request(self.rows_url, {'size': 2, 'include': key, f'filter__{key}__equal': call_id})
        if not isinstance(response, dict) or type(response.get('count')) is not int:
            raise WorkerError('Baserow returned an invalid row lookup.')
        rows = response.get('results')
        if response['count'] > 1:
            raise WorkerError('Baserow contains multiple rows for one Call ID.')
        if not isinstance(rows, list) or response['count'] != len(rows) or response.get('next'):
            raise WorkerError('Baserow returned an incomplete row lookup.')
        if not rows:
            return None
        row = rows[0]
        if not isinstance(row, dict) or row.get(key) != call_id:
            raise WorkerError('Baserow lookup did not return the exact Call ID.')
        return self.row_id(row)

    @staticmethod
    def row_id(row):
        if not isinstance(row, dict) or type(row.get('id')) is not int or row['id'] <= 0:
            raise WorkerError('Baserow did not return a valid row ID.')
        return row['id']

    def sync(self, session):
        call_id = session['id']
        row_id = self.lookup(call_id)
        if row_id is not None:
            return row_id
        email = session.get('email')
        if not isinstance(email, str):
            raise WorkerError('A finalized manifest has an invalid client email.')
        if not email and self.fields[1]['type'] == 'email':
            email = None
        started = session.get('startedAt')
        try:
            if type(started) is int:
                started = datetime.fromtimestamp(started / 1000, tz=timezone.utc)
            elif isinstance(started, str):
                started = datetime.fromisoformat(started.replace('Z', '+00:00'))
            if not isinstance(started, datetime) or started.tzinfo is None:
                raise ValueError
            started = started.astimezone(timezone.utc).isoformat(timespec='milliseconds')
        except (ValueError, OSError, OverflowError):
            raise WorkerError('A finalized manifest has an invalid start time.') from None
        elapsed = session['durationMs'] / 1000
        if self.fields[3]['type'] == 'text':
            elapsed = seconds(session['durationMs'])
        body = dict(zip(self.names, (call_id, email, started, elapsed)))
        return self.row_id(self.request(self.rows_url, {'user_field_names': 'true'}, body))


def read_state(folder):
    path = folder / 'worker.json'
    if file_kind(path) is None:
        return {'version': 1, 'jobs': {name: {'status': 'pending', 'attempts': 0} for name in JOBS}}
    state = read_json(path)
    jobs = state.get('jobs')
    if state.get('version') != 1 or not isinstance(jobs, dict):
        raise WorkerError('worker.json uses an unknown state format.')
    for name in JOBS:
        job = jobs.get(name)
        if (not isinstance(job, dict) or job.get('status') not in
                ('pending', 'running', 'retry', 'done', 'skipped', 'unavailable', 'partial')
                or type(job.get('attempts')) is not int or job['attempts'] < 0
                or (job['status'] == 'retry' and type(job.get('retryAt')) is not int)):
            raise WorkerError('worker.json has an invalid job state.')
    return state


def process_session(folder, session, model, baserow, retry_now):
    state = read_state(folder)
    state_path = folder / 'worker.json'
    failed = False
    for path in folder.glob(TEMP_PREFIX + '*'):
        if file_kind(path) == 'file':
            path.unlink()
    operations = {
        'mix': lambda: make_mix(folder, session),
        'transcript': lambda: make_transcript(folder, session, model),
        'baserow': lambda: baserow().sync(session),
    }
    try:
        audio = audio_status(folder, session)
    except (WorkerError, OSError) as exc:
        audio = exc
    for name in JOBS:
        job = state['jobs'][name]
        if name == 'baserow' and session['durationMs'] <= ROW_THRESHOLD_MS:
            if job['status'] != 'skipped':
                state['jobs'][name] = {'status': 'skipped', 'attempts': job['attempts']}
                write_json(state_path, state)
            continue
        expected = audio if name in ARTIFACTS else 'done'
        if job['status'] == expected or (
            name in ARTIFACTS and job['status'] == 'done' and expected == 'partial'
        ):
            if name not in ARTIFACTS or expected == 'unavailable':
                continue
            artifact_kind = file_kind(folder / ARTIFACTS[name])
            if artifact_kind == 'file':
                continue
        if job['status'] == 'retry' and not retry_now and job['retryAt'] > time.time():
            failed = True
            continue
        attempts = job['attempts'] + 1
        job = state['jobs'][name] = {'status': 'running', 'attempts': attempts}
        write_json(state_path, state)
        try:
            if isinstance(expected, (WorkerError, OSError)):
                raise expected
            if expected == 'unavailable':
                job['error'] = 'No source audio is available. Existing exports, if any, were kept.'
                print(f'{name}: {job["error"]}', file=sys.stderr)
            else:
                result = operations[name]()
        except (WorkerError, OSError) as exc:
            message = str(exc) if isinstance(exc, WorkerError) else 'Local archive I/O failed.'
            job.update(status='retry', error=message,
                       retryAt=int(time.time()) + min(3600, 30 * 2 ** min(attempts - 1, 7)))
            print(f'{name}: {message}', file=sys.stderr)
            failed = True
        else:
            job['status'] = expected
            if name == 'baserow':
                job['rowId'] = result
        write_json(state_path, state)
    return failed


def run(root, args):
    model = None
    client = None

    def get_model():
        nonlocal model
        if model is None:
            model = load_model()
        return model

    def get_baserow():
        nonlocal client
        if client is None:
            client = Baserow()
        return client

    while True:
        failed = False
        for folder in session_dirs(root):
            try:
                with archive_lock(root):
                    session = load_session(folder)
                    if session is not None:
                        failed |= process_session(folder, session, get_model, get_baserow, args.retry_now)
            except ArchiveBusy:
                if args.once:
                    raise
                break  # Another worker or an operator holds the archive lock.
            except (WorkerError, OSError) as exc:
                failed = True
                print(str(exc) if isinstance(exc, WorkerError) else 'Local archive I/O failed.',
                      file=sys.stderr)
        if args.once:
            return int(failed)
        time.sleep(args.poll_seconds)


def preflight(root, download):
    def disk():
        if shutil.disk_usage(root).free < 1024 ** 3:
            raise WorkerError('Keep at least 1 GiB free on the archive volume for preflight.')
        with archive_lock(root), temporary_file(root, '.probe') as temp:
            temp.write_bytes(b'coaching worker preflight')
            sync_directory(root)

    def audio():
        with temporary_file(root, '.m4a') as temp:
            ffmpeg(['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono', '-t', '0.1',
                    '-c:a', 'aac', temp.name], root)

    def db():
        Baserow().lookup('00000000-0000-0000-0000-000000000000')

    failed = False
    for label, check in [('Disk', disk), ('FFmpeg', audio), ('Whisper', lambda: load_model(download)),
                         ('Baserow read and schema', db)]:
        try:
            check()
        except (WorkerError, OSError) as exc:
            failed = True
            detail = str(exc) if isinstance(exc, WorkerError) else 'Local archive I/O failed.'
            print(f'{label}: {detail}', file=sys.stderr)
        else:
            print(f'{label}: OK')
    return int(failed)


def find(root, args):
    results = []
    with archive_lock(root):
        for folder in session_dirs(root):
            if args.id and folder.name.lower() != args.id.lower():
                continue
            session = load_session(folder)
            if session is None:
                continue
            email = session.get('email')
            if args.email is not None and (not isinstance(email, str) or
                                           email.strip().casefold() != args.email):
                continue
            results.append({k: session.get(k) for k in ('id', 'startedAt', 'durationMs')})
    print(json.dumps(results, indent=2))


def export_entries(folder):
    for path in sorted(folder.iterdir()):
        if path.name.startswith(TEMP_PREFIX):
            continue
        kind = file_kind(path)
        if kind == 'dir':
            yield from export_entries(path)
        elif kind == 'file':
            yield path
        else:
            raise WorkerError('The archive contains a link or unsupported file type.')


def export_session(root, folder, requested):
    dest = Path(requested).absolute()
    parent = dest.parent.resolve(strict=True)
    dest = parent / dest.name
    if dest.is_relative_to(root):
        raise WorkerError('Choose an export destination outside the archive.')
    if file_kind(dest) is not None:
        raise WorkerError('The export destination already exists.')
    # Write a complete private ZIP before publishing it without overwriting an existing file.
    with temporary_file(parent, '.zip') as temp:
        with zipfile.ZipFile(temp, 'w', compression=zipfile.ZIP_DEFLATED) as out:
            for path in export_entries(folder):
                out.write(path, path.relative_to(folder).as_posix())
        with temp.open('r+b') as stream:
            os.fsync(stream.fileno())
        os.link(temp, dest)
        sync_directory(parent)


def manage(root, args):
    with archive_lock(root):
        folder = root / args.id
        tombstone = root / ('.worker-delete-' + args.id)
        if args.command == 'delete' and file_kind(tombstone) == 'dir':
            # Resume a previously authorized delete interrupted after the rename.
            shutil.rmtree(tombstone)
            sync_directory(root)
            return
        if load_session(folder) is None:
            raise WorkerError('No finalized session exists for that ID.')
        if args.command == 'export':
            export_session(root, folder, args.output)
        else:
            if file_kind(tombstone) is not None:
                raise WorkerError('The deletion staging path is already occupied.')
            # Rename first so incomplete filesystem deletion cannot requeue any job.
            folder.rename(tombstone)
            sync_directory(root)
            shutil.rmtree(tombstone)
            sync_directory(root)


def cli_uuid(value):
    if not valid_uuid(value):
        raise argparse.ArgumentTypeError('expected a hyphenated UUID')
    return value.lower()


def positive_seconds(value):
    if not re.fullmatch(r'[1-9][0-9]{0,5}', value):
        raise argparse.ArgumentTypeError('expected positive whole seconds')
    return int(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    cmd = commands.add_parser('preflight', help='check archive disk, FFmpeg, local model and Baserow reads')
    cmd.add_argument('--download-model', action='store_true',
                     help='cache Whisper small at COACHING_WHISPER_MODEL_REVISION (full commit SHA)')
    cmd = commands.add_parser('run', help='process finalized archives (no automatic deletion)')
    cmd.add_argument('--once', action='store_true', help='run one scan; exit 1 if any job needs retry')
    cmd.add_argument('--poll-seconds', type=positive_seconds, default=30)
    cmd.add_argument('--retry-now', action='store_true', help='ignore retry backoff on a single scan')
    cmd = commands.add_parser('find', help='list finalized session IDs, start times and durations as JSON')
    cmd.add_argument('--id', type=cli_uuid)
    cmd.add_argument('--email', type=lambda value: value.strip().casefold())
    cmd = commands.add_parser('export', help='write a private ZIP of a finalized local session')
    cmd.add_argument('id', type=cli_uuid)
    cmd.add_argument('output', help='new ZIP file outside the archive, in a private directory')
    cmd = commands.add_parser('delete', help='permanently delete a finalized local session by UUID')
    cmd.add_argument('id', type=cli_uuid)
    args = parser.parse_args(argv)
    if args.command == 'run' and args.retry_now and not args.once:
        parser.error('--retry-now requires --once')
    try:
        root = archive_root()
        if args.command == 'run':
            return run(root, args)
        if args.command == 'preflight':
            return preflight(root, args.download_model)
        if args.command == 'find':
            find(root, args)
        else:
            manage(root, args)
        return 0
    except (WorkerError, OSError) as exc:
        print(str(exc) if isinstance(exc, WorkerError) else 'Local archive or export I/O failed.',
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    os.umask(0o077)
    sys.exit(main())
