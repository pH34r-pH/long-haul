"""Add a device to the fleet over the owner's own SSH access (design: docs/design/onboarding.md).

Steps run in a fixed order and stop at the first failure. Every attempt, including failures, is
appended to an onboarding log that is never rewritten. Nothing is installed outside the user's home,
and ``undo`` removes exactly what ``deploy`` created.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from .ssh_access import SSH_OPTIONS, Runner, check_access, run_process

UV_SHA256 = {
    "aarch64": "d636d1b678e9e7f367ecb22b46bd1cabbed234d6bc3b4d96365d2b507f72f86c",
    "x86_64": "fa82fd8dde8e8eefdecada6aa0889666556cfceb690d06e0c3bca49eb3070a63",
}
SAFE = re.compile(r"[A-Za-z0-9@._+-]{1,128}")
ROOT = ".local/share/long-haul"
UNIT = "long-haul-bridge.service"
PORT = 8787


class Step:
    def __init__(self, name: str, ok: bool, detail: str = "") -> None:
        self.name, self.ok, self.detail = name, ok, detail

    def view(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def bootstrap_script() -> bytes:
    raw = resources.files("long_haul.bridge").joinpath("deploy_assets", "bootstrap.sh").read_bytes()
    return raw.replace(b"\r\n", b"\n")  # a Windows checkout must not break the remote POSIX shell


def probe_http(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.load(response)


@dataclass(kw_only=True)
class Deployer:
    wheel: Path
    owner: str
    log: Path
    run: Runner = run_process
    probe: Callable[[str], dict[str, Any]] = probe_http
    clock: Callable[[], float] = time.time

    def _ssh(self, alias: str, command: str, stdin: bytes | None = None, timeout: float = 600.0):
        return self.run(["ssh", *SSH_OPTIONS, alias, command], stdin, timeout)

    def _remote_wheel(self, digest: str) -> str:
        """Keep the real wheel filename: installers read the version and tags from it."""
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", self.wheel.name):
            raise ValueError("unexpected wheel filename")
        return f"{ROOT}/incoming/{digest[:12]}/{self.wheel.name}"

    def _record(self, event: dict[str, Any]) -> None:
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"at": self.clock(), "owner": self.owner, **event}, separators=(",", ":")) + "\n")

    def deploy(self, alias: str, address: str, progress: Callable[[Step], None] = lambda _: None,
               requested_by: str | None = None) -> list[Step]:
        steps: list[Step] = []

        def done(step: Step) -> bool:
            steps.append(step)
            progress(step)
            return step.ok

        asked = {"requestedBy": requested_by} if requested_by else {}
        started = {"event": "deploy-started", "alias": alias, "address": address, **asked}
        if not (SAFE.fullmatch(alias) and SAFE.fullmatch(address) and SAFE.fullmatch(self.owner)):
            self._record({**started, "event": "deploy-refused"})
            return [Step("validate", False, "Unexpected characters in the host, address or owner.")]
        self._record(started)
        wheel_bytes = self.wheel.read_bytes()
        wheel_hash = hashlib.sha256(wheel_bytes).hexdigest()
        ok = (
            self._access(alias, done) and self._inspect(alias, done)
            and self._upload(alias, wheel_bytes, wheel_hash, done) and self._install(alias, address, done)
            and self._probe(address, done)
        )
        self._record({"event": "deploy-finished" if ok else "deploy-failed", "alias": alias, "address": address,
                      "wheelSha256": wheel_hash, "steps": [s.view() for s in steps], **asked})
        return steps

    def _access(self, alias: str, done: Callable[[Step], bool]) -> bool:
        status, detail = check_access(alias, self.run)
        return done(Step("Connect over your SSH access", status == "ok", detail))

    def _inspect(self, alias: str, done: Callable[[Step], bool]) -> bool:
        result = self._ssh(alias, "uname -sm; systemctl --user is-system-running 2>&1 | head -1; "
                                  "loginctl show-user \"$(id -un)\" -p Linger 2>&1 | head -1", timeout=30)
        lines = result.out.decode(errors="replace").splitlines()
        if result.code != 0 or len(lines) < 3:
            return done(Step("Inspect the device", False, result.err or "Could not read the device state."))
        system, state, linger = lines[0], lines[1], lines[2]
        if not system.startswith("Linux"):
            return done(Step("Inspect the device", False, f"{system}: only Linux is supported by this installer."))
        if state not in {"running", "degraded"}:
            return done(Step("Inspect the device", False, f"systemd user services are unavailable here ({state})."))
        if linger != "Linger=yes":
            return done(Step("Inspect the device", False, "Run `sudo loginctl enable-linger $USER` on the device once so the "
                                                         "service survives logouts, then try again."))
        return done(Step("Inspect the device", True, f"{system}, systemd user services running, linger on."))

    def _upload(self, alias: str, data: bytes, digest: str, done: Callable[[Step], bool]) -> bool:
        path = self._remote_wheel(digest)
        sent = self._ssh(alias, f"mkdir -p {ROOT}/incoming/{digest[:12]} && cat > {path} && sha256sum {path}", data, 300)
        remote = sent.out.decode(errors="replace").split()[:1]
        if sent.code != 0 or remote != [digest]:
            return done(Step("Send the release", False, sent.err or "The file arrived with a different checksum."))
        return done(Step("Send the release", True, f"{len(data) // 1024} KiB, SHA-256 {digest[:16]}... checked on the device."))

    def _install(self, alias: str, address: str, done: Callable[[Step], bool]) -> bool:
        name = "$HOME/" + self._remote_wheel(hashlib.sha256(self.wheel.read_bytes()).hexdigest())
        script = bootstrap_script()
        args = " ".join([name, address, self.owner, UV_SHA256["aarch64"], UV_SHA256["x86_64"]])
        result = self._ssh(alias, f"sh -s -- {args}", script, 900)
        text = result.out.decode(errors="replace")
        last = [line[5:] for line in text.splitlines() if line.startswith("STEP ")]
        if result.code != 0 or "done" not in last or "active" not in text:
            return done(Step("Install and start the service", False,
                             f"Stopped after: {last[-1] if last else 'start'}. {result.err[-300:]}".strip()))
        return done(Step("Install and start the service", True, "Private Python, virtual environment and a user service are in place."))

    def _probe(self, address: str, done: Callable[[Step], bool]) -> bool:
        error = ""
        for _ in range(5):
            try:
                fleet = self.probe(f"http://{address}:{PORT}/v1/fleet")
                if fleet.get("vessels"):
                    host = fleet["vessels"][0]
                    return done(Step("Probe it over the tailnet", True, f"Answered as {host.get('name')} with {len(host.get('resources', []))} parts."))
                error = "It answered but listed no vessels."
            except (urllib.error.URLError, OSError, ValueError) as failure:
                error = f"No answer yet ({failure})."
            time.sleep(2)
        return done(Step("Probe it over the tailnet", False, error))

    def undo(self, alias: str, requested_by: str | None = None) -> list[Step]:
        if not SAFE.fullmatch(alias):
            return [Step("validate", False, "Unexpected characters in the host.")]
        script = (f"systemctl --user disable --now {UNIT} 2>/dev/null; rm -f \"$HOME/.config/systemd/user/{UNIT}\"; "
                  f"systemctl --user daemon-reload; rm -rf \"$HOME/{ROOT}\"; echo removed")
        result = self._ssh(alias, script, timeout=120)
        ok = result.code == 0 and b"removed" in result.out
        asked = {"requestedBy": requested_by} if requested_by else {}
        self._record({"event": "undo-finished" if ok else "undo-failed", "alias": alias, **asked})
        return [Step("Remove the service and install", ok, result.err if not ok else "Service, virtual environment and Python removed.")]


def build_wheel(out: Path | None = None) -> Path:
    """Build the wheel that gets sent to devices, from the source this bridge is running."""
    import shutil
    import subprocess
    import tempfile

    root = Path(__file__).resolve().parents[3]
    if not (root / "pyproject.toml").is_file():
        raise RuntimeError("Deploy needs a source checkout of Long Haul to build the release from.")
    out = out or Path(tempfile.mkdtemp(prefix="long-haul-wheel-"))
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("Deploy needs uv on this host to build the release.")
    subprocess.run([uv, "build", "--wheel", "--out-dir", str(out), str(root)], check=True, capture_output=True)
    return next(out.glob("long_haul-*.whl"))
