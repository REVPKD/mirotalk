const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawn } = require('node:child_process');
const vm = require('node:vm');
const http = require('node:http');
const { io } = require('socket.io-client');
const { CoachingCalls, clientEmail } = require('../app/src/lib/coachingCalls');

describe('coaching session archive', () => {
    let root, manager, now;
    const socket = (id) => ({
        id,
        events: [],
        emit(event, data) {
            this.events.push([event, data]);
        },
    });
    const config = () => ({ root, grace: 60000, now: () => now, occupied: () => false, log: console });
    beforeEach(() => {
        root = fs.mkdtempSync(path.join(os.tmpdir(), 'coach-tests-'));
        now = 100000;
        manager = new CoachingCalls(config());
    });
    afterEach(() => {
        clearInterval(manager.timer);
        fs.rmSync(root, { force: true, recursive: true });
    });

    it('reuses the normalized email, excludes solo and reconnect waits, and rotates the room after grace', () => {
        const email = clientEmail(' CLIENT@Example.com ');
        const channel = manager.resolve(email);
        const a = socket('a');
        const b = socket('b');
        assert.equal(manager.resolve(clientEmail('client@example.com')), channel);
        assert.equal(clientEmail('not an email'), null);
        assert.equal(clientEmail('client@example/com'), null);
        manager.enter(channel, a, 'Coach');
        now += 90000;
        assert.deepEqual(fs.readdirSync(root), []);
        manager.enter(channel, b, 'Client');
        const room = manager.rooms.get(channel);
        now += 450000;
        manager.leave(channel, b);
        now += 30000;
        manager.enter(channel, socket('c'), 'Client');
        now += 150001;
        manager.leave(channel, { id: 'c' });
        now += 60000;
        manager.tick();
        const data = JSON.parse(fs.readFileSync(path.join(room.dir, 'session.json')));
        assert.equal(data.finalized, true);
        assert.equal(data.durationMs, 600001);
        assert.equal(data.startedAt, new Date(190000).toISOString());
        assert.equal(manager.canJoin(channel), false);
        assert.notEqual(manager.resolve(email), channel);
        assert(a.events.some(([event]) => event === 'coaching:ended'));
    });

    it('deduplicates camera snapshots and excludes private and disabled cameras', () => {
        const channel = manager.createNumber();
        const camera = socket('a');
        manager.enter(channel, camera, 'Visible');
        manager.enter(channel, socket('b'), 'Private', () => 'privacy-mode');
        manager.enter(channel, socket('c'), 'Disabled', () => 'camera-off');
        const room = manager.rooms.get(channel);
        now += 599999;
        manager.tick();
        assert.equal(Object.keys(room.data.snapshots).length, 0);
        now++;
        manager.tick();
        const jpeg = Buffer.from([255, 216, 1, 2, 255, 217]).toString('base64');
        manager.snapshot(channel, camera, { interval: 1, jpeg });
        manager.snapshot(channel, camera, { interval: 1, jpeg });
        assert.equal(fs.readdirSync(room.dir).filter((file) => file.endsWith('.jpg')).length, 1);
        assert.deepEqual(
            Object.values(room.data.snapshots[1]).map((row) => row.status),
            ['saved', 'privacy-mode', 'camera-off']
        );
        assert.equal(room.data.email, '');
    });

    it('records an interrupted offer and closes unfinished metadata on restart', async () => {
        const channel = manager.createNumber();
        const a = socket('a');
        manager.enter(channel, a, 'Coach');
        manager.enter(channel, socket('b'), 'Client');
        const room = manager.rooms.get(channel);
        manager.recorderRequest = async () => {
            throw new Error('test outage');
        };
        assert.equal(await manager.offer(channel, a, { type: 'offer', sdp: 'test' }), null);
        await Promise.all(room.pending);
        assert.equal(room.data.segments[0].failed, true);
        assert.equal(room.data.segments[0].interrupted, true);
        now += 5000;
        manager.tick();
        clearInterval(manager.timer);
        manager = new CoachingCalls(config());
        const data = JSON.parse(fs.readFileSync(path.join(room.dir, 'session.json')));
        assert.equal(data.finalized, true);
        assert.equal(data.interrupted, true);
        assert.equal(data.durationMs, 5000);
    });
});

