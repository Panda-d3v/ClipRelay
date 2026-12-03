import fcntl
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

LOG = logging.getLogger(__name__)
UPLOAD_ID = re.compile(r"[0-9a-f]{32}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    write_failed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    upload_id TEXT PRIMARY KEY REFERENCES uploads(id),
    state TEXT NOT NULL CHECK (state IN ('queued', 'processing', 'ready', 'failed')),
    queued_at REAL NOT NULL,
    started_at REAL,
    encode_seconds REAL,
    failure TEXT
);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(queued_at) WHERE state = 'queued';
"""

STATUS_QUERY = """
SELECT u.size_bytes, u.write_failed, j.state, j.queued_at, j.started_at,
       j.encode_seconds, j.failure
FROM uploads AS u LEFT JOIN jobs AS j ON j.upload_id = u.id
WHERE u.id = ?
"""


class UploadError(Exception):
    def __init__(self, status: int, message: str, offset: int | None = None):
        super().__init__(message)
        self.status = status
        self.offset = offset


class ProcessAlreadyRunning(Exception):
    pass


@contextmanager
def process_lock(path: Path, *, wait: bool = False) -> Iterator[None]:
    with path.open("a+b") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise ProcessAlreadyRunning(path.name) from None
        yield


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.originals = root / "uploads"
        self.previews = root / "previews"
        self.database = root / "cliprelay.sqlite3"
        self._locks = weakref.WeakValueDictionary()
        self._locks_guard = threading.Lock()
        self._unusable = set()

    def initialize(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.originals.mkdir(exist_ok=True, mode=0o700)
        self.previews.mkdir(exist_ok=True, mode=0o700)
        with (
            process_lock(self.root / ".schema.lock", wait=True),
            closing(self.connect()) as connection,
        ):
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
            connection.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def original(self, upload_id: str) -> Path:
        return self.originals / f"{upload_id}.bin"

    def preview(self, upload_id: str) -> Path:
        return self.previews / f"{upload_id}.mp4"

    def _lock(self, upload_id: str) -> threading.Lock:
        if not UPLOAD_ID.fullmatch(upload_id):
            raise UploadError(404, "Upload not found.")
        with self._locks_guard:
            lock = self._locks.get(upload_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[upload_id] = lock
            return lock

    def _upload(self, connection: sqlite3.Connection, upload_id: str) -> sqlite3.Row:
        row = connection.execute(STATUS_QUERY, (upload_id,)).fetchone()
        if row is None:
            raise UploadError(404, "Upload not found.")
        if row["write_failed"] or upload_id in self._unusable:
            raise UploadError(503, "This upload cannot recover from a storage failure.")
        return row

    def create(self, filename: str, size_bytes: int) -> str:
        upload_id = uuid.uuid4().hex
        path = self.original(upload_id)
        with path.open("xb"):
            pass
        try:
            with closing(self.connect()) as connection, connection:
                connection.execute(
                    "INSERT INTO uploads(id, filename, size_bytes) VALUES (?, ?, ?)",
                    (upload_id, filename, size_bytes),
                )
        except sqlite3.Error:
            path.unlink(missing_ok=True)
            raise
        return upload_id

    def offset(self, upload_id: str) -> tuple[int, int]:
        with self._lock(upload_id), closing(self.connect()) as connection:
            row = self._upload(connection, upload_id)
            return self.original(upload_id).stat().st_size, row["size_bytes"]

    def append(self, upload_id: str, offset: int, body: bytearray) -> int:
        with self._lock(upload_id), closing(self.connect()) as connection:
            row = self._upload(connection, upload_id)
            with self.original(upload_id).open("r+b", buffering=0) as original:
                fd = original.fileno()
                saved = os.fstat(fd).st_size
                if row["state"] is not None:
                    raise UploadError(409, "Upload has been finalized.", saved)
                if offset != saved:
                    raise UploadError(409, "Upload offset does not match.", saved)
                if len(body) > row["size_bytes"] - saved:
                    raise UploadError(413, "Chunk exceeds the remaining upload length.")

                original.seek(saved)
                remaining = memoryview(body)
                try:
                    while remaining:
                        written = os.write(fd, remaining)
                        if written == 0:
                            raise OSError("write made no progress")
                        remaining = remaining[written:]
                except OSError as write_error:
                    try:
                        os.ftruncate(fd, saved)
                    except OSError:
                        LOG.exception(
                            "Could not roll back a failed append for %s", upload_id
                        )
                        self._unusable.add(upload_id)
                        with connection:
                            connection.execute(
                                "UPDATE uploads SET write_failed = 1 WHERE id = ?",
                                (upload_id,),
                            )
                    raise UploadError(
                        503, "A storage error interrupted the write."
                    ) from write_error
                return saved + len(body)

    def complete(self, upload_id: str) -> dict:
        with self._lock(upload_id), closing(self.connect()) as connection, connection:
            row = self._upload(connection, upload_id)
            saved = self.original(upload_id).stat().st_size
            if saved != row["size_bytes"]:
                raise UploadError(409, "Upload is incomplete.", saved)
            if row["state"] is None:
                connection.execute(
                    "INSERT INTO jobs(upload_id, state, queued_at) VALUES (?, 'queued', ?) "
                    "ON CONFLICT(upload_id) DO NOTHING",
                    (upload_id, time.time()),
                )
                row = self._upload(connection, upload_id)
            return self._status(upload_id, row, saved)

    def status(self, upload_id: str) -> dict:
        with self._lock(upload_id), closing(self.connect()) as connection:
            row = self._upload(connection, upload_id)
            return self._status(upload_id, row, self.original(upload_id).stat().st_size)

    def _status(self, upload_id: str, row: sqlite3.Row, saved: int) -> dict:
        status = {
            "id": upload_id,
            "status": row["state"] or "uploading",
            "acceptedBytes": saved,
            "sizeBytes": row["size_bytes"],
        }
        if row["started_at"] is not None:
            status["queueSeconds"] = max(0, row["started_at"] - row["queued_at"])
        if row["encode_seconds"] is not None:
            status["encodeSeconds"] = row["encode_seconds"]
        if row["failure"] is not None:
            status["failure"] = row["failure"]
        if row["state"] == "ready":
            status["previewUrl"] = f"/uploads/{upload_id}/preview"
        return status

    def ready_preview(self, upload_id: str) -> Path:
        with self._lock(upload_id), closing(self.connect()) as connection:
            row = self._upload(connection, upload_id)
            if row["state"] != "ready":
                raise UploadError(404, "Preview is not ready.")
            return self.preview(upload_id)

    def recover_jobs(self) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE jobs SET state = 'queued', started_at = NULL "
                "WHERE state = 'processing'"
            )
        for path in self.previews.glob(".partial-*.mp4"):
            path.unlink(missing_ok=True)

    def claim_job(self) -> str | None:
        with closing(self.connect()) as connection, connection:
            job = connection.execute(
                "SELECT upload_id FROM jobs WHERE state = 'queued' ORDER BY queued_at LIMIT 1"
            ).fetchone()
            if job is None:
                return None
            upload_id = job["upload_id"]
            connection.execute(
                "UPDATE jobs SET state = 'processing', started_at = ? WHERE upload_id = ?",
                (time.time(), upload_id),
            )
            return upload_id

    def finish_job(self, upload_id: str, seconds: float, failure: str | None) -> None:
        with closing(self.connect()) as connection, connection:
            connection.execute(
                "UPDATE jobs SET state = ?, encode_seconds = ?, failure = ? WHERE upload_id = ?",
                ("failed" if failure else "ready", seconds, failure, upload_id),
            )
