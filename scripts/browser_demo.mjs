import assert from "node:assert/strict";
import { stat } from "node:fs/promises";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const { chromium } = require("playwright");
const baseUrl = process.argv[2] || "http://127.0.0.1:8000";
const clip = process.argv[3] || "demo.mp4";
const chunkBytes = 1024 * 1024;
const { size } = await stat(clip);
assert(size > 3 * chunkBytes, "Use the generated demo fixture.");

const browser = await chromium.launch({ channel: "chromium" });
try {
  const context = await browser.newContext();
  const page = await context.newPage();
  const network = await context.newCDPSession(page);
  const throttle = (offline, uploadThroughput = 512 * 1024) => network.send(
    "Network.emulateNetworkConditions",
    { offline, latency: 60, downloadThroughput: 8 * chunkBytes, uploadThroughput },
  );
  await network.send("Network.enable");

  const patches = [];
  const previewResponses = [];
  page.on("request", (request) => {
    if (request.method() === "PATCH") {
      patches.push(Number(request.headers()["upload-offset"]));
    }
  });
  page.on("response", (response) => {
    if (new URL(response.url()).pathname.endsWith("/preview")) {
      previewResponses.push(response.status());
    }
  });

  await page.goto(baseUrl);
  await page.locator("#clip").setInputFiles(clip);
  await throttle(false);
  const secondChunk = page.waitForRequest((request) => request.method() === "PATCH"
    && request.headers()["upload-offset"] === String(chunkBytes));
  await page.getByRole("button", { name: "Start upload" }).click();
  await secondChunk;
  await page.waitForFunction(() => document.querySelector("progress").value >= 1024 * 1024);
  await throttle(true);
  await page.waitForFunction(() => document.querySelector("#status").dataset.state === "retrying");

  const resume = page.getByRole("button", { name: "Retry", exact: true });
  await resume.waitFor({ timeout: 25_000 });
  assert(await resume.isEnabled());
  const acknowledgedHead = page.waitForResponse((response) => response.request().method() === "HEAD"
    && response.status() === 204);
  const patchCount = patches.length;
  await throttle(false);
  await resume.click();

  const head = await acknowledgedHead;
  const recovered = Number(await head.headerValue("Upload-Offset"));
  assert(recovered >= chunkBytes && recovered < size, `unexpected recovered offset ${recovered}`);
  await page.waitForFunction(() => document.querySelector("#status").dataset.state === "ready", undefined, {
    timeout: 35_000,
  });
  assert.equal(patches[patchCount], recovered, "The next PATCH must begin at the HEAD offset.");
  assert.equal(await page.locator("progress").evaluate((bar) => bar.value), size);
  await throttle(false, 8 * chunkBytes);

  const player = page.locator("video");
  await player.evaluate(async (video) => {
    video.muted = true;
    await video.play();
  });
  await page.waitForFunction(() => {
    const video = document.querySelector("video");
    return video.currentTime > 0.25 && video.videoWidth > 0;
  });
  assert(previewResponses.includes(206), "The browser should load the MP4 using a Range request.");
  console.log(JSON.stringify({
    uploadPath: new URL(head.url()).pathname,
    recoveredOffset: recovered,
    totalBytes: size,
    videoWidth: await player.evaluate((video) => video.videoWidth),
    videoHeight: await player.evaluate((video) => video.videoHeight),
    rangeResponse: 206,
  }));
} finally {
  await browser.close();
}
