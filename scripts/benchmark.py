"""Benchmark ClipRelay on loopback with generated MP4s and isolated local data."""

import argparse
import asyncio
import hashlib
import json
import platform
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import psutil

from cliprelay.config import CHUNK_BYTES, MIB
from cliprelay.storage import Store
from cliprelay.worker import PRESET, THREADS
from scripts.generate_clip import generate_clip
from scripts.local_service import running_api, running_worker
from scripts.patch_wire import PatchWire, TransferInterrupted

OUTAGE_RATE = 4 * MIB
OUTAGE_AFTER = 3 * MIB + MIB // 2
OUTAGE_SECONDS = 0.5
RSS_INTERVAL = 0.005
STATUS_INTERVAL = 0.01
POLL_INTERVAL = 0.05


def location(response: httpx.Response) -> str:
    response.raise_for_status()
    return response.headers["Location"]


def finished_preview(client: httpx.Client, path: str) -> dict:
    deadline = time.monotonic() + 135
    while time.monotonic() < deadline:
        response = client.get(path)
        response.raise_for_status()
        status = response.json()
        if status["status"] == "ready":
            return status
        if status["status"] == "failed":
            raise RuntimeError(status["failure"])
        time.sleep(POLL_INTERVAL)
    raise TimeoutError("preview did not become ready")


def encode_metrics(status: dict) -> dict:
    return {
        "queue_seconds": round(status["queueSeconds"], 4),
        "encode_seconds": round(status["encodeSeconds"], 4),
    }


def run_outage(data_dir: Path, payload: bytes, start_new_session: bool) -> dict:
    expected_hash = hashlib.sha256(payload).digest()
    metadata = {"filename": "generated-demo.mp4", "sizeBytes": len(payload)}
    with (
        running_api(data_dir) as api,
        running_worker(data_dir),
        httpx.Client(base_url=api.url, timeout=10, trust_env=False) as client,
        PatchWire(api.port, OUTAGE_RATE) as wire,
    ):
        warmup = location(
            client.post("/uploads", json={"filename": "warmup", "sizeBytes": 1})
        )
        client.get(warmup).raise_for_status()
        started = time.perf_counter()
        path = location(client.post("/uploads", json=metadata))
        offset = 0
        while offset + CHUNK_BYTES <= OUTAGE_AFTER:
            offset = wire.patch(path, offset, payload[offset : offset + CHUNK_BYTES])

        cut = OUTAGE_AFTER - offset
        try:
            wire.patch(
                path, offset, payload[offset : offset + CHUNK_BYTES], cut_after=cut
            )
        except TransferInterrupted:
            pass
        else:
            raise AssertionError("the outage did not interrupt the request")
        assert wire.forwarded == OUTAGE_AFTER
        time.sleep(OUTAGE_SECONDS)

        if start_new_session:
            path = location(client.post("/uploads", json=metadata))
            offset = 0
        else:
            response = client.head(path)
            response.raise_for_status()
            offset = int(response.headers["Upload-Offset"])
            assert offset == OUTAGE_AFTER - cut
        resumed_at = offset
        while offset < len(payload):
            offset = wire.patch(path, offset, payload[offset : offset + CHUNK_BYTES])
        client.post(f"{path}/complete").raise_for_status()
        ready = finished_preview(client, path)
        elapsed = time.perf_counter() - started
        with Store(data_dir).original(Path(path).name).open("rb") as original:
            assert hashlib.file_digest(original, "sha256").digest() == expected_hash

        extra = OUTAGE_AFTER if start_new_session else cut
        assert wire.forwarded == len(payload) + extra
        return {
            "mode": "restart" if start_new_session else "resume",
            "restart_offset_bytes": resumed_at,
            "patch_bytes_forwarded": wire.forwarded,
            "start_to_preview_ready_seconds": round(elapsed, 4),
            **encode_metrics(ready),
        }


