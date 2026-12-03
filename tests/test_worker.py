import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import anyio
import pytest

from cliprelay.storage import Store
from scripts.generate_clip import generate_clip
from scripts.local_service import running_worker
from tests.helpers import create_upload, patch

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def mp4(tmp_path_factory):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.fail("FFmpeg and ffprobe are required for media tests.")
    path = tmp_path_factory.mktemp("fixture") / "clip.mp4"
    generate_clip(path, profile="test")
    return path


async def final_result(client, path):
    with anyio.fail_after(12):
        while True:
            response = await client.get(path)
            assert response.status_code == 200
            result = response.json()
            if result["status"] in {"ready", "failed"}:
                return result
            await anyio.sleep(0.05)


async def test_worker_recovers_and_publishes_playable_mp4(client, tmp_path, mp4):
    content = mp4.read_bytes()
    path = await create_upload(client, len(content))
    offset = 0
    for start in range(0, len(content), 256 * 1024):
        response = await patch(
            client, path, offset, content[start : start + 256 * 1024]
        )
        assert response.status_code == 204
        offset = int(response.headers["Upload-Offset"])
    assert (await client.post(f"{path}/complete")).status_code == 202

    store = Store(tmp_path)
    upload_id = Path(path).name
    assert store.claim_job() == upload_id  # Simulate a worker that stopped mid-job.
    stale = store.previews / ".partial-crashed.mp4"
    stale.write_bytes(b"partial output")
    assert (await client.get(f"{path}/preview")).status_code == 404

    with running_worker(tmp_path) as worker:
        ready = await final_result(client, path)
        assert worker.poll() is None
        assert ready["status"] == "ready", ready
        assert ready["queueSeconds"] >= 0
        assert ready["encodeSeconds"] > 0
        assert not stale.exists()
        assert (await client.post(f"{path}/complete")).json() == ready

    original = store.original(upload_id).read_bytes()
    assert hashlib.sha256(original).digest() == hashlib.sha256(content).digest()
    preview_path = store.preview(upload_id)
    full = preview_path.read_bytes()
    assert full.index(b"moov") < full.index(b"mdat")
    assert (await client.head(ready["previewUrl"])).headers["Accept-Ranges"] == "bytes"
    response = await client.get(ready["previewUrl"], headers={"Range": "bytes=0-63"})
    assert response.status_code == 206
    assert response.headers["Content-Range"] == f"bytes 0-63/{len(full)}"
    assert response.content == full[:64]
    assert (await client.get(ready["previewUrl"])).content == full

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-of",
            "json",
            str(preview_path),
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )
    streams = json.loads(probe.stdout)["streams"]
    video, audio = streams
    assert video["codec_name"] == "h264"
    assert video["height"] <= 480 and video["width"] <= 854
    assert video["sample_aspect_ratio"] == "1:1"
    assert audio["codec_name"] == "aac"


async def test_invalid_media_has_safe_failure_and_worker_stays_running(
    client, tmp_path
):
    payload = b"fake MP4 with a private filename"
    path = await create_upload(client, len(payload), "private.mp4")
    assert (await patch(client, path, 0, payload)).status_code == 204
    assert (await client.post(f"{path}/complete")).status_code == 202
    with running_worker(tmp_path) as worker:
        failed = await final_result(client, path)
        assert worker.poll() is None
    assert failed["status"] == "failed"
    assert (
        failed["failure"] == "This file could not be decoded as a supported MP4 video."
    )
    assert "previewUrl" not in failed
    assert (await client.get(f"{path}/preview")).status_code == 404
    assert (await client.post(f"{path}/complete")).json() == failed
    assert not list(Store(tmp_path).previews.iterdir())
