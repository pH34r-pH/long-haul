# Long Haul for Android

The Work tab is a client for T3 Code's external MCP endpoint. T3 owns projects,
threads, provider selection, execution, and permissions. The Android app displays
T3's messages and activity and submits prompts as T3 tool calls.

## Run the app

1. Build with `bash ./gradlew :app:assembleDebug` from this directory. On Windows, use
   `.\gradlew.bat :app:assembleDebug`.
2. In T3 Code, open the environment menu and choose **Copy MCP URL**. For phone
   access over a tailnet, use the environment's Tailscale HTTPS address.
3. Paste the URL and choose **Approve in T3**. Approve the OAuth request in the
   browser within 10 minutes, then tap **Return to Long Haul**. While it waits, the
   app runs a short foreground service so Android does not pause the listener that
   receives the approval. T3 asks what the phone may do: threads started from the
   app request full access, so a lower choice limits them. The app keeps the approval (encrypted with an Android Keystore key), so
   you only repeat this after revoking the phone in T3.
4. **Work** is an inbox of your T3 threads: needs you, running, recent. Start new
   work from the workflow chips (research a paper, iterate on an idea, spec to
   issues, implement an issue) or the "Ask the fleet" box. The model and effort
   level are chosen under the message box, for new work and for replies; a change
   in an open thread applies when you send. Choose the project at the top of Work.
5. Messages render as Markdown, including tables, task lists and code. Mermaid
   diagrams are drawn on the phone by the bundled Mermaid script, in a web view
   with no network access; tap one to see it full screen and zoom. Remote images
   are not fetched, and only web and mail links open.

New threads are launched with T3's `full-access` runtime mode, so the agent acts
without asking you to approve each step. Review the results and any pull requests
it opens.

OAuth approval is handled by T3 Code.

## Fleet and updates

Both use the Fleet bridge, a small read-only service the phone reaches over the
tailnet. Tailscale decides who can connect; the bridge checks the caller with
`tailscale whois` and has no accounts of its own.

```sh
python -m long_haul.bridge.fleet --vessels <manifest dir> --releases <release dir>
```

- **Fleet tab:** `GET /v1/fleet` lists this host (read from the machine itself)
  and any Vessel manifests, with online state and direct/relayed path from
  `tailscale status`. Unmeasured values stay unknown, never zero. Each card names
  the CPU, GPUs, NPU and memory, and opens to cores, clocks, drivers and disks.
  Hosts report the NPUs their operating system lists. A phone cannot list its
  own, so it names one only for chip families published as having it, and says so.
  Under the hardware, three comparison lines come from a small table of published
  chip figures in `src/long_haul/bridge/ratings.py` (with sources): generation,
  peak FP32 TFLOPS with a rank in the fleet, and memory speed with the 4-bit model
  size that should fit. Unlisted hardware shows "Not rated". Enter the
  address as `http://<host>.<tailnet>.ts.net:8787` (plain HTTP is allowed only
  to `ts.net` names, since the tailnet encrypts it). `https` typed with port 8787 is
  corrected to `http`.
- **Updates (This phone tab):** `python android/scripts/publish_release.py <apk> --out <release dir>`
  writes a receipt (version, size, SHA-256, signer) read from the APK itself.
  The phone accepts an update only if the receipt's signer equals this install's
  signer, the download matches its size and checksum, the archive's package,
  version and signer match again, and Android's installer completes it. This
  follows the Wardriver private-update pattern. Installs wait while a message is
  being sent. Android asks once for "install unknown apps" permission.
  The app also checks by itself when it comes to the front: at most every six
  hours while the build is current, and no sooner than fifteen minutes after any
  attempt. That check never downloads anything and says nothing when the build is
  current or Fleet is unreachable. An available update appears above Work and
  Fleet until you install it or choose **Later**; a newer version is announced
  again. A check, download or pending install can be cancelled, and the downloaded
  file is deleted however it ends.
- **Look:** colours, spacing and type follow the shared `instrument` style tokens
  in `ui/theme/Tokens.kt`, in dark and light. From 600dp wide the tabs move to a
  side rail; from 840dp Work shows the inbox beside the open thread.

- **Contribute (This phone tab):** after enrolling, the compute switch runs the
  synthetic F0 toy job. It is CPU only and not a benchmark.
- **Add to fleet (Fleet tab):** when the host is started with
  `--allow-deploy --allow-remote-deploy`, a Linux device card checks the host's
  SSH access, shows the plan, and can add, update or undo. The phone holds no SSH
  access. See [onboarding](../docs/design/onboarding.md) for who may do this.

[T3 Code MCP setup](https://github.com/pingdotgg/t3code/blob/v0.1.13/docs/user/outside-agents.md)
