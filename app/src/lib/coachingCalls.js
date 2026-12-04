const fs = require('node:fs');
const path = require('node:path');
const { randomUUID, randomInt } = require('node:crypto');

const managed = /^coach-[a-f0-9]{32}$/;
const SNAPSHOT_REASONS = new Set(['camera-off', 'privacy-mode', 'camera-unavailable', 'capture-failed']);

function clientEmail(value) {
    if (typeof value !== 'string') return null;
    const email = value.trim().toLowerCase();
    return email.length <= 254 && /^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:[.][a-z0-9-]+)+$/i.test(email)
        ? email
        : null;
}

class CoachingCalls {
    constructor({
        root,
        recorder,
        token,
        grace = 60000,
        interval = 600000,
        iceServers,
        occupied,
        log,
        now = Date.now,
    }) {
        this.root = root;
        this.recorder = recorder;
        this.token = token;
        this.grace = grace;
        this.interval = interval;
        this.ice = iceServers;
        this.occupied = occupied;
        this.log = log;
        this.now = now;
        this.rooms = new Map();
        this.emails = new Map();
        this.reservations = new Map();
        if (root) fs.mkdirSync(root, { recursive: true, mode: 0o700 });
        for (const dir of root ? fs.readdirSync(root, { withFileTypes: true }) : []) {
            if (!dir.isDirectory() || !/^[a-f0-9-]{36}$/.test(dir.name)) continue;
            const file = path.join(root, dir.name, 'session.json');
            if (!fs.existsSync(file)) continue;
            const data = JSON.parse(fs.readFileSync(file, 'utf8'));
            if (!data.finalized) {
                data.finalized = true;
                data.interrupted = true;
                for (const segment of data.segments) segment.endMs ??= data.durationMs;
                for (const window of data.audioExpected || []) window.endMs ??= data.durationMs;
                for (const batch of Object.values(data.snapshots)) {
                    for (const row of Object.values(batch)) if (row.status === 'pending') row.status = 'no-response';
                }
                this.write(file, data);
            }
        }
        this.timer = setInterval(() => {
            try {
                this.tick();
            } catch {
                this.log.error('Coaching archive update failed');
            }
        }, 5000);
        this.timer.unref();
    }

    write(file, data) {
        fs.writeFileSync(file + '.tmp', JSON.stringify(data, null, 2), { mode: 0o600, flush: true });
        fs.renameSync(file + '.tmp', file);
    }

    resolve(email) {
        let channel = this.emails.get(email);
        if (channel && !this.canJoin(channel)) channel = null;
        if (!channel) {
            channel = 'coach-' + randomUUID().replaceAll('-', '');
            this.emails.set(email, channel);
            this.reservations.set(channel, { email, expires: this.now() + 3600000 });
        }
        return channel;
    }

    canJoin(channel) {
        const room = this.rooms.get(channel);
        const entry = this.reservations.get(channel);
        if (room && room.deadline !== null && room.deadline <= this.now() && !room.pending.size) this.finalize(room);
        if (entry && entry.expires <= this.now() && !this.rooms.has(channel)) {
            this.reservations.delete(channel);
            if (entry.email && this.emails.get(entry.email) === channel) this.emails.delete(entry.email);
        }
        return !managed.test(channel) || this.rooms.has(channel) || this.reservations.has(channel);
    }

    isEmailRoom(channel) {
        return managed.test(channel);
    }

    createNumber() {
        let handle;
        do {
            handle = String(randomInt(10000000, 100000000)) + String(randomInt(10000000, 100000000));
        } while (this.rooms.has(handle) || this.reservations.has(handle) || this.occupied(handle));
        this.reservations.set(handle, { email: '', expires: this.now() + 3600000 });
        return handle;
    }

