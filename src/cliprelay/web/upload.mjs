const CHUNK_BYTES = 1024 * 1024;
const REQUEST_TIMEOUT_MS = 20_000;
const MAX_RETRIES = 5;
const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));

export class RelayError extends Error {
  constructor(message, retryable = false) {
    super(message);
    this.retryable = retryable;
  }
}

async function request(path, options = {}, { json = false, offsetConflict = false } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(path, {
      ...options,
      signal: controller.signal,
      cache: "no-store",
    });
    if (!response.ok) {
      const retryable = response.status >= 500
        || [408, 429].includes(response.status)
        || (offsetConflict && response.status === 409);
      const body = await response.json().catch(() => null);
      throw new RelayError(body?.detail || `Request failed (HTTP ${response.status}).`, retryable);
    }
    return json ? { response, data: await response.json() } : { response };
  } catch (error) {
    if (error instanceof RelayError) throw error;
    throw new RelayError("Connection interrupted.", true);
  } finally {
    clearTimeout(timer);
  }
}

function byteHeader(response, name) {
  const value = response.headers.get(name);
  if (value === null || !/^\d+$/.test(value) || !Number.isSafeInteger(Number(value))) {
    throw new RelayError(`The server did not provide a valid ${name}.`, true);
  }
  return Number(value);
}

async function readOffset(location, size) {
  const { response } = await request(location, { method: "HEAD" });
  const offset = byteHeader(response, "Upload-Offset");
  if (byteHeader(response, "Upload-Length") !== size || offset > size) {
    throw new RelayError("The server upload length does not match this file.");
  }
  return offset;
}

async function sendChunk(session) {
  const { file, location, offset } = session;
  const chunk = file.slice(offset, offset + CHUNK_BYTES);
  const { response } = await request(location, {
    method: "PATCH",
    headers: {
      "Content-Type": "application/octet-stream",
      "Upload-Offset": String(offset),
      "Upload-Chunk-Length": String(chunk.size),
    },
    body: chunk,
  }, { offsetConflict: true });
  const saved = byteHeader(response, "Upload-Offset");
  if (saved !== offset + chunk.size) {
    throw new RelayError("The server reported an unexpected offset.", true);
  }
  return saved;
}

async function withRetry(operation, onRetry) {
  for (let attempt = 0; ; attempt += 1) {
    try {
      return await operation();
    } catch (error) {
      if (!error.retryable || attempt >= MAX_RETRIES) throw error;
      const delay = Math.min(500 * 2 ** attempt, 4_000);
      onRetry(delay);
      await sleep(delay);
    }
  }
}

export async function relay(session, update) {
  const { file } = session;
  const onRetry = (delay) => update(
    "retrying",
    `Connection interrupted. Retrying in ${delay / 1000}s…`,
  );

  if (!session.location) {
    update("uploading", "Starting upload…");
    session.location = await withRetry(async () => {
      const { response } = await request("/uploads", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ filename: file.name, sizeBytes: file.size }),
      });
      const location = response.headers.get("Location");
      if (!location || !/^\/uploads\/[0-9a-f]{32}$/.test(location)) {
        throw new RelayError("The server did not provide an upload location.");
      }
      return location;
    }, onRetry);
  }

  while (session.offset < file.size || session.checkOffset) {
    await withRetry(async () => {
      if (session.checkOffset) {
        session.offset = await readOffset(session.location, file.size);
        session.checkOffset = false;
      }
      update("uploading", "Uploading…");
      if (session.offset === file.size) return;
      session.checkOffset = true;
      session.offset = await sendChunk(session);
      session.checkOffset = false;
      update("uploading", "Uploading…");
    }, onRetry);
  }

  update("processing", "Processing preview…");
  if (!session.completed) {
    const result = await withRetry(() => request(
      `${session.location}/complete`, { method: "POST" }, { json: true },
    ), onRetry);
    session.completed = true;
    if (result.data.status === "ready" || result.data.status === "failed") return result.data;
  }

  for (;;) {
    await sleep(500);
    const { data } = await withRetry(
      () => request(session.location, {}, { json: true }),
      onRetry,
    );
    if (data.status === "ready" || data.status === "failed") return data;
    update("processing", "Processing preview…");
  }
}
