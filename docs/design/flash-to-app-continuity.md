# Flash to app continuity

Status: **built and deployed** except where marked. The gateway and storage run in Azure; the website changes ship with the next Pages deploy.

## Goal

Visit `flash.tyharbin.com`, contribute compute in the browser, disconnect, install the Android app from the same site, connect it, contribute from the phone, and see evidence of the earlier browser session on the Fleet tab.

## Decisions

- **Linking is opt-in.** A browser session has no identity unless its owner presses "Remember this session". That shows a short single-use code; entering it in the app links the two. This keeps the Flash prototype's rule that it stores no identity and fingerprint for anyone who does not opt in.
- **The APK download is private.** It is for the owner, not the public, since the app is a private build. It is served from private Azure Blob behind a small Function, using the Wardriver receipt model.
- **Evidence means accepted work.** A session counts only if a trusted external verifier accepted a Flash job result. A worker saying it finished is not evidence.

## Flow

1. The browser joins (capability snapshot only; no network). The optional **Contribute a toy job** button claims a signed job from the gateway, runs it in the Dedicated Worker, and sends the result back. The gateway recomputes the answer itself; only a match is accepted. *(Built and exercised in a real browser against the deployed gateway.)*
2. The gateway records a session and returns a session id plus a one-time secret, held only in the page's memory. **Remember this session** turns that into a one-time pairing code. *(Built.)*
3. The owner downloads the signed build from `flash.tyharbin.com/app.html` after signing in with Microsoft; the page verifies size and SHA-256 before offering the file. *(Built; the page ships with the next Pages deploy.)*
4. In the app, on the tailnet, the owner either enrols the phone or enters the code. The Fleet bridge links the session to the phone. Codes are single use, expire after 10 minutes, and failed guesses are rate limited. A phone id belongs to the tailnet node that first enrolled it. *(Built.)*
5. The phone runs the same toy job through the bridge, which verifies it with the same code and records it against that phone. *(Built. CPU toy job only; not NPU or GPU.)*
6. Fleet lists the phone with its verified sessions by source, for example "1 from the browser, 5 from this app". *(Built.)*

## What is built

- Gateway: Azure Function `longhaul-flash-3244b5f686` in `rg-long-haul-reference` (Flex Consumption, max 4 instances), storage `lhflash3244b5f686` with identity-only access, secrets as Key Vault references. Source in `infra/azure/flash/`.
- Download sign-in: a single-tenant Entra app registration that only the owner is assigned to. The page uses the authorization code flow with PKCE and keeps the access token in memory. The gateway verifies the token's signature, issuer, audience, expiry, `download` scope and the owner's object id (`function_app/owner_auth.py`); if the settings are missing, the release routes fail rather than open. This sign-in only gates the download. Inside Fleet, identity is still the tailnet's.
- Shared standard-library modules in `src/long_haul/bridge/`: `flash_jobs`, `flash_sessions`, `flash_gateway`, `flash_azure`. The ledger is a single Blob with ETag-conditional transactions, shared by the Function and the bridge (`--ledger-blob`).
- Release signing: a PKCS12 key in Key Vault (`long-haul-android-keystore-*`). `android/scripts/release.py` builds a signed release from it, publishes the receipt, and uploads to the `releases` container.
- Browser: `gateway.mjs`, `toy-job.mjs`, `app.html`, and the Contribute panel, with unit tests.
- App: enrolment, pairing, a contribute switch, and session evidence on Fleet cards.

## What is not done

- **Custom API domain.** The gateway is at its `azurewebsites.net` name, with CORS limited to `https://flash.tyharbin.com`.
- **Pages deploy.** The workflow is updated but publishing is still behind `FLASH_PAGES_DEPLOY_ENABLED`.
- **Real compute.** The job is a synthetic CPU test. NPU, GPU and model work need qualification evidence first.
- **Ledger integrity.** One Blob holds the whole ledger, capped at 5000 sessions; fine for one owner, not for scale.
- **Release key rotation.** Changing the signer later would force a reinstall because the updater pins the signer.

## Open risks

- The public gateway is the first internet-facing surface in Long Haul. It needs its own rate limits and abuse review before it is exposed.
- A pairing code travels from browser to app by the owner typing it. It is only useful to someone who is also on the owner's tailnet with operator rights.
- Evidence shown in Fleet comes from the ledger, not from the browser. The browser cannot add to it without a verified result.
