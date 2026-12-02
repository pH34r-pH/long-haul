import { createGatewayClient, sha256Hex } from "./gateway.mjs";

const keyInput = document.querySelector("#key");
const checkButton = document.querySelector("#check");
const downloadButton = document.querySelector("#download");
const releaseOutput = document.querySelector("#release");

const gateway = createGatewayClient();
let release = null;

function say(message) {
  releaseOutput.textContent = message;
}

checkButton.addEventListener("click", async () => {
  const key = keyInput.value.trim();
  if (!key) return say("Enter your download key first.");
  checkButton.disabled = true;
  downloadButton.hidden = true;
  say("Checking…");
  try {
    release = await gateway.appCurrent(key);
    const mb = (release.apk.sizeBytes / 1048576).toFixed(1);
    say(`Version ${release.versionName} (build ${release.versionCode}), ${mb} MB. SHA-256 ${release.apk.sha256.slice(0, 16)}…`);
    downloadButton.hidden = false;
  } catch (error) {
    release = null;
    say(error.status === 401 ? "That key was not accepted." : error.message);
  } finally {
    checkButton.disabled = false;
  }
});

downloadButton.addEventListener("click", async () => {
  if (!release) return;
  downloadButton.disabled = true;
  say("Downloading…");
  try {
    const bytes = await gateway.appApk(keyInput.value.trim());
    if (bytes.byteLength !== release.apk.sizeBytes || (await sha256Hex(bytes)) !== release.apk.sha256) {
      say("The downloaded file did not match its release record, so it was discarded. Try again, and do not install it.");
      return;
    }
    const url = URL.createObjectURL(new Blob([bytes], { type: "application/vnd.android.package-archive" }));
    const link = Object.assign(document.createElement("a"), { href: url, download: release.apk.fileName });
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
    say("Verified and saved. Open the downloaded file to install.");
  } catch (error) {
    say(error.message);
  } finally {
    downloadButton.disabled = false;
  }
});
