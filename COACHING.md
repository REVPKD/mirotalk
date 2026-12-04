# Coaching calls on the VPS

Email joins check the existing Baserow client table, even when capture is off. On the VPS, set these in the Node service's private environment (or its `.env` file) and restart Node:

- `COACHING_BASEROW_CLIENT_URL`: Baserow base URL. Leave blank to use `COACHING_BASEROW_URL`.
- `COACHING_BASEROW_CLIENT_TABLE`: numeric ID of the existing client table.
- `COACHING_BASEROW_CLIENT_EMAIL_FIELD_ID`: numeric field ID of the client's email column (Email or single-line text). Use the number from `field_<id>` in the table's API docs.
- `COACHING_BASEROW_CLIENT_TOKEN`: database token with read permission on the client table only.

A confirmed miss offers to create a temporary numbered room. Missing settings or a failed lookup show a retry message; numbered rooms and existing room links still work. The lookup never writes to the client table. Use `COACHING_ARCHIVE_DIR` for the private on-disk archive and the separate Baserow call-log settings below for the worker's destination. No code changes are needed to set these locations.

The landing page accepts a client email with or without capture. Anyone who knows that email or has the room link can join; there is no login or email verification in open mode. The **Create room** button makes a shareable 16-digit room that needs no email. There is no public directory or room history. Keep host/user authentication and OIDC off to use open mode, which has no presenter and no lobby. Serve the page over HTTPS.

When capture is enabled, the pre-join recording consent prompt is off by default (`COACHING_CONSENT_REQUIRED=false` in `.env` or `coaching.consentRequired: false` in `app/src/config.js`). Set `COACHING_CONSENT_REQUIRED=true` (or `coaching.consentRequired: true`) if participants should accept recording before entering, including when opening a direct or legacy link. The server counts only time with two or more admitted participants. After a drop it waits 60 seconds by default; a return within that window resumes the same session and excludes the gap. After that, the same email opens a fresh call. A numbered link keeps its number and can open a fresh session. The recorder receives microphones only, on a separate WebRTC connection. Every ten active minutes the app asks each participant's browser for a JPG of their own camera and records why it skipped a frame when applicable. It keeps participant WAV segments, the mix, photos, transcript, and job status until manual deletion.

Use a single Node instance, a loopback recorder, and a single worker. Run all three as the same unprivileged service account on the VPS, with a persistent archive directory outside the web root, owned by that account and mode `0700`. Install Python 3.11+ and FFmpeg. Use separate virtual environments for the recorder and worker if their media dependencies conflict:

~~~sh
python3 -m venv .venv-recorder
python3 -m venv .venv-worker
.venv-recorder/bin/pip install -r scripts/coaching-recorder-requirements.txt
.venv-worker/bin/pip install -r scripts/coaching-worker-requirements.txt
~~~

Put the variables from `.env.template` into your private service environment. Set the same absolute `COACHING_ARCHIVE_DIR` for all three processes and the same random `COACHING_RECORDER_TOKEN` (at least 32 characters) for Node and the recorder. Under systemd, use a protected environment file and separate restartable services. When containerizing, bind the archive at the same path for all processes and use a shared network namespace for the loopback HTTP endpoint. Do not expose that endpoint through your proxy. The recorder still needs a working WebRTC route from browsers; configure TURN in MiroTalk so the recorder and phone clients can reach each other across NAT or restrictive networks.

For Baserow, set the instance URL, table ID, and a table-scoped database token with read and create permissions. Use a single-line text **Call ID** field, **Client email** as email or text, **Start time** as a date field with time enabled, and **Duration seconds** as a number field with three decimal places. Set the date display timezone in Baserow to **Europe/Berlin**; timestamps are sent in UTC. The worker reconciles by exact call ID and only creates rows for calls strictly longer than 600 seconds. Numbered and legacy rooms leave the email blank. Audio, images, and transcripts are kept out of Baserow.

Provision a pinned local Systran faster-whisper multilingual small model into `COACHING_WHISPER_MODEL_DIR`, or set `COACHING_WHISPER_MODEL_REVISION` to the approved immutable model commit and run preflight once with `--download-model`. The transcription worker uses CPU INT8 and three inference threads, one job at a time.

~~~sh
# After loading the protected service environment:
.venv-worker/bin/python scripts/coaching-worker.py preflight
.venv-recorder/bin/python scripts/coaching-recorder.py
.venv-worker/bin/python scripts/coaching-worker.py run
~~~

Preflight checks archive access/free space, FFmpeg, the local model, and Baserow schema and read access without creating a row. Check the recorder's authenticated GET `/health` locally. Set `COACHING_CAPTURE_ENABLED=true` and restart Node only after these checks. If using a reverse proxy, keep coaching request bodies and credentials out of its access and debug logs.

Run the operator commands using the same account and environment:

~~~sh
.venv-worker/bin/python scripts/coaching-worker.py find --email client@example.com
.venv-worker/bin/python scripts/coaching-worker.py export CALL_UUID /private/exports/call.zip
.venv-worker/bin/python scripts/coaching-worker.py delete CALL_UUID
.venv-worker/bin/python scripts/coaching-worker.py run --once --retry-now
~~~

Deletion removes the finalized local session. Remove any exported copies, backups, or corresponding Baserow row separately when needed. Inspect `worker.json` for status: `unavailable` means no source audio was available; existing exports are kept. `partial` means the worker recovered audio but detected an interruption or missing coverage. The worker compares WAV samples against each participant's expected recording time and allows a total gap of up to one second or 10% of each window, whichever is smaller. It can recover a readable partial WAV once it stops growing. Qualifying calls still sync to Baserow when audio is missing; retryable processing and Baserow errors are handled independently.

Before opening this to clients, run a 12-minute desktop-to-phone test over the live network using test data: verify consent on direct links, audio on both tracks and in the mix, the camera JPGs or recorded skip reasons, reconnect timing, timestamped transcript, and one Baserow row. Confirm the recorder is still reachable from the phone when it is off Wi-Fi. Test an exact ten-minute call separately to confirm no Baserow row is created.
