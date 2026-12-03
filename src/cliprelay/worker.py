import argparse
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from cliprelay.config import add_worker_options
from cliprelay.storage import ProcessAlreadyRunning, Store, process_lock

LOG = logging.getLogger("cliprelay.worker")
POLL_SECONDS = 0.1
THREADS = "2"
PRESET = "veryfast"
SCALE = (
    "scale=w='max(2,trunc(min(min(854,iw*sar),480*dar)/2)*2)':"
    "h='max(2,trunc(min(min(480,ih),854/dar)/2)*2)',setsar=1"
)


class WorkerStopping(Exception):
    pass


def ffmpeg_command(original: Path, output: Path) -> list[str]:
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-xerror",
        "-abort_on",
        "empty_output",
        "-threads",
        THREADS,
        "-filter_threads",
        "1",
        "-protocol_whitelist",
        "file",
        "-f",
        "mov",
        "-enable_drefs",
        "0",
        "-i",
        str(original),
        "-map",
        "0:V:0",
        "-map",
        "0:a:0?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-vf",
        SCALE,
        "-c:v",
        "libx264",
        "-preset",
        PRESET,
        "-pix_fmt",
        "yuv420p",
        "-threads:v",
        THREADS,
        "-c:a",
        "aac",
        "-b:a",
        "96k",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]


def wait_for_encoder(
    process: subprocess.Popen, stop: threading.Event, timeout: float
) -> int:
    deadline = time.monotonic() + timeout
    try:
        while True:
            if stop.is_set():
                raise WorkerStopping
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            try:
                return process.wait(timeout=min(POLL_SECONDS, remaining))
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def encode_preview(
    store: Store, upload_id: str, stop: threading.Event, timeout: float
) -> str | None:
    temporary = None
    try:
        fd, name = tempfile.mkstemp(
            dir=store.previews, prefix=".partial-", suffix=".mp4"
        )
        os.close(fd)
        temporary = Path(name)
        with subprocess.Popen(
            ffmpeg_command(store.original(upload_id), temporary),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as encoder:
            result = wait_for_encoder(encoder, stop, timeout)
        if result or temporary.stat().st_size == 0:
            LOG.warning("Encode failed for %s (FFmpeg exit %d)", upload_id, result)
            return "This file could not be decoded as a supported MP4 video."
        temporary.replace(store.preview(upload_id))
        return None
    except subprocess.TimeoutExpired:
        return "Preview processing exceeded the time limit."
    except OSError:
        LOG.exception("Could not create preview for %s", upload_id)
        return "Local storage or the preview encoder is unavailable."
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_worker(store: Store, stop: threading.Event, timeout: float) -> None:
    store.initialize()
    with process_lock(store.root / ".worker.lock"):
        store.recover_jobs()
        LOG.info("Preview worker ready")
        while not stop.is_set():
            upload_id = store.claim_job()
            if upload_id is None:
                stop.wait(POLL_SECONDS)
                continue

            start = time.monotonic()
            try:
                failure = encode_preview(store, upload_id, stop, timeout)
            except WorkerStopping:
                return
            elapsed = time.monotonic() - start
            store.finish_job(upload_id, elapsed, failure)
            LOG.info(
                "Preview %s for %s in %.3fs",
                "failed" if failure else "ready",
                upload_id,
                elapsed,
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the ClipRelay preview worker.")
    parser.add_argument("--data-dir", type=Path, required=True)
    add_worker_options(parser)
    args = parser.parse_args()
    if not shutil.which("ffmpeg"):
        parser.error("FFmpeg must be on PATH.")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    try:
        run_worker(Store(args.data_dir), stop, args.ffmpeg_timeout)
    except ProcessAlreadyRunning:
        parser.exit(1, "A preview worker already owns this data directory.\n")


if __name__ == "__main__":
    main()
