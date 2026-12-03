import hashlib
import socket
from pathlib import Path

import httpx
import pytest

from cliprelay.config import MIB
from cliprelay.storage import Store
from scripts.local_service import (
    running_api,
    running_process,
    unused_port,
    wait_for_http,
)
from scripts.patch_wire import PatchWire, TransferInterrupted

pytestmark = pytest.mark.loopback


def create(client, length):
    response = client.post(
        "/uploads", json={"filename": "sample.mp4", "sizeBytes": length}
    )
    assert response.status_code == 201
    return response.headers["Location"]


def saved_offset(client, path):
    response = client.head(path)
    assert response.status_code == 204
    return int(response.headers["Upload-Offset"])


@pytest.mark.parametrize("fault", ["mid-body", "lost-response", "server-restart"])
def test_recover_transport_fault(tmp_path, fault):
    body = bytes(range(251)) * 6000
    first = 256 * 1024
    second = 512 * 1024
    with (
        running_api(tmp_path) as api,
        httpx.Client(base_url=api.url, timeout=5, trust_env=False) as client,
        PatchWire(api.port) as wire,
    ):
        path = create(client, len(body))
        assert wire.patch(path, 0, body[:first]) == first
        if fault == "mid-body":
            with pytest.raises(TransferInterrupted):
                wire.patch(path, first, body[first:second], cut_after=64 * 1024)
            assert wire.forwarded == first + 64 * 1024
        elif fault == "lost-response":
            with pytest.raises(TransferInterrupted):
                wire.patch(path, first, body[first:second], lose_response=True)
            assert wire.forwarded == second
        if fault != "server-restart":
            expected = second if fault == "lost-response" else first
            assert saved_offset(client, path) == expected
            finish(wire, client, path, body, expected)
            expected_bytes = len(body) + (64 * 1024 if fault == "mid-body" else 0)
            assert wire.forwarded == expected_bytes

    if fault == "server-restart":
        with (
            running_api(tmp_path) as api,
            httpx.Client(base_url=api.url, timeout=5, trust_env=False) as client,
            PatchWire(api.port) as wire,
        ):
            assert saved_offset(client, path) == first
            finish(wire, client, path, body, first)
            assert wire.forwarded == len(body) - first

    original = Store(tmp_path).original(Path(path).name).read_bytes()
    assert hashlib.sha256(original).digest() == hashlib.sha256(body).digest()


def finish(wire, client, path, body, start):
    while start < len(body):
        start = wire.patch(path, start, body[start : start + MIB])
    assert saved_offset(client, path) == len(body)
    assert client.post(f"{path}/complete").status_code == 202


def test_streamed_oversize_without_content_length(tmp_path):
    with (
        running_api(tmp_path) as api,
        httpx.Client(base_url=api.url, timeout=5, trust_env=False) as client,
    ):
        path = create(client, MIB * 2)
        request = client.build_request(
            "PATCH",
            path,
            headers={
                "Content-Type": "application/octet-stream",
                "Upload-Offset": "0",
                "Upload-Chunk-Length": str(MIB),
            },
            content=iter([b"x" * (MIB // 2), b"x" * (MIB // 2 + 1)]),
        )
        assert "Content-Length" not in request.headers
        assert client.send(request).status_code == 413
        assert saved_offset(client, path) == 0


def test_slow_body_holds_no_upload_lock_and_slot_times_out(tmp_path):
    with (
        running_api(tmp_path, "--patch-slots", "1", "--read-timeout", "2") as api,
        httpx.Client(base_url=api.url, timeout=5, trust_env=False) as client,
        socket.create_connection(("127.0.0.1", api.port), timeout=5) as sock,
        sock.makefile("rb") as stream,
    ):
        path = create(client, 100)
        sock.sendall(
            (
                f"PATCH {path} HTTP/1.1\r\nHost: 127.0.0.1:{api.port}\r\n"
                "Expect: 100-continue\r\nContent-Type: application/octet-stream\r\n"
                "Content-Length: 100\r\nUpload-Chunk-Length: 100\r\nUpload-Offset: 0\r\n\r\n"
            ).encode()
        )
        assert stream.readline().startswith(b"HTTP/1.1 100")
        assert stream.readline() == b"\r\n"
        sock.sendall(b"one")
        assert saved_offset(client, path) == 0
        rejected = client.patch(
            path,
            headers={
                "Content-Type": "application/octet-stream",
                "Upload-Offset": "0",
                "Upload-Chunk-Length": "1",
            },
            content=b"x",
        )
        assert rejected.status_code == 503
        assert rejected.headers["Retry-After"] == "1"
        assert stream.readline().startswith(b"HTTP/1.1 408")
        assert saved_offset(client, path) == 0
        with PatchWire(api.port) as wire:
            assert wire.patch(path, 0, b"next") == 4


def test_second_http_process_cannot_open_the_same_store(tmp_path):
    with running_api(tmp_path):
        with running_process(
            "cliprelay.api", "--data-dir", str(tmp_path), "--port", str(unused_port())
        ) as duplicate:
            assert duplicate.wait(timeout=5) == 1


def test_launcher_cleans_default_data_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    port = unused_port()
    url = f"http://127.0.0.1:{port}"
    with running_process("cliprelay", "--port", str(port)) as launcher:
        wait_for_http(url, launcher)
        with httpx.Client(base_url=url, timeout=5, trust_env=False) as client:
            path = create(client, 4)
            with PatchWire(port) as wire:
                assert wire.patch(path, 0, b"data") == 4
        (data_dir,) = tmp_path.glob("cliprelay-*")
        assert Store(data_dir).original(Path(path).name).read_bytes() == b"data"
    assert launcher.returncode == 0
    assert not data_dir.exists()
