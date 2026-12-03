# How ClipRelay works

## From the selected file to playback

1. [The page](../src/cliprelay/web/index.html) provides the file picker, progress bar, and native video player. [`app.mjs`](../src/cliprelay/web/app.mjs) keeps the selected `File` and upload session in memory. [`relay()`](../src/cliprelay/web/upload.mjs) creates the session with `POST /uploads`. [`Store.create()`](../src/cliprelay/storage.py) generates a random ID, creates an empty original, and saves the display filename and total length in SQLite.
2. The browser slices one MiB at a time. [`read_body()`](../src/cliprelay/api.py) stages one bounded chunk in memory using Starlette's streaming API. [`Store.append()`](../src/cliprelay/storage.py) takes the upload's lock in a worker thread, reads the file length, checks the offset and remaining space, then writes and acknowledges the new length. [Starlette request streaming](https://starlette.dev/requests/#body)
3. The browser posts to `/complete` when the server has accepted every byte. [`Store.complete()`](../src/cliprelay/storage.py) checks the length under the same lock and inserts a job keyed by upload ID. The browser polls status until the job resolves.
4. [`run_worker()`](../src/cliprelay/worker.py) checks SQLite every 100 ms when idle. It claims one job, then lets FFmpeg decode the input and produce an H.264 MP4 with even dimensions up to 854×480 and AAC when audio exists. FFmpeg uses the `veryfast` preset, two video threads, one filter thread, and a 120-second default deadline. The worker renames the temporary file into place before marking the job ready. The MP4 puts the `moov` metadata first for progressive playback. [FFmpeg MOV and MP4 options](https://ffmpeg.org/ffmpeg-formats.html)
5. [The preview route](../src/cliprelay/api.py) serves the ready file with Starlette's `FileResponse`. The native player sends Range requests and can seek through the preview. The original stays byte-for-byte identical to the upload.

Python validates metadata, stages chunks and coordinates local storage. The OS handles the socket, cached file writes, and file reads. FFmpeg spends the CPU time decoding, scaling, encoding, and muxing. The event loop waits asynchronously on incoming bodies. Disk, SQLite, and upload-lock waits run in an eight-slot thread pool. With the default eight PATCH receivers, the application stages at most eight chunk payloads at once, with additional allocation overhead and Uvicorn transport buffering. File size changes the number of requests, while the number and maximum size of staged bodies stay fixed. Progress lives in the file length, so SQLite avoids per-chunk writes. WAL mode and a five-second busy timeout let the worker and HTTP process share the metadata database.

## HTTP contract

The protocol borrows offsets from tus. ClipRelay uses its own request and completion semantics. [tus protocol reference](https://tus.io/protocols/resumable-upload/1-0-x)

| Request | Success |
| --- | --- |
| `POST /uploads` | JSON with `filename` and positive integer `sizeBytes`. Returns `201`, a JSON `id`, and the relative URL in `Location`. |
| `HEAD /uploads/{id}` | `204` with `Upload-Offset`, `Upload-Length`, and `Cache-Control: no-store`. |
| `PATCH /uploads/{id}` | Raw `application/octet-stream` body with `Upload-Offset` and positive `Upload-Chunk-Length`. The body and any supplied `Content-Length` must match the declared chunk length. Returns `204` with the next `Upload-Offset`. |
| `POST /uploads/{id}/complete` | `202` for a queued or processing job. Returns `200` with the existing terminal result for ready or failed jobs. |
| `GET /uploads/{id}` | `200` with `status`, `acceptedBytes`, and `sizeBytes`. Timing fields appear once measured. A ready result contains `previewUrl`; a failed result contains a short `failure` message. |
| `GET /uploads/{id}/preview` | The finished MP4, with `206` for a satisfiable byte range. `HEAD` also returns its media headers. |

Malformed metadata, missing or invalid numeric headers, and mismatched body lengths return `400`. Unknown IDs and paths return `404`. A preview URL returns `404` until ready. The server returns `405` for an unsupported method on a supported path and `415` for an unsupported content type. A stale offset, incomplete completion, or write after finalization returns `409` with the current `Upload-Offset`. Requests above a size limit return `413`, timed-out bodies return `408`, and overloaded PATCH receivers return `503` with `Retry-After: 1`. Errors normally have a short JSON `detail`. As with all HEAD responses, a failed HEAD has headers and a status code but no body.

## A lost acknowledgement, byte by byte

| Event | Browser's next offset | Server file length |
| --- | ---: | ---: |
| One MiB already acknowledged | 1,048,576 | 1,048,576 |
| The next one MiB PATCH is written, then its response is lost | 1,048,576 | 2,097,152 |
| The browser reconnects and polls HEAD | 2,097,152 | 2,097,152 |
| The browser sends the next slice beginning at byte 2,097,152 | 3,145,728 | 3,145,728 |

A cut inside the second PATCH gives a different result. The server discards the staged request, HEAD reports 1,048,576, and the browser resends that slice. After an ambiguous request outcome, the browser fetches HEAD before sending video data. It uses up to five automatic retries, with delays of 0.5, 1, 2, 4, and 4 seconds. The Retry button retains the same file and session. A permanent validation error stops the attempt.

The current length check and append are one synchronous operation under a per-upload lock. Concurrent PATCHes may stage bodies simultaneously, but only the first successful writer at an offset advances the length. HEAD and completion use that same lock. A slow client can hold a staging slot while HEAD continues to read the saved offset. If a write reports an error after writing a prefix, the store truncates the file to the previous offset before releasing the lock. A failed rollback quarantines that ID and attempts to persist the failure in SQLite.

## Restart behavior

A clean API restart using the same data directory reads the existing original's file length. Completion inserts a single job through the upload ID primary key. Repeat requests return that job's current state, including failed or ready results.

The worker owns an exclusive lock for its data directory. On startup it requeues jobs left in `processing` and clears abandoned temporary outputs. A crash after the rename and before the SQLite update may cause another encode. The result stays private while the job is queued or processing, and the final filename only ever receives a finished output. On graceful shutdown the worker stops its encoder and the next worker can requeue the interrupted job.

PATCH acknowledgement means the OS accepted the writes. Normal application restarts share the same kernel and page cache. There is no per-chunk `fsync` or synchronized commit between the filesystem and SQLite, so sudden power loss or storage failure can lose acknowledged bytes or leave the metadata and file inconsistent. An abrupt process kill inside an append can leave a valid prefix that the next HEAD reports. The default temporary directory is removed on a clean launcher exit. With a persistent directory, an abandoned session remains until you remove the data.

## Why this stack

FastAPI gives the service explicit HTTP routes and useful request types. SQLite provides a durable local job queue and keeps deployment to a single machine. The filesystem gives the upload a direct source of truth for byte offsets. FFmpeg supplies the media pipeline independently of Python's event loop. A small same-origin page needs only a file picker, fetch, and the browser's native player.

The supported launcher uses loopback and one Uvicorn process. Its lock prevents a second HTTP process from owning the same directory. A public multi-instance service would need authentication and quotas, shared durable storage and a cross-instance write/ownership protocol, distributed job leases, rate limiting, and stronger isolation for untrusted media decoding. Persistent retention and browser reload recovery would also need explicit handling.

## Benchmark method

[`scripts.benchmark`](../scripts/benchmark.py) generates two MP4 fixtures with FFmpeg's test pattern and tone. Each trial has its own warmed Uvicorn process, worker, and data directory. Fixtures and storage live on the same local disk. Fixture generation and process startup are outside the measured windows.

- **Outage.** The harness sends a throttled payload through real TCP connections, closes the socket at 3.5 MiB of sent body bytes, waits 0.5 seconds, and then either reads HEAD or creates a new session. Only 3 MiB had qualified as complete chunks. The byte count sums successful socket sends of PATCH bodies, including the half-chunk before the outage. HTTP framing, metadata, and transport overhead are outside that count. The fixture's SHA-256 must match the completed server original. End-to-end time runs from the session creation request until the first ready response observed by the 50 ms poller.
- **Bulk.** An HTTPX client preloads the fixture once and uploads independent copies of it. Time starts when the first PATCH begins and ends at the last PATCH acknowledgement. Preview work is outside that window except for one separate job deliberately encoding during each mixed run. RSS is sampled every 5 ms in the API process and compared with its own warm idle baseline. A sequential GET probe issues status calls during the mixed run with a 10 ms pause between calls. The script includes responses that finish just after the last PATCH acknowledgement if the request started within the mixed window. The worker's queue time starts at job insertion and ends at claim. Encode time measures the worker's wall time from starting the encode operation through publishing its result.
- **Limits.** Socket sends are measured at loopback, and a successful append can be cached by the OS. Neither throughput nor RSS captures disk flush speed or memory used by the OS page cache. The status p95 uses tens of requests per trial from one client. Preview-ready time is an API observation. Playback was verified separately in Chromium. The results characterize this machine and fixture.

### Observed trials

Apple M2 with 8 CPU cores and 24 GB RAM, macOS 26.7.1, local APFS storage, CPython 3.13.17, and FFmpeg 9.0.2. The preview encoder used `libx264`, `veryfast`, and two video threads.

The outage fixture was 7,257,306 bytes (960×540, 30 fps, 8 s). Every run used a 4 MiB/s payload throttle and a 0.5 s outage at byte 3,670,016. The resume client restarted PATCHes at byte 3,145,728.

| Trial | Mode | PATCH bytes forwarded | Start to ready (s) | Queue (s) | Encode (s) |
| ---: | --- | ---: | ---: | ---: | ---: |
| 1 | resume | 7,781,594 | 2.8620 | 0.0362 | 0.3879 |
| 1 | restart | 10,927,322 | 3.5817 | 0.0105 | 0.3493 |
| 2 | resume | 7,781,594 | 2.8705 | 0.0531 | 0.3582 |
| 2 | restart | 10,927,322 | 3.5844 | 0.0026 | 0.3443 |
| 3 | resume | 7,781,594 | 2.8647 | 0.0406 | 0.3576 |
| 3 | restart | 10,927,322 | 3.6960 | 0.1022 | 0.3841 |

Each bulk copy was 97,411,109 bytes (1280×720, 30 fps, 64 s). The encoder was still running at the last PATCH acknowledgement in every mixed trial.

| Trial | Mode | PATCH wall time (s) | Aggregate MiB/s | API ΔRSS (MiB) | Status p95 (ms) | Samples | Queue (s) | Encode (s) |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | One upload | 0.2910 | 319.20 | 3.16 | — | — | 0.0435 | 2.3353 |
| 1 | Four uploads | 0.5656 | 657.01 | 11.95 | — | — | 0.0868 | 2.3783 |
| 1 | Four uploads and FFmpeg | 1.2700 | 292.60 | 12.06 | 18.016 | 43 | 0.0635 | 2.5870 |
| 2 | One upload | 0.2025 | 458.73 | 3.39 | — | — | 0.0358 | 2.2935 |
| 2 | Four uploads | 0.3722 | 998.47 | 12.48 | — | — | 0.0711 | 2.2693 |
| 2 | Four uploads and FFmpeg | 1.3767 | 269.91 | 10.81 | 17.799 | 45 | 0.0387 | 2.5005 |
| 3 | One upload | 0.2194 | 423.51 | 3.03 | — | — | 0.0187 | 2.3059 |
| 3 | Four uploads | 0.3978 | 934.09 | 12.03 | — | — | 0.0387 | 2.2892 |
| 3 | Four uploads and FFmpeg | 1.8787 | 197.79 | 15.50 | 13.740 | 74 | 0.0444 | 2.9247 |

The slowest single upload achieved 319.20 MiB/s. The largest four-upload RSS increase was 15.50 MiB across the no-fault and mixed runs. The highest mixed status p95 was 18.016 ms. All three passed their target on this machine.

One tradeoff is the order of staging and locking. Holding the lock while reading the network would serialize the entire request and make HEAD wait behind slow connections. Staging before taking the lock requires a small memory budget and a length check at write time. [The transport test](../tests/test_transport.py) uses `100 Continue` to prove a request is waiting for bytes, then checks that HEAD still succeeds, a second PATCH hits the slot limit, and the first request times out without writing.

## Headless browser check

The optional browser test uses Node.js and Playwright. It verifies that the page shows retrying, retains the originally selected file, queries HEAD after a reconnect, resumes at the returned offset, and plays the H.264 preview over a ranged response. The check passed in Chrome for Testing 159.0.8154.6. The recovered upload matched the generated fixture's SHA-256. No recording was made.

Keep `uv run --locked python -m cliprelay` running in one terminal. In another, run these commands from the repository root.

```sh
uv run --locked python -m scripts.generate_clip demo.mp4
cliprelay_browser_tools="$(mktemp -d)"
npm install --prefix "$cliprelay_browser_tools" --no-audit --no-fund playwright@1.65.2
"$cliprelay_browser_tools/node_modules/.bin/playwright" install chromium
NODE_PATH="$cliprelay_browser_tools/node_modules" node scripts/browser_demo.mjs http://127.0.0.1:8000 demo.mp4
```

On Linux, Playwright may also need system browser libraries. Its `install --with-deps chromium` option installs them. The committed CI workflow runs Python integration tests, loopback fault tests, lint, format checks, and JavaScript syntax checks.

## Interview questions

1. **Why can a lost response be safe?** The server's file length is authoritative. HEAD reports committed bytes even when the associated acknowledgement never reached the client.
2. **How does memory stay bounded when four large files upload?** The browser sends 1 MiB slices. The API caps concurrent receivers, stages only one bounded chunk per receiver, and uses a bounded thread pool to write those chunks.
3. **Why rename a finished preview before marking it ready?** The database commit opens the HTTP route to the file. Renaming within the same directory first ensures the final path already contains a complete MP4 when the route becomes available.

A small extension is a **Copy status URL** button. Use the existing upload location from the client session, show it only after creation succeeds, and test that it remains the same across an interrupted upload.
