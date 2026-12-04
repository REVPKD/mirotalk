#!/usr/bin/env python3
"""Loopback WebRTC audio recorder (Python 3.11+).

Set COACHING_RECORDER_TOKEN and COACHING_ARCHIVE_DIR before starting.
COACHING_RECORDER_PORT defaults to 8765. The archive and call directories
must already exist. Interrupted recordings may be recovered from .wav.part.
"""

import asyncio
import hmac
import logging
import os
import re
import time
import wave
from collections import OrderedDict
from pathlib import Path
from uuid import UUID

from aiohttp import web
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError
from av import AudioResampler


LOG = logging.getLogger('coaching-recorder')
RATE = 48_000
BATCH_BYTES = RATE * 2 // 5  # 200 ms of mono s16 PCM
NEGOTIATION_TIMEOUT = 15
CONNECT_TIMEOUT = 30


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def uuid_field(body, name):
    value = body.get(name)
    if isinstance(value, str) and len(value) == 36:
        try:
            if str(UUID(value)) == value.lower():
                return value
        except ValueError:
            pass
    raise RequestError(400, f'{name} must be a UUID')


async def json_object(request):
    try:
        body = await request.json()
    except (ValueError, LookupError) as exc:
        raise RequestError(400, 'Expected a JSON object') from exc
    if not isinstance(body, dict):
        raise RequestError(400, 'Expected a JSON object')
    return body


def offer_description(body):
    sdp = body.get('sdp')
    if body.get('type') != 'offer' or not isinstance(sdp, str):
        raise RequestError(400, 'Expected an SDP offer')
    media = re.findall(r'^m=(.*)$', sdp, re.MULTILINE)
    if len(media) != 1 or not media[0].startswith('audio '):
        raise RequestError(400, 'Offer must contain exactly one audio media section')
    if not re.search(r'^a=candidate:', sdp, re.MULTILINE):
        raise RequestError(400, 'Offer must include gathered ICE candidates')
    return RTCSessionDescription(sdp=sdp, type='offer')


def ice_configuration(body):
    servers = body.get('iceServers', [])
    if not isinstance(servers, list):
        raise RequestError(400, 'iceServers must be an array')
    result = []
    for entry in servers:
        if not isinstance(entry, dict):
            raise RequestError(400, 'Invalid ICE server')
        urls = entry.get('urls')
        urls = [urls] if isinstance(urls, str) else urls
        username = entry.get('username')
        credential = entry.get('credential')
        if (not isinstance(urls, list) or not urls or
                any(not isinstance(url, str) or not re.fullmatch(
                    r'(?:stun|stuns|turn|turns):\S+', url) for url in urls) or
                (username is not None and not isinstance(username, str)) or
                (credential is not None and not isinstance(credential, str)) or
                entry.get('credentialType', 'password') != 'password'):
            raise RequestError(400, 'Invalid ICE server URLs or credentials')
        result.append(RTCIceServer(urls=urls, username=username, credential=credential))
    # An explicit empty list prevents aiortc from adding a public STUN server.
    return RTCConfiguration(iceServers=result)


def private_file(path, flags):
    return os.open(path, flags, 0o600)


