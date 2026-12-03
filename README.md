# ClipRelay

Resumable video uploads in Python. Pick up where you left off after a disconnect, with FFmpeg previews generated in the background.

## Run locally

Use macOS or Linux with CPython 3.13, uv, and FFmpeg with `libx264` and `ffprobe` on `PATH`. The Homebrew FFmpeg package includes both.

```sh
# macOS, if you need these prerequisites
brew install uv ffmpeg

# From the repository root
uv python install 3.13  # if CPython 3.13 is missing
uv sync --locked
uv run --locked python -m cliprelay
```

Open [ClipRelay on loopback](http://127.0.0.1:8000). One command starts a single Uvicorn process and a separate preview worker. Press Ctrl+C to stop both and remove the default temporary data directory.

To keep uploads and resume against the same server data after a restart, use a persistent directory.

```sh
uv run --locked python -m cliprelay --data-dir .cliprelay-data
```

Use `--help` for port, upload size, request deadline, and encode timeout options. The defaults are a 100 MiB upload limit, 1 MiB chunks, eight in-flight PATCH bodies, a 30-second body deadline, and a 120-second encode deadline.

## Try an interrupted upload

1. Keep ClipRelay running. In a second terminal, run `uv run --locked python -m scripts.generate_clip demo.mp4`.
2. Open the page before throttling. In Chromium DevTools, open **Network** and set a custom profile with roughly **4,000 kb/s upload**, **20,000 kb/s download**, and **60 ms latency**.
3. Select `demo.mp4` and start the upload. After at least one chunk has been saved, switch the Network profile to **Offline**. Wait for the retry message.
4. Restore the custom profile without reloading the page. The next attempt uses a `HEAD` request to learn the saved byte count. If the **Retry** button is visible, click it.
5. When the preview is ready, select **Play**. The Network panel shows `206 Partial Content` for video range requests.

No recording was made. The same offline recovery, manual retry, and playback flow can be reproduced with the [headless Chromium demo](docs/PROJECT_EXPLAINED.md#headless-browser-check).

## Test and benchmark

```sh
uv run --locked python -m pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m scripts.benchmark --output /tmp/cliprelay-benchmark.json
```

The benchmark generates its own videos and runs three trials per mode. Use `--suite outage` or `--suite bulk` to run one part. Allow about 600 MiB of temporary disk space for the bulk suite.

### Measured results

Three trials per mode on an Apple M2, macOS 26.7.1, local APFS storage, CPython 3.13.17, and FFmpeg 9.0.2.

The outage test used an 8-second, 6.92 MiB MP4, a 4 MiB/s throttle, and a 0.5-second disconnect after forwarding 3.5 MiB.

| Recovery | PATCH bytes forwarded per trial | Median time to preview ready |
| --- | ---: | ---: |
| Resume | 7,781,594 | 2.86 s |
| Restart | 10,927,322 | 3.58 s |

Resume forwarded **3 MiB fewer PATCH bytes (29%)** and cut the median time to preview ready by **0.72 s (20%)**. All six recovered originals matched the input SHA-256.

Each bulk upload used a 64-second, 92.90 MiB MP4.

| Workload | Median aggregate upload | Max API RSS above idle | Highest mixed status p95 |
| --- | ---: | ---: | ---: |
| One upload | 423.5 MiB/s | 3.39 MiB | — |
| Four uploads | 934.1 MiB/s | 12.48 MiB | — |
| Four uploads and FFmpeg | 269.9 MiB/s | 15.50 MiB | 18.0 ms |

Every trial met its applicable target of at least 50 MiB/s for a single upload, under 32 MiB of API RSS growth with four uploads, and under 100 ms mixed status p95. The walkthrough lists each trial and reports queue and encode times separately.

## Architecture

```mermaid
flowchart LR
    Browser["Browser · file slices and native player"] -->|Loopback HTTP| API["FastAPI · one Uvicorn process"]
    API --> Originals["Original files · authoritative byte offset"]
    API --> DB["SQLite WAL · upload metadata and jobs"]
    Worker["Python worker · one FFmpeg encode"] --> DB
    Worker --> Originals
    Worker --> Previews["Finished MP4 previews"]
    API -->|HTTP Range| Previews
```

The service is designed for one trusted local user. Reloading the page loses the browser's selected file and upload session. Persistent data directories retain files until you remove them. Chunks are acknowledged after writing to the OS, without a per-chunk `fsync`. The benchmark measures local page-cache and loopback performance, so its results depend on the machine and workload.

The [project walkthrough](docs/PROJECT_EXPLAINED.md) covers the protocol, process recovery, benchmark method, and interview questions.