describe('coaching capture client consent', () => {
    function loadClient(configPayload, swalResult = { isConfirmed: false }) {
        let swalCalls = 0;
        const listeners = new Map();
        const context = {
            fetch: async () => ({ ok: true, json: async () => configPayload }),
            Swal: {
                fire: async () => {
                    swalCalls++;
                    return swalResult;
                },
            },
            document: { getElementById: () => null },
            window: { addEventListener: () => {} },
            location: { assign: () => {} },
            setInterval: () => 0,
            clearInterval: () => {},
            Date,
            Promise,
        };
        const source = fs.readFileSync(path.join(__dirname, '..', 'public/js/coachingCapture.js'), 'utf8');
        const CoachingCapture = vm.runInNewContext(source + '\nCoachingCapture;', context);
        const connection = {
            connected: true,
            on(event, fn) {
                listeners.set(event, fn);
            },
            emit() {},
        };
        return { CoachingCapture, connection, listeners, getSwalCalls: () => swalCalls };
    }

    it('skips any consent prompt when consent is disabled while still wiring capture', async () => {
        const client = loadClient({ emailJoin: true, captureEnabled: true, consentRequired: false, consentVersion: null });
        assert.equal(await client.CoachingCapture.consent(), true);
        assert.equal(client.getSwalCalls(), 0);
        assert.equal(client.CoachingCapture.version(), null);
        client.CoachingCapture.setup(client.connection, {
            room: () => 'r1',
            audio: () => null,
            camera: () => ({}),
        });
        assert.equal(client.listeners.has('coaching:state'), true);
        assert.equal(client.listeners.has('coaching:snapshot'), true);
    });

    it('prompts for consent when consent is enabled', async () => {
        const client = loadClient(
            { emailJoin: true, captureEnabled: true, consentRequired: true, consentVersion: 1 },
            { isConfirmed: true }
        );
        assert.equal(await client.CoachingCapture.consent(), true);
        assert.equal(client.getSwalCalls(), 1);
        assert.equal(client.CoachingCapture.version(), 1);
    });
});