    ensure(channel) {
        if (this.rooms.has(channel)) return this.rooms.get(channel);
        const id = randomUUID();
        const dir = this.root ? path.join(this.root, id) : null;
        const room = {
            channel,
            dir,
            members: new Map(),
            activeSince: null,
            deadline: null,
            pending: new Set(),
            next: 1,
            saved: false,
            elapsed: 0,
            data: {
                id,
                email: this.reservations.get(channel)?.email || '',
                startedAt: null,
                durationMs: 0,
                finalized: false,
                segments: [],
                audioExpected: [],
                snapshots: {},
            },
        };
        this.rooms.set(channel, room);
        return room;
    }

    duration(room, now = this.now()) {
        return room.elapsed + (room.activeSince === null ? 0 : Math.max(0, now - room.activeSince));
    }

    save(room) {
        if (!room.dir || !room.data.startedAt) return;
        if (!room.saved) fs.mkdirSync(room.dir, { mode: 0o700, recursive: true });
        room.data.durationMs = this.duration(room);
        this.write(path.join(room.dir, 'session.json'), room.data);
        room.saved = true;
    }

    enter(channel, socket, name, cameraStatus = () => null) {
        const room = this.ensure(channel);
        if (room.members.has(socket.id)) return;
        room.members.set(socket.id, { socket, name, cameraStatus, key: randomUUID(), segment: null, stopping: false });
        this.update(room);
    }

    leave(channel, socket) {
        const room = this.rooms.get(channel);
        const member = room?.members.get(socket.id);
        if (!member) return;
        this.endAudioWindow(room, member);
        this.requestSnapshots(room, this.now());
        for (const batch of Object.values(room.data.snapshots)) {
            if (batch[member.key]?.status === 'pending') batch[member.key].status = 'disconnected';
        }
        this.stop(room, member);
        room.members.delete(socket.id);
        this.update(room);
    }

    update(room) {
        const now = this.now();
        if (room.members.size >= 2 && room.activeSince === null) {
            room.activeSince = now;
            room.data.startedAt ??= new Date(now).toISOString();
            room.deadline = null;
        } else if (room.members.size < 2 && room.activeSince !== null) {
            room.elapsed = this.duration(room, now);
            room.activeSince = null;
            room.deadline = now + this.grace;
            for (const member of room.members.values()) {
                this.endAudioWindow(room, member);
                this.stop(room, member);
            }
        } else if (!room.members.size) {
            room.deadline ??= now + this.grace;
        }
        if (room.dir && room.activeSince !== null) {
            for (const member of room.members.values()) {
                if (member.audioWindow) continue;
                member.audioWindow = { participant: member.key, startMs: this.duration(room, now) };
                room.data.audioExpected.push(member.audioWindow);
            }
        }
        this.save(room);
        if (room.dir) {
            for (const { socket } of room.members.values())
                socket.emit('coaching:state', { active: room.activeSince !== null });
        }
    }

    endAudioWindow(room, member) {
        if (!member.audioWindow) return;
        member.audioWindow.endMs = this.duration(room);
        member.audioWindow = null;
    }

