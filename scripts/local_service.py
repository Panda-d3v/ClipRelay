"""Run isolated ClipRelay subprocesses for tests and measurements."""

import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx


@contextmanager
def running_process(module: str, *args: str) -> Iterator[subprocess.Popen]:
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [sys.executable, "-m", module, *args],
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            yield process
        except Exception as error:
            log.seek(0)
            if output := log.read().decode(errors="replace"):
                error.add_note(f"{module} output:\n{output}")
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


@dataclass(frozen=True)
class LocalAPI:
    process: subprocess.Popen
    port: int

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


def unused_port() -> int:
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", 0))
        return candidate.getsockname()[1]


@contextmanager
def running_api(data_dir: Path, *args: str) -> Iterator[LocalAPI]:
    port = unused_port()
    with running_process(
        "cliprelay.api", "--data-dir", str(data_dir), "--port", str(port), *args
    ) as process:
        api = LocalAPI(process, port)
        wait_for_http(api.url, process)
        yield api


def wait_for_http(url: str, process: subprocess.Popen) -> None:
    with httpx.Client(base_url=url, timeout=1, trust_env=False) as client:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if client.get("/").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.05)
    raise RuntimeError(f"HTTP process failed to start (exit code {process.poll()})")


@contextmanager
def running_worker(data_dir: Path, *args: str) -> Iterator[subprocess.Popen]:
    with running_process(
        "cliprelay.worker", "--data-dir", str(data_dir), *args
    ) as process:
        yield process