const serverCases = [
    { captureEnabled: false, consentRequired: false, port: 32642 },
    { captureEnabled: true, consentRequired: false, port: 32641 },
    { captureEnabled: true, consentRequired: true, port: 32643 },
];
for (const { captureEnabled, consentRequired, port } of serverCases) describe(
    'coaching HTTP and signaling (capture ' + captureEnabled + ', consent ' + consentRequired + ')',
    function () {
    this.timeout(45000);
    const base = 'http://127.0.0.1:' + port;
    let baserow;
    let root,
        server,
        logs = '';

    function once(socket, event) {
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => reject(new Error('Missing event: ' + event)), 2500);
            socket.once(event, (data) => {
                clearTimeout(timer);
                resolve(data);
            });
        });
    }

    before(async () => {
        baserow = http.createServer((req, res) => {
            const url = new URL(req.url, 'http://localhost');
            const email = url.searchParams.get('filter__field_42__equal');
            if (url.pathname !== '/api/database/rows/table/123/' ||
                req.headers.authorization !== 'Token test-client-token' ||
                url.searchParams.get('include') !== 'field_42' || !email || email === 'offline@example.com') {
                return res.writeHead(503).end();
            }
            const results = ['client@example.com', 'another@example.com'].includes(email) ? [{ field_42: email }] : [];
            res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ count: results.length, results }));
        });
        await new Promise((resolve) => baserow.listen(0, '127.0.0.1', resolve));
        root = fs.mkdtempSync(path.join(os.tmpdir(), 'coach-server-'));
        server = spawn(process.execPath, ['app/src/server.js'], {
            cwd: path.join(__dirname, '..'),
            env: {
                ...process.env,
                PORT: String(port),
                HOST_PROTECTED: 'false',
                HOST_USER_AUTH: 'false',
                OIDC_ENABLED: 'false',
                LOBBY_ENABLED: 'true',
                SHOW_ACTIVE_ROOMS: 'true',
                SHOW_ROOMS: 'true',
                SENTRY_ENABLED: 'false',
                NGROK_ENABLED: 'false',
                IP_LOOKUP_ENABLED: 'false',
                COACHING_CAPTURE_ENABLED: String(captureEnabled),
                COACHING_CONSENT_REQUIRED: String(consentRequired),
                COACHING_LEGACY_PRESENTER: 'false',
                COACHING_RECONNECT_SECONDS: '1',
                COACHING_ARCHIVE_DIR: root,
                COACHING_BASEROW_CLIENT_URL: 'http://127.0.0.1:' + baserow.address().port,
                COACHING_BASEROW_CLIENT_TABLE: '123',
                COACHING_BASEROW_CLIENT_EMAIL_FIELD_ID: '42',
                COACHING_BASEROW_CLIENT_TOKEN: 'test-client-token',
                JWT_KEY: 'test-coaching-jwt-key-0123456789-abcdefghijk',
                COACHING_RECORDER_TOKEN: 'test-recorder-token-for-local-test-only',
            },
        });
        server.stderr.on('data', (data) => {
            logs += data.toString();
        });
        server.stdout.on('data', (data) => {
            logs = (logs + data.toString()).slice(-4000);
        });
        for (let i = 0; i < 280; i++) {
            try {
                if ((await fetch(base + '/coaching/config')).ok) return;
            } catch {}
            if (server.exitCode !== null) break;
            await new Promise((resolve) => setTimeout(resolve, 125));
        }
        throw new Error('Coaching test server did not start: ' + logs);
    });

    after(async () => {
        server?.kill();
        if (baserow?.listening) await new Promise((resolve) => baserow.close(resolve));
        if (root) fs.rmSync(root, { recursive: true, force: true });
    });

    it('joins by email, creates numbered rooms, and requires consent only with capture', async () => {
        async function create(body, status = 200) {
            const response = await fetch(base + '/coaching/room', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            assert.equal(response.status, status);
            return response.json();
        }
        const a = await create({ action: 'email', email: 'CLIENT@Example.com' });
        const b = await create({ action: 'email', email: 'client@example.com' });
        assert.equal(a.url, b.url);
        assert.notEqual(a.url, (await create({ action: 'email', email: 'another@example.com' })).url);
        assert.match(a.url, new RegExp('^/join/coach-[a-f0-9]{32}$'));
        assert.deepEqual(await create({ action: 'email', email: 'unknown@example.com' }, 404), { code: 'CLIENT_NOT_FOUND' });
        assert.deepEqual(await create({ action: 'email', email: 'offline@example.com' }, 503), { code: 'CLIENT_LOOKUP_UNAVAILABLE' });
        const numbered = await create({ action: 'create' });
        assert.match(numbered.handle, /^[0-9]{16}$/);
        assert.equal(numbered.url, '/join/' + numbered.handle);
        assert.notEqual((await create({ action: 'create' })).handle, numbered.handle);
        const landing = await (await fetch(base + '/call')).text();
        assert(landing.includes('coachingCreateRoom'));
        assert(landing.includes('Your email address'));
        assert(landing.includes('type="email"'));
        assert(!landing.includes('lastRoom'));
        const settings = await (await fetch(base + '/coaching/config')).json();
        assert.equal(settings.emailJoin, true);
        assert.equal(settings.captureEnabled, captureEnabled);
        assert.equal(settings.consentRequired, captureEnabled && consentRequired);
        assert.equal(settings.consentVersion, captureEnabled && consentRequired ? 1 : null);
        for (const route of ['/activeRooms', '/api/v1/activeRooms', '/views/activeRooms.html']) {
            assert.equal((await fetch(base + route)).status, 404);
        }
        const buttons = await (await fetch(base + '/buttons')).json();
        assert.equal(buttons.message.settings.showActiveRoomsBtn, false);
        for (const channel of [numbered.handle, 'legacy-test', a.url.split('/').pop()]) {
            assert.equal((await fetch(base + '/join/' + channel)).status, 200);
            const client = io(base, { transports: ['websocket'], reconnection: false });
            const guest = io(base, { transports: ['websocket'], reconnection: false });
            try {
                await Promise.all([once(client, 'connect'), once(guest, 'connect')]);
                const join = { channel, peer_name: 'Test', peer_uuid: 'test', peer_info: {} };
                if (captureEnabled && consentRequired) {
                    const refused = once(client, 'coaching:consentRequired');
                    client.emit('join', join);
                    await refused;
                    join.coachingConsent = 1;
                }
                const admitted = once(client, 'serverInfo');
                const activeState = captureEnabled ? once(client, 'coaching:state') : null;
                client.emit('join', join);
                const first = await admitted;
                assert.equal(first.peers_count, 1);
                assert.equal(first.is_presenter, false);
                assert.equal(first.lobby, false);
                client.emit('roomAction', { room_id: channel, peer_name: 'Test', peer_uuid: 'test', action: 'lock', password: 'test' });
                const secondAdmitted = once(guest, 'serverInfo');
                guest.emit('join', { ...join, peer_name: 'Guest', peer_uuid: 'guest' });
                const second = await secondAdmitted;
                assert.equal(second.peers_count, 2);
                assert.equal(second.is_presenter, false);
                if (activeState) {
                    const state = await activeState;
                    assert.equal(typeof state.active, 'boolean');
                }
            } finally {
                client.close();
                guest.close();
            }
        }
        await new Promise((resolve) => setTimeout(resolve, 1200));
        assert.notEqual(a.url, (await create({ action: 'email', email: 'client@example.com' })).url);
    });
});
