# New-user onboarding and one-click deploy

Status: **Linux deploy is built and has been run for real** (Kestrel, an ARM64 Jetson, over the owner's existing SSH access, including a real Undo). Seeing devices and their plans works in the app and the localhost console. Windows and macOS are not built.

## The story

A new user has Tailscale on a few devices and wants them working as one fleet. They can start in three places, and each ends at the same Fleet view.

| Start | First step | What they see next |
|---|---|---|
| A computer | Install Long Haul, run `python -m long_haul.bridge.fleet`, open `http://127.0.0.1:8788` | This host as the first vessel, a Contribute switch, and every other tailnet device with an **Add to fleet** button |
| A phone | Install the app from `flash.tyharbin.com/app.html` and turn on Tailscale | The Fleet tab asks for the Fleet address, then shows the same vessels and tailnet devices |
| A browser | Contribute a toy job on `flash.tyharbin.com` and choose Remember this session | A pairing code that carries the session into the app ([Flash to app continuity](flash-to-app-continuity.md)) |

The first computer becomes the **Fleet host**. It runs the bridge and is the only place deploy runs from. The phone app and the console are windows onto it, so they never hold remote-access rights themselves.

## Seeing devices (built)

The bridge reads `tailscale status` and lists every peer with its OS, online state, direct or relayed path, tags, whether Tailscale SSH is on, and whether it is already a vessel. Choosing a device shows a **dry-run plan**: the steps a deploy would take and anything blocking it. The console serves this at `/api/state` and `/api/plan`. The app reads it from `GET /v1/tailnet`, where each peer carries its plan.

What the plans say, by device type:

- **Phones:** install the app and enrol. Nothing is installed remotely.
- **Linux:** deploy over the SSH access you already have (below).
- **macOS:** not built yet; the plan says so.
- **Windows:** install locally. The installer uses SSH and systemd, so it does not apply, and adding a second remote-access channel is deliberately out of scope.

## One-click deploy (built for Linux)

### The access model: you SSH in, Long Haul uses that

Long Haul never creates, copies or changes SSH access. You get `ssh <name>` working your own way (key, agent, `~/.ssh/config`), and Long Haul uses it:

- Only hosts you named in your own `~/.ssh/config` are candidates, matched to tailnet devices by name, MagicDNS name or tailnet address. Arbitrary `user@host` is never accepted.
- Connections use the system OpenSSH in batch mode with forwarding off and normal host-key checking. If the host key is new or changed, or the key is refused, the plan says exactly what to do and nothing runs.
- Nothing is added to the device's SSH setup, and no keys are copied.

Tailscale SSH is not required. It would take over SSH on the device's tailnet address and could break existing access such as the fleet controller's pinned-key connection to Kestrel, so it stays a later option for devices with no SSH at all.

### What a run does (all of this ran on Kestrel)

1. **Plan.** The console checks your SSH access, shows the steps and any blockers, and fingerprints the plan. Deploy needs the bridge started with `--allow-deploy`, and the request must quote the plan hash you saw; if anything changed, it refuses.
2. **Connect** over your SSH access.
3. **Inspect** read-only: Linux, systemd user services running, linger on. If linger is off the run stops and shows the one command to run.
4. **Send the release** (a wheel built from this host's source) and verify its SHA-256 on the device.
5. **Install** under `~/.local/share/long-haul` only: a pinned uv (checked against its SHA-256), a private Python 3.12.13, and a virtual environment. No sudo, no system Python, no shell profiles.
6. **Start a user service** that serves the read-only inventory on the device's tailnet address only, capped at 512 MB, no new privileges, for your tailnet account only.
7. **Probe** it over the tailnet. The device counts as added only if the probe answers.
8. **Record.** Every attempt, including failures, is appended to `onboarding.jsonl`; it is never rewritten. That log is also the registry: this host's fleet view merges inventory from every device whose latest event is a finished deploy, shows an unreachable one as unknown, and drops it after a finished Undo.
9. **Undo** removes the unit, the virtual environment, Python and uv, only for devices this host deployed, and records it.

A failed step stops the run and leaves the log entry; the bootstrap is safe to run again.

### Who may deploy

Deploy is an operator action on the Fleet host. It is off unless `--allow-deploy` is passed, the console only accepts it from the loopback page with its token, and the remote bridge accepts only the tailnet account that deployed it.

### What the first real runs found

- A hash-based wheel filename is rejected by the installer; the real filename is kept.
- A Windows checkout gave the shell script CRLF line endings, which broke `sh`; the script is normalized when loaded.
- Undo was unreachable for devices already in the fleet because their SSH alias was not looked up; fixed, with a one-minute cache so polling does not re-run `ssh`.
- Kestrel's inventory shows CPU and memory but not its GPU: generic Linux discovery uses `nvidia-smi`, which Jetson lacks. That is a discovery gap, not a deploy problem.

## Rollout

| Phase | Scope | State |
|---|---|---|
| 0 | List tailnet devices with dry-run plans in the app and console | Built |
| 1 | Linux deploy and Undo over the owner's SSH access, from the console | Built, run on Kestrel |
| 2 | Deploy from the app (it asks the Fleet host to run it) | Next |
| 3 | The app finds the Fleet host by probing tailnet peers on port 8787, so nobody types an address | Next |
| 4 | Jetson GPU discovery; macOS and Windows installers | Later |
| 5 | Contribute real workloads (NPU, GPU) once qualification evidence exists | Later |

## Decisions still open

- **Dependencies:** the wheel's own dependencies come from PyPI at install time. Pinning them with hashes, as the Kestrel qualification does with `requirements.lock`, is the next hardening step.
- **Where the wheel comes from:** it is built from the Fleet host's source checkout. Serving a signed wheel from the Azure `releases` container would remove the need for a checkout and `uv` on that host.