    async recorderRequest(route, body) {
        const response = await fetch(new URL(route, this.recorder), {
            method: 'POST',
            headers: { Authorization: 'Bearer ' + this.token, 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
            signal: AbortSignal.timeout(16000),
            redirect: 'error',
        });
        if (!response.ok) throw new Error('Recorder unavailable');
        return response.json();
    }

    async offer(channel, socket, offer) {
        const room = this.rooms.get(channel);
        const member = room?.members.get(socket.id);
        if (
            !member ||
            room.activeSince === null ||
            member.segment ||
            member.stopping ||
            offer?.type !== 'offer' ||
            typeof offer.sdp !== 'string' ||
            offer.sdp.length > 20000
        )
            return null;
        const segment = { id: randomUUID(), participant: member.key, name: member.name, offsetMs: this.duration(room) };
        try {
            member.segment = segment;
            room.data.segments.push(segment);
            this.save(room);
            segment.offer = this.recorderRequest('/offer', {
                id: segment.id,
                callId: room.data.id,
                sdp: offer.sdp,
                type: 'offer',
                iceServers: this.ice,
            });
            // The promise is runtime-only; archive only segment metadata.
            Object.defineProperties(segment, {
                offer: { enumerable: false },
                offeredAt: { value: this.now() },
            });
            const answer = await segment.offer;
            if (member.segment !== segment || room.activeSince === null) return null;
            return { type: answer.type, sdp: answer.sdp };
        } catch {
            segment.failed = true;
            this.stop(room, member);
            return null;
        }
    }

    stop(room, member) {
        const segment = member.segment;
        if (!segment) return;
        member.segment = null;
        member.stopping = true;
        segment.endMs = this.duration(room);
        const task = (async () => {
            await segment.offer?.catch(() => {});
            try {
                const { startedAtMs } = await this.recorderRequest('/stop', { id: segment.id });
                if (Number.isSafeInteger(startedAtMs)) {
                    segment.offsetMs = Math.min(
                        segment.endMs,
                        segment.offsetMs + Math.max(0, startedAtMs - segment.offeredAt)
                    );
                }
            } catch {
                segment.interrupted = true;
            } finally {
                member.stopping = false;
            }
        })();
        room.pending.add(task);
        task.finally(() => room.pending.delete(task));
    }

    snapshot(channel, socket, { interval, jpeg, reason } = {}) {
        const room = this.rooms.get(channel);
        const member = room?.members.get(socket.id);
        const row = member && room.data.snapshots[interval]?.[member.key];
        if (!row || row.status !== 'pending') return;
        if (row.expires <= this.now()) reason = 'no-response';
        else reason = member.cameraStatus() || reason;
        if (reason) jpeg = undefined;
        row.status = SNAPSHOT_REASONS.has(reason) || reason === 'no-response' ? reason : 'capture-failed';
        if (typeof jpeg === 'string' && jpeg.length <= 450000 && /^[A-Za-z0-9+/]+={0,2}$/.test(jpeg)) {
            const bytes = Buffer.from(jpeg, 'base64');
            if (
                bytes.length > 4 &&
                bytes[0] === 255 &&
                bytes[1] === 216 &&
                bytes.at(-2) === 255 &&
                bytes.at(-1) === 217
            ) {
                const file = String(interval) + '-' + member.key + '.jpg';
                fs.writeFileSync(path.join(room.dir, file), bytes, { mode: 0o600, flag: 'wx' });
                Object.assign(row, { status: 'saved', file });
            }
        }
        this.save(room);
    }

    tick() {
        const now = this.now();
        for (const [channel, entry] of this.reservations) {
            if (entry.expires <= now && !this.rooms.has(channel)) {
                this.reservations.delete(channel);
                if (entry.email) this.emails.delete(entry.email);
            }
        }
        for (const room of this.rooms.values()) {
            for (const batch of Object.values(room.data.snapshots)) {
                for (const row of Object.values(batch)) {
                    if (row.status === 'pending' && row.expires <= now) row.status = 'no-response';
                }
            }
            this.requestSnapshots(room, now);
            if (room.deadline !== null && room.deadline <= now && !room.pending.size) this.finalize(room);
            else this.save(room);
        }
    }

    requestSnapshots(room, now) {
        if (!room.dir || room.activeSince === null || this.duration(room, now) < room.next * this.interval) return;
        const interval = room.next++;
        const batch = (room.data.snapshots[interval] = {});
        for (const member of room.members.values()) {
            const reason = member.cameraStatus();
            batch[member.key] = { status: reason || 'pending', name: member.name, expires: now + 15000 };
            if (!reason) member.socket.emit('coaching:snapshot', interval);
        }
    }

    finalize(room) {
        if (room.saved) {
            room.data.finalized = true;
            for (const batch of Object.values(room.data.snapshots)) {
                for (const row of Object.values(batch)) if (row.status === 'pending') row.status = 'no-response';
            }
            this.save(room);
        }
        this.rooms.delete(room.channel);
        if (room.data.email) {
            this.reservations.delete(room.channel);
            this.emails.delete(room.data.email);
            for (const member of room.members.values()) member.socket.emit('coaching:ended');
        } else {
            for (const member of room.members.values())
                this.enter(room.channel, member.socket, member.name, member.cameraStatus);
        }
    }
}

module.exports = { CoachingCalls, clientEmail };