class Recording:
    def __init__(self, peer, destination):
        self.peer = peer
        self.destination = destination
        self.partial = destination.with_suffix('.wav.part')
        self.negotiated = asyncio.Event()
        self.accepted = False
        self.track = None
        self.file = None
        self.wav = None
        self.capture = None
        self.finish_task = None
        self.connect_timer = None
        self.error = None
        self.started_at = None
        self.resampler = AudioResampler(format='s16', layout='mono', rate=RATE)
        self.pending = bytearray()

    def open(self):
        if os.path.lexists(self.destination):
            raise FileExistsError(self.destination)
        self.file = open(self.partial, 'xb', buffering=0, opener=private_file)
        self.wav = wave.open(self.file, 'wb')
        self.wav.setparams((1, 2, RATE, 0, 'NONE', 'not compressed'))
        self.wav.writeframes(b'')  # Write a valid header before any RTP arrives.
        # Another process could have published between our check and exclusive open.
        if os.path.lexists(self.destination):
            raise FileExistsError(self.destination)

    def collect(self, frames):
        for frame in frames:
            # Plane storage can include alignment padding beyond the PCM samples.
            self.pending.extend(bytes(frame.planes[0])[:frame.samples * 2])
        if len(self.pending) >= BATCH_BYTES:
            self.flush()

    def flush(self):
        if self.pending:
            if self.file.tell() + len(self.pending) - 8 > 0xFFFFFFFF:
                raise OSError('Recording reached the WAV size limit')
            self.wav.writeframes(self.pending)  # Update RIFF sizes with each batch.
            self.pending.clear()

    async def read_audio(self, finish):
        try:
            while True:
                frames = self.resampler.resample(await self.track.recv())
                if frames and self.started_at is None:
                    self.started_at = time.time_ns() // 1_000_000
                self.collect(frames)
        except MediaStreamError:
            finish(self)
        except Exception:
            LOG.exception('Could not capture recording %s', self.destination.stem)
            self.error = (500, 'Recording failed while capturing audio')
            finish(self)

    async def finalize(self):
        # Stop may arrive while setLocalDescription is gathering ICE candidates.
        await self.negotiated.wait()
        if self.connect_timer is not None:
            self.connect_timer.cancel()
        if self.capture is not None:
            self.capture.cancel()
            await asyncio.gather(self.capture, return_exceptions=True)
        try:
            if self.file is not None:
                try:
                    if self.accepted and self.error is None:
                        if self.pending or self.wav.getnframes():
                            self.collect(self.resampler.resample(None))
                        self.flush()
                finally:
                    try:
                        self.wav.close()
                        if self.accepted:
                            os.fsync(self.file.fileno())
                    finally:
                        self.file.close()
                if not self.accepted:
                    self.partial.unlink()
                elif self.error is None:
                    if self.wav.getnframes() == 0:
                        self.partial.unlink()
                        self.error = (422, 'No audio was received')
                    else:
                        self.partial.replace(self.destination)
        except Exception:
            LOG.exception('Could not finalize recording %s', self.destination.stem)
            self.error = (500, 'Could not finalize recording')
        finally:
            try:
                await self.peer.close()
            except Exception:
                LOG.exception('Could not close peer %s', self.destination.stem)
                self.error = self.error or (500, 'Could not close recorder peer')
        return self.error if self.accepted else (self.error or (409, 'Recording did not start'))


