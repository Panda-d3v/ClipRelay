import { relay } from "./upload.mjs";

const form = document.querySelector("form");
const input = document.querySelector("#clip");
const button = document.querySelector("#start");
const progress = document.querySelector("#progress");
const bytes = document.querySelector("#bytes");
const status = document.querySelector("#status");
const preview = document.querySelector("#preview");

let session = null;
let active = false;

function update(state, message) {
  progress.max = session?.file.size || 1;
  progress.value = session?.offset || 0;
  bytes.textContent = session
    ? `${session.offset.toLocaleString()} of ${session.file.size.toLocaleString()} bytes saved`
    : "0 bytes saved";
  status.dataset.state = state;
  status.textContent = message;
}

input.addEventListener("change", () => {
  const file = input.files[0];
  session = file ? { file, offset: 0, checkOffset: false, completed: false } : null;
  preview.hidden = true;
  preview.removeAttribute("src");
  preview.load();
  button.textContent = "Start upload";
  button.disabled = !file?.size;
  update("idle", file?.size ? "Ready to upload." : "Choose a nonempty video to start.");
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!session?.file.size || active || button.disabled) return;
  active = true;
  input.disabled = true;
  button.disabled = true;
  try {
    const result = await relay(session, update);
    if (result.status === "failed") {
      update("failed", result.failure || "The preview could not be generated.");
      return;
    }
    preview.src = result.previewUrl;
    preview.hidden = false;
    update("ready", "Preview ready.");
  } catch (error) {
    if (error.retryable) {
      update("retrying", "Connection interrupted. Reconnect and select Retry.");
      button.textContent = "Retry";
      button.disabled = false;
    } else {
      update("failed", error.message);
    }
  } finally {
    active = false;
    input.disabled = false;
  }
});
