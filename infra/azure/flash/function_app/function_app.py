"""Public Flash gateway for flash.tyharbin.com (design: docs/design/flash-to-app-continuity.md).

Browsers claim and complete the synthetic F0 toy job; the verifier is this process, never the
caller. Accepted results become ledger evidence. A session id plus its one-time secret can ask for
a short pairing code. The signed Android build is served only with the owner's download key.
"""
from __future__ import annotations

import hmac
import json
import os
import threading
import time
from collections import defaultdict, deque

import azure.functions as func
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from long_haul_flash import flash_gateway
from long_haul_flash.flash_azure import BlobStore
from long_haul_flash.flash_sessions import FlashLedger

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

MAX_BODY = 4096
RATE_PER_MINUTE = 30
_hits: dict[str, deque] = defaultdict(deque)
_lock = threading.Lock()
_services: dict[str, object] = {}


def _blob_service() -> BlobServiceClient:
    if "blob" not in _services:
        _services["blob"] = BlobServiceClient(os.environ["FLASH_STORAGE_URL"], credential=DefaultAzureCredential())
    return _services["blob"]  # type: ignore[return-value]


def _ledger() -> FlashLedger:
    if "ledger" not in _services:
        _services["ledger"] = FlashLedger(BlobStore(_blob_service().get_container_client("flash-state")))
    return _services["ledger"]  # type: ignore[return-value]


def _reply(status: int, body: dict) -> func.HttpResponse:
    return func.HttpResponse(json.dumps(body, separators=(",", ":")), status_code=status, mimetype="application/json",
                             headers={"Cache-Control": "no-store"})


def _limited(req: func.HttpRequest) -> bool:
    forwarded = req.headers.get("x-forwarded-for", "unknown").split(",")[-1].strip().rsplit(":", 1)[0]
    now = time.monotonic()
    with _lock:
        window = _hits[forwarded]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= RATE_PER_MINUTE:
            return True
        window.append(now)
        if len(_hits) > 5000:
            _hits.clear()
    return False


def _json(req: func.HttpRequest) -> object:
    raw = req.get_body()
    if not 0 < len(raw) <= MAX_BODY:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _key() -> bytes:
    return os.environ["FLASH_CLAIM_KEY"].encode()


@app.route(route="claim", methods=["POST"])
def claim(req: func.HttpRequest) -> func.HttpResponse:
    return _reply(429, {"error": "slow down"}) if _limited(req) else _reply(*flash_gateway.claim(_key()))


@app.route(route="complete", methods=["POST"])
def complete(req: func.HttpRequest) -> func.HttpResponse:
    if _limited(req):
        return _reply(429, {"error": "slow down"})
    return _reply(*flash_gateway.complete(_ledger(), _key(), _json(req), source="browser"))


@app.route(route="pair-code", methods=["POST"])
def pair_code(req: func.HttpRequest) -> func.HttpResponse:
    if _limited(req):
        return _reply(429, {"error": "slow down"})
    return _reply(*flash_gateway.pair_code(_ledger(), _json(req)))


def _authorized(req: func.HttpRequest) -> bool:
    supplied = req.headers.get("x-download-key", "")
    return bool(supplied) and hmac.compare_digest(supplied.encode(), os.environ["FLASH_DOWNLOAD_KEY"].encode())


@app.route(route="app/current", methods=["GET"])
def app_current(req: func.HttpRequest) -> func.HttpResponse:
    if _limited(req) or not _authorized(req):
        return _reply(401, {"error": "download key required"})
    blob = _blob_service().get_blob_client("releases", "android/current.json")
    try:
        return func.HttpResponse(blob.download_blob().readall(), mimetype="application/json", headers={"Cache-Control": "no-store"})
    except Exception:  # noqa: BLE001 - any storage failure means nothing is published
        return _reply(404, {"error": "no release published"})


@app.route(route="app/apk", methods=["GET"])
def app_apk(req: func.HttpRequest) -> func.HttpResponse:
    if _limited(req) or not _authorized(req):
        return _reply(401, {"error": "download key required"})
    store = _blob_service().get_container_client("releases")
    try:
        receipt = json.loads(store.get_blob_client("android/current.json").download_blob().readall())
        name = receipt["apk"]["fileName"]
        if name != f"long-haul-{int(receipt['versionCode'])}.apk":
            raise ValueError
        data = store.get_blob_client(f"android/{name}").download_blob().readall()
    except Exception:  # noqa: BLE001
        return _reply(404, {"error": "no release published"})
    return func.HttpResponse(data, mimetype="application/vnd.android.package-archive",
                             headers={"Cache-Control": "no-store", "Content-Disposition": f'attachment; filename="{name}"'})