class RSSSamples:
    def __init__(self, process: psutil.Process):
        self.process = process
        self.idle = process.memory_info().rss
        self.peak = self.idle
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.sample, daemon=True)

    def sample(self) -> None:
        while not self.stop.wait(RSS_INTERVAL):
            self.peak = max(self.peak, self.process.memory_info().rss)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.peak = max(self.peak, self.process.memory_info().rss)
        self.stop.set()
        self.thread.join()


async def send_upload(client: httpx.AsyncClient, path: str, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        chunk = payload[offset : offset + CHUNK_BYTES]
        response = await client.patch(
            path,
            content=chunk,
            headers={
                "Content-Type": "application/octet-stream",
                "Upload-Offset": str(offset),
                "Upload-Chunk-Length": str(len(chunk)),
            },
        )
        response.raise_for_status()
        offset += len(chunk)
        assert int(response.headers["Upload-Offset"]) == offset


def ffmpeg_running(worker: psutil.Process) -> bool:
    for child in worker.children():
        try:
            if child.is_running() and child.name() == "ffmpeg":
                return True
        except psutil.NoSuchProcess:
            continue
    return False


async def start_encode(
    client: httpx.AsyncClient, path: str, worker: psutil.Process
) -> None:
    (await client.post(f"{path}/complete")).raise_for_status()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if ffmpeg_running(worker):
            return
        await asyncio.sleep(STATUS_INTERVAL)
    raise RuntimeError("FFmpeg did not start before the mixed measurement")


async def sample_status(
    client: httpx.AsyncClient,
    path: str,
    worker: psutil.Process,
    started: asyncio.Event,
    stopped: asyncio.Event,
) -> list[float]:
    latencies = []
    await started.wait()
    while not stopped.is_set() and ffmpeg_running(worker):
        before = time.perf_counter()
        response = await client.get(path)
        response.raise_for_status()
        latencies.append((time.perf_counter() - before) * 1000)
        await asyncio.sleep(STATUS_INTERVAL)
    return latencies


async def bulk_measurement(
    url: str,
    api_process: psutil.Process,
    worker: psutil.Process,
    payload: bytes,
    mode: str,
) -> tuple[str, dict]:
    count = 1 if mode == "single" else 4
    metadata = {"filename": "generated-bulk.mp4", "sizeBytes": len(payload)}
    async with httpx.AsyncClient(base_url=url, timeout=10, trust_env=False) as client:
        warm = bytes(64 * 1024)
        warm_path = location(
            await client.post(
                "/uploads", json={"filename": "warmup", "sizeBytes": len(warm)}
            )
        )
        await send_upload(client, warm_path, warm)
        (await client.get(warm_path)).raise_for_status()

        measuring = asyncio.Event()
        stopped = asyncio.Event()
        paths = [
            location(await client.post("/uploads", json=metadata)) for _ in range(count)
        ]
        if mode == "mixed":
            encode_path = location(await client.post("/uploads", json=metadata))
            await send_upload(client, encode_path, payload)
            await start_encode(client, encode_path, worker)
        else:
            encode_path = paths[0]

        started = None

        async def measured_upload(path):
            nonlocal started
            if started is None:
                started = time.perf_counter()
                measuring.set()
            await send_upload(client, path, payload)

        async with asyncio.TaskGroup() as group:
            probe = None
            if mode == "mixed":
                probe = group.create_task(
                    sample_status(client, paths[0], worker, measuring, stopped)
                )
            with RSSSamples(api_process) as rss:
                await asyncio.gather(*(measured_upload(path) for path in paths))
                elapsed = time.perf_counter() - started
                stopped.set()

        result = {
            "mode": mode,
            "uploads": count,
            "patch_seconds": round(elapsed, 4),
            "aggregate_mib_per_second": round(len(payload) * count / MIB / elapsed, 2),
            "idle_api_rss_mib": round(rss.idle / MIB, 2),
            "peak_api_rss_growth_mib": round((rss.peak - rss.idle) / MIB, 2),
        }
        if probe is not None:
            values = probe.result()
            if not values:
                raise RuntimeError(
                    "no status requests overlapped uploading and encoding"
                )
            p95 = (
                statistics.quantiles(values, n=100, method="inclusive")[94]
                if len(values) > 1
                else values[0]
            )
            result.update(
                status_samples=len(values),
                status_p95_ms=round(p95, 3),
                ffmpeg_still_running_at_last_ack=ffmpeg_running(worker),
            )
        else:
            (await client.post(f"{encode_path}/complete")).raise_for_status()
        return encode_path, result


def run_bulk(data_dir: Path, payload: bytes, mode: str) -> dict:
    with running_api(data_dir) as api, running_worker(data_dir) as worker:
        path, result = asyncio.run(
            bulk_measurement(
                api.url,
                psutil.Process(api.process.pid),
                psutil.Process(worker.pid),
                payload,
                mode,
            )
        )
        with httpx.Client(base_url=api.url, timeout=10, trust_env=False) as client:
            return {**result, **encode_metrics(finished_preview(client, path))}


def cpu_name() -> str:
    if platform.system() == "Darwin":
        return subprocess.check_output(
            ["sysctl", "-n", "machdep.cpu.brand_string"], text=True
        ).strip()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text().splitlines():
            if line.startswith("model name"):
                return line.partition(":")[2].strip()
    return platform.processor() or platform.machine()


def report(suite: str, runs: int, directory: Path) -> dict:
    result = {
        "environment": {
            "platform": platform.platform(),
            "cpu": cpu_name(),
            "python": platform.python_version(),
            "ffmpeg": subprocess.check_output(
                ["ffmpeg", "-version"], text=True
            ).splitlines()[0],
            "preview_encoder": f"libx264 {PRESET}, {THREADS} video threads",
        },
        "runs_per_mode": runs,
    }
    if suite in {"all", "outage"}:
        clip = directory / "demo.mp4"
        generate_clip(clip)
        payload = clip.read_bytes()
        result["outage_settings"] = {
            "clip_bytes": len(payload),
            "duration_seconds": 8,
            "throttle_mib_per_second": OUTAGE_RATE / MIB,
            "cut_after_bytes": OUTAGE_AFTER,
            "outage_seconds": OUTAGE_SECONDS,
        }
        result["outage"] = []
        for trial in range(1, runs + 1):
            for restart in (False, True):
                print(
                    f"Outage trial {trial}: {'restart' if restart else 'resume'}",
                    file=sys.stderr,
                )
                with tempfile.TemporaryDirectory(dir=directory) as data:
                    run = run_outage(Path(data), payload, restart)
                result["outage"].append({"trial": trial, **run})
    if suite in {"all", "bulk"}:
        clip = directory / "bulk.mp4"
        generate_clip(clip, profile="bulk")
        payload = clip.read_bytes()
        if not 85 * MIB <= len(payload) <= 100 * MIB:
            raise RuntimeError(
                f"bulk fixture is outside the requested size: {len(payload) / MIB:.2f} MiB"
            )
        result["bulk_settings"] = {
            "clip_bytes_each": len(payload),
            "duration_seconds": 64,
            "rss_sample_interval_ms": RSS_INTERVAL * 1000,
            "status_probe_interval_ms": STATUS_INTERVAL * 1000,
        }
        result["bulk"] = []
        for trial in range(1, runs + 1):
            for mode in ("single", "four", "mixed"):
                print(f"Bulk trial {trial}: {mode}", file=sys.stderr)
                with tempfile.TemporaryDirectory(dir=directory) as data:
                    run = run_bulk(Path(data), payload, mode)
                result["bulk"].append({"trial": trial, **run})
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["all", "outage", "bulk"], default="all")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--output", type=Path, help="Also write the JSON report to this path."
    )
    parser.add_argument(
        "--work-dir", type=Path, help="Place all temporary data under this directory."
    )
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    with tempfile.TemporaryDirectory(
        prefix="cliprelay-bench-", dir=args.work_dir
    ) as work:
        result = report(args.suite, args.runs, Path(work))
    content = json.dumps(result, indent=2)
    if args.output:
        args.output.write_text(content + "\n")
    print(content)


if __name__ == "__main__":
    main()
