import { createGatewayClient, sha256Hex } from "./gateway.mjs";
import { createSignIn } from "./signin.mjs";

const signInButton = document.querySelector("#signin");
const downloadButton = document.querySelector("#download");
const releaseOutput = document.querySelector("#release");

const gateway = createGatewayClient();
const signIn = createSignIn();
let token = null;
let release = null;

function say(message) {
  releaseOutput.textContent = message;
}

function explain(error) {
  if (error.status === 403) return "That account may not download this build. Sign in with the owner's account.";
  if (error.status === 401) return "Your sign-in has expired. Sign in again.";
  return error.message;
}

async function showRelease() {
  say("Checking…");
  release = await gateway.appCurrent(token);
  const mb = (release.apk.sizeBytes / 1048576).toFixed(1);
  say(`Version ${release.versionName} (build ${release.versionCode}), ${mb} MB. SHA-256 ${release.apk.sha256.slice(0, 16)}…`);
  downloadButton.hidden = false;
  signInButton.hidden = true;
}

signInButton.addEventListener("click", async () => {
  signInButton.disabled = true;
  try {
    await signIn.begin();
  } catch (error) {
    say(error.message);
    signInButton.disabled = false;
  }
});

downloadButton.addEventListener("click", async () => {
  if (!release) return;
  downloadButton.disabled = true;
  say("Downloading…");
  try {
    const bytes = await gateway.appApk(token);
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
    say(explain(error));
    signInButton.hidden = error.status !== 401 && error.status !== 403;
  } finally {
    downloadButton.disabled = false;
  }
});

try {
  token = await signIn.finish();
  if (token) await showRelease();
} catch (error) {
  say(explain(error));
}
