/* global Swal */
const CoachingCapture = (() => {
    let captureEnabled = false;
    let consentVersion = null;
    let settingsPromise;
    let socket;
    let room;
    let audio;
    let camera;
    let iceServers = null;
    let active = false;
    let pc = null;
    let generation = 0;
    let negotiating = false;
    let retryAt = 0;
    let timer;

    function consent() {
        settingsPromise ??= (async () => {
            try {
                const response = await fetch('/coaching/config', { cache: 'no-store' });
                if (!response.ok) throw new Error('Call settings unavailable');
                const settings = await response.json();
                captureEnabled = settings.captureEnabled === true;
                consentVersion = settings.consentVersion ?? null;
            } catch {
                await Swal.fire({
                    title: 'Could not load call settings',
                    text: 'Reload the page to try again.',
                    customClass: { container: 'coaching-consent-dialog' },
                });
                return false;
            }
            if (!consentVersion) return true;
            const result = await Swal.fire({
                title: 'Recording and transcription',
                text:
                    'When at least two people are in the call, the server records and transcribes the audio. ' +
                    'Every ten minutes of active call time it also saves a JPG from each active camera, excluding ' +
                    'private or disabled cameras and shared screens. The files are kept until manually deleted. ' +
                    'Do you agree to join on these terms?',
                confirmButtonText: 'Agree and continue',
                cancelButtonText: 'Decline',
                showCancelButton: true,
                focusCancel: true,
                allowOutsideClick: false,
                customClass: { container: 'coaching-consent-dialog' },
            });
            return result.isConfirmed;
        })();
        return settingsPromise;
    }

    function close(sendStop) {
        generation++;
        if (!pc) return;
        pc.close();
        pc = null;
        if (sendStop && socket.connected) socket.emit('coaching:stop', room());
    }

    function snapshot(interval) {
        const current = camera();
        const track = current.video?.srcObject?.getVideoTracks?.()[0];
        let reason;
        let jpeg;
        if (current.private) reason = 'privacy-mode';
        else if (!current.enabled) reason = 'camera-off';
        else if (
            !current.video?.videoWidth ||
            !track?.enabled ||
            track !== current.track ||
            track.readyState !== 'live'
        ) {
            reason = 'camera-unavailable';
        } else {
            try {
                const canvas = document.createElement('canvas');
                const scale = Math.min(1, 960 / Math.max(current.video.videoWidth, current.video.videoHeight));
                canvas.width = Math.round(current.video.videoWidth * scale);
                canvas.height = Math.round(current.video.videoHeight * scale);
                canvas.getContext('2d').drawImage(current.video, 0, 0, canvas.width, canvas.height);
                jpeg = canvas.toDataURL('image/jpeg', 0.72).split(',')[1];
                if (!jpeg || jpeg.length > 450000) {
                    jpeg = undefined;
                    reason = 'capture-failed';
                }
            } catch {
                reason = 'capture-failed';
            }
        }
        socket.emit('coaching:snapshotResult', room(), { interval, jpeg, reason });
    }

    function setup(connection, options) {
        connection.on('coaching:ended', () => location.assign('/call'));
        if (!captureEnabled) return;
        socket = connection;
        ({ room, audio, camera } = options);
        socket.on('coaching:state', (state) => {
            active = state.active === true;
            if (!active) close(false);
            void sync();
        });
        socket.on('coaching:consentRequired', () => location.assign('/call'));
        socket.on('coaching:snapshot', snapshot);
        socket.on('disconnect', () => {
            active = false;
            iceServers = null;
            close(false);
        });
        timer = setInterval(sync, 1200);
        window.addEventListener(
            'pagehide',
            () => {
                clearInterval(timer);
                close(true);
            },
            { once: true }
        );
    }

    function waitForIce(connection) {
        if (connection.iceGatheringState === 'complete') return Promise.resolve();
        return new Promise((resolve) => {
            const done = () => {
                clearTimeout(timeout);
                connection.removeEventListener('icegatheringstatechange', changed);
                resolve();
            };
            const changed = () => {
                if (connection.iceGatheringState === 'complete') done();
            };
            const timeout = setTimeout(done, 6500);
            connection.addEventListener('icegatheringstatechange', changed);
        });
    }

    async function sync() {
        if (!active || !iceServers || !socket.connected || negotiating || Date.now() < retryAt) return;
        const track = audio();
        if (!track || track.readyState !== 'live') {
            if (pc) close(true);
            return;
        }
        if (pc) {
            const sender = pc.getSenders()[0];
            if (sender && sender.track !== track) {
                try {
                    await sender.replaceTrack(track);
                } catch {
                    close(true);
                }
            }
            return;
        }
        negotiating = true;
        const attempt = ++generation;
        try {
            const connection = new RTCPeerConnection({ iceServers });
            pc = connection;
            connection.addTransceiver(track, { direction: 'sendonly' });
            connection.addEventListener('connectionstatechange', () => {
                if (pc !== connection) return;
                if (connection.connectionState === 'failed' || connection.connectionState === 'disconnected') {
                    close(true);
                    retryAt = Date.now() + 2000;
                }
            });
            await connection.setLocalDescription(await connection.createOffer());
            await waitForIce(connection);
            if (attempt !== generation) return;
            const { type, sdp } = connection.localDescription;
            const answer = await new Promise((resolve, reject) => {
                socket
                    .timeout(18000)
                    .volatile.emit('coaching:offer', room(), { type, sdp }, (err, result) =>
                        err ? reject(err) : resolve(result)
                    );
            });
            if (attempt !== generation) return;
            if (!answer) throw new Error('Recorder unavailable');
            await connection.setRemoteDescription(answer);
            setTimeout(() => {
                if (pc === connection && connection.connectionState !== 'connected') {
                    close(true);
                }
            }, 12000);
        } catch {
            if (attempt === generation) {
                close(true);
                retryAt = Date.now() + 4000;
            }
        } finally {
            negotiating = false;
        }
    }

    return {
        consent,
        setup,
        version: () => consentVersion,
        setIce: (servers) => {
            iceServers = servers;
            void sync();
        },
    };
})();
