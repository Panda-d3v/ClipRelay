import asyncio
import hashlib
import sqlite3

import pytest

from cliprelay.config import MIB, Settings
from cliprelay.storage import Store
from tests.conftest import asgi_client
from tests.helpers import chunk_headers, create_upload, offset, patch

pytestmark = pytest.mark.anyio


async def test_sequential_upload_and_repeat_completion(client, tmp_path):
    body = b"hello video"
    path = await create_upload(client, len(body), "../../outside.mp4")
    assert await offset(client, path) == 0
    assert (await client.head(path)).headers["Upload-Length"] == str(len(body))
    assert (await client.post(f"{path}/complete")).status_code == 409
    assert (await client.get(f"{path}/preview")).status_code == 404
    first = await patch(client, path, 0, body[:3])
    assert first.status_code == 204 and first.headers["Upload-Offset"] == "3"
    duplicate = await patch(client, path, 0, body[:3])
    assert duplicate.status_code == 409 and duplicate.headers["Upload-Offset"] == "3"
    assert (await patch(client, path, 3, body[3:])).status_code == 204
    assert (await client.get(path)).json()["status"] == "uploading"
    assert (await client.post(f"{path}/complete")).status_code == 202
    assert (await client.post(f"{path}/complete")).status_code == 202
    assert (await patch(client, path, len(body), b"x")).status_code == 409
    assert (await client.get(path)).json()["status"] == "queued"

    store = Store(tmp_path)
    original = store.original(path.split("/")[-1])
    assert (
        hashlib.file_digest(original.open("rb"), "sha256").digest()
        == hashlib.sha256(body).digest()
    )
    with sqlite3.connect(store.database) as database:
        assert database.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert not (tmp_path / "outside.mp4").exists()


async def test_concurrent_duplicates_and_completion(client, tmp_path):
    body = b"a" * (64 * 1024)
    path = await create_upload(client, len(body))
    responses = await asyncio.gather(
        patch(client, path, 0, body), patch(client, path, 0, body)
    )
    assert sorted(result.status_code for result in responses) == [204, 409]
    completions = await asyncio.gather(
        client.post(f"{path}/complete"), client.post(f"{path}/complete")
    )
    assert all(result.status_code == 202 for result in completions)

    assert await offset(client, path) == len(body)
    with sqlite3.connect(Store(tmp_path).database) as database:
        assert database.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert Store(tmp_path).original(path.split("/")[-1]).read_bytes() == body


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"filename": "clip", "sizeBytes": 0}, 400),
        ({"filename": "clip", "sizeBytes": -1}, 400),
        ({"filename": "clip", "sizeBytes": "1"}, 400),
        ({"filename": "clip", "sizeBytes": True}, 400),
        ({"filename": "", "sizeBytes": 7}, 400),
        ({"filename": "clip", "sizeBytes": 2 * MIB + 1}, 413),
        ({"filename": "x" * 5000, "sizeBytes": 1}, 413),
    ],
)
async def test_invalid_metadata(client, payload, code):
    assert (await client.post("/uploads", json=payload)).status_code == code


@pytest.mark.parametrize(
    ("headers", "body", "code"),
    [
        (chunk_headers(-1, 1), b"a", 400),
        (chunk_headers(0, 0), b"", 400),
        (chunk_headers(0, MIB + 1), b"a", 413),
        (chunk_headers(0, 2), b"a", 400),
        (chunk_headers(0, 1), b"ab", 400),
        ({"Content-Type": "text/plain"}, b"a", 415),
        (chunk_headers(0, 3), b"abc", 413),
    ],
)
async def test_invalid_chunks_leave_offset_unmodified(client, headers, body, code):
    path = await create_upload(client, 2)
    assert (await client.patch(path, headers=headers, content=body)).status_code == code
    assert await offset(client, path) == 0


async def test_does_not_trust_path_or_method(client):
    for unknown in ["/uploads/unknown", f"/uploads/{'f' * 32}"]:
        assert (await client.head(unknown)).status_code == 404
        assert (await patch(client, unknown, 0, b"a")).status_code == 404
        assert (await client.get(unknown)).status_code == 404
    assert (await client.get("/uploads/one/two")).status_code == 404
    assert (await client.put("/uploads/one")).status_code == 405


async def test_reopen_and_resume(tmp_path):
    settings = Settings(tmp_path)
    async with asgi_client(settings) as before:
        path = await create_upload(before, 6)
        assert (await patch(before, path, 0, b"abc")).status_code == 204
    async with asgi_client(settings) as after:
        assert await offset(after, path) == 3
        assert (await patch(after, path, 3, b"def")).status_code == 204
    assert Store(tmp_path).original(path.split("/")[-1]).read_bytes() == b"abcdef"


async def test_failed_disk_append_rolls_back(client, tmp_path, monkeypatch):
    path = await create_upload(client, 6)
    assert (await patch(client, path, 0, b"abc")).status_code == 204
    from cliprelay import storage

    real_write = storage.os.write

    def broken_write(fd, body):
        if body == b"def":
            return real_write(fd, body[:1])
        if body == b"ef":
            raise OSError("injected disk failure")
        return real_write(fd, body)

    with monkeypatch.context() as context:
        context.setattr(storage.os, "write", broken_write)
        assert (await patch(client, path, 3, b"def")).status_code == 503
    assert await offset(client, path) == 3
    assert (await patch(client, path, 3, b"def")).status_code == 204
    assert Store(tmp_path).original(path.split("/")[-1]).read_bytes() == b"abcdef"


async def test_failed_rollback_does_not_report_a_partial_chunk(tmp_path, monkeypatch):
    from cliprelay import storage

    real_write = storage.os.write

    def broken_write(fd, body):
        if body == b"def":
            return real_write(fd, body[:1])
        if body == b"ef":
            raise OSError("injected disk failure")
        return real_write(fd, body)

    def broken_truncate(_fd, _length):
        raise OSError("injected rollback failure")

    settings = Settings(tmp_path)
    async with asgi_client(settings) as before:
        path = await create_upload(before, 6)
        assert (await patch(before, path, 0, b"abc")).status_code == 204
        with monkeypatch.context() as context:
            context.setattr(storage.os, "write", broken_write)
            context.setattr(storage.os, "ftruncate", broken_truncate)
            assert (await patch(before, path, 3, b"def")).status_code == 503
        assert (await before.head(path)).status_code == 503

    async with asgi_client(settings) as after:
        response = await after.head(path)
        assert response.status_code == 503
        assert "Upload-Offset" not in response.headers
        assert (await after.post(f"{path}/complete")).status_code == 503