def create_app(archive, token):
    archive = Path(archive).resolve(strict=True)
    if not archive.is_dir() or not token or any(c.isspace() for c in token):
        raise ValueError('A valid archive directory and bearer token are required')
    expected = b'Bearer ' + token.encode('ascii')
    active = {}
    outcomes = OrderedDict()
    closing = False

    @web.middleware
    async def authenticate(request, handler):
        headers = request.headers.getall('Authorization', [])
        value = headers[0].encode('utf-8', 'surrogateescape') if len(headers) == 1 else b''
        if not hmac.compare_digest(value, expected):
            return web.json_response({'error': 'Unauthorized'}, status=401,
                                     headers={'WWW-Authenticate': 'Bearer'})
        try:
            return await handler(request)
        except RequestError as exc:
            return web.json_response({'error': str(exc)}, status=exc.status)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({'error': 'Request body too large'}, status=413)

    async def finish_recording(record):
        outcome = (await record.finalize(), record.started_at)
        ident = record.destination.stem.lower()
        active.pop(ident)
        if record.accepted:
            outcomes[ident] = outcome
            if len(outcomes) > 1024:
                outcomes.popitem(last=False)
        return outcome

    def finish(record):
        if record.finish_task is None:
            record.finish_task = asyncio.create_task(finish_recording(record))
        return record.finish_task

    async def offer(request):
        body = await json_object(request)
        segment = uuid_field(body, 'id')
        ident = segment.lower()
        call = uuid_field(body, 'callId')
        description = offer_description(body)
        configuration = ice_configuration(body)
        if closing:
            raise RequestError(503, 'Recorder is shutting down')
        if ident in active or ident in outcomes:
            raise RequestError(409, 'Recording ID already used')
        folder = archive / call
        try:
            if folder.resolve(strict=True) != folder or not folder.is_dir():
                raise RequestError(404, 'Call directory does not exist in the archive')
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise RequestError(404, 'Call directory does not exist') from exc
        except OSError as exc:
            LOG.exception('Could not access call directory %s', call)
            raise RequestError(500, 'Could not access call directory') from exc

        try:
            peer = RTCPeerConnection(configuration)
        except (ValueError, TypeError) as exc:
            raise RequestError(400, 'Invalid ICE configuration') from exc
        record = Recording(peer, folder / f'{segment}.wav')
        active[ident] = record

        @peer.on('track')
        def on_track(track):
            record.track = track

        @peer.on('connectionstatechange')
        @peer.on('iceconnectionstatechange')
        def on_state_change():
            if peer.connectionState == 'connected' and record.connect_timer is not None:
                record.connect_timer.cancel()
            if ({peer.connectionState, peer.iceConnectionState} &
                    {'failed', 'closed', 'disconnected'}):
                finish(record)

        try:
            async with asyncio.timeout(NEGOTIATION_TIMEOUT):
                try:
                    await peer.setRemoteDescription(description)
                    if record.track is None or record.track.kind != 'audio':
                        raise RequestError(400, 'Offer must send one audio track')
                    answer = await peer.createAnswer()
                except (ValueError, TypeError, AssertionError, IndexError, KeyError, AttributeError) as exc:
                    raise RequestError(400, 'Invalid SDP offer') from exc
                record.open()
                await peer.setLocalDescription(answer)
                answer = peer.localDescription
                if peer.iceGatheringState != 'complete' or not re.search(
                        r'^a=candidate:', answer.sdp, re.MULTILINE):
                    raise RequestError(503, 'Recorder gathered no ICE candidates')
            if record.finish_task is not None:
                raise RequestError(409, 'Recording ended during negotiation')
            record.connect_timer = asyncio.get_running_loop().call_later(
                CONNECT_TIMEOUT, lambda: finish(record) if peer.connectionState != 'connected' else None)
            record.capture = asyncio.create_task(record.read_audio(finish))
            record.accepted = True
            return web.json_response({'sdp': answer.sdp, 'type': answer.type})
        except FileExistsError as exc:
            raise RequestError(409, 'Recording file already exists') from exc
        except TimeoutError as exc:
            raise RequestError(504, 'WebRTC negotiation timed out') from exc
        except RequestError:
            raise
        except Exception as exc:
            LOG.exception('Could not start recording %s', ident)
            raise RequestError(500, 'Could not start recording') from exc
        finally:
            record.negotiated.set()
            if not record.accepted:
                await asyncio.shield(finish(record))

    async def stop(request):
        ident = uuid_field(await json_object(request), 'id').lower()
        if ident in active:
            error, started_at = await asyncio.shield(finish(active[ident]))
        elif ident in outcomes:
            error, started_at = outcomes[ident]
        else:
            raise RequestError(404, 'Unknown recording ID')
        if error is not None:
            raise RequestError(*error)
        return web.json_response({'ok': True, 'startedAtMs': started_at})

    async def health(_request):
        return web.json_response({'ok': not closing}, status=503 if closing else 200)

    async def shutdown(_app):
        nonlocal closing
        closing = True
        await asyncio.gather(*(finish(record) for record in list(active.values())))

    app = web.Application(middlewares=[authenticate], client_max_size=128 * 1024)
    app.add_routes([web.post('/offer', offer), web.post('/stop', stop), web.get('/health', health)])
    app.on_shutdown.append(shutdown)
    return app


def main():
    logging.basicConfig(level=logging.INFO)
    try:
        token = os.environ['COACHING_RECORDER_TOKEN']
        archive = os.environ['COACHING_ARCHIVE_DIR']
        port = int(os.environ.get('COACHING_RECORDER_PORT', '8765'))
        if not 1 <= port <= 65535 or not archive:
            raise ValueError('Invalid port or archive directory')
        app = create_app(archive, token)
    except (KeyError, ValueError, OSError) as exc:
        raise SystemExit(f'Invalid recorder configuration: {exc}') from exc
    web.run_app(app, host='127.0.0.1', port=port)


if __name__ == '__main__':
    main()
