"""Long Haul Home's loopback server: who may talk to it, what it serves, what it logs and what it must never import."""
from __future__ import annotations

import ast
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from long_haul.home import server as home_server
from long_haul.home.launcher import fixture_services
from long_haul.home.server import CSP, ERROR_COPY, HomeApp, create_server

ROOT = Path(__file__).resolve().parents[1]
HOME_SRC = ROOT / "src" / "long_haul" / "home"
SECRET = "launch-secret-for-tests"


# ---------------------------------------------------------------- harness

class Client:
    def __init__(self, server):
        self.server, self.cookie, self.csrf = server, None, None

    def raw(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=30)
        conn.request(method, path, body=body, headers=headers or {})
        return conn, conn.getresponse()

    def call(self, method, path, body=None, headers=None, **options):
        """``options``: ``auth`` and ``csrf`` (both default True) and ``json_body``."""
        sent = dict(headers or {})
        json_body = options.pop("json_body", None)
        auth, csrf = options.pop("auth", True), options.pop("csrf", True)
        assert not options, f"unexpected options: {sorted(options)}"
        if json_body is not None:
            body, sent["Content-Type"] = json.dumps(json_body), "application/json"
        if auth and self.cookie:
            sent["Cookie"] = self.cookie
        if csrf and self.csrf:
            sent["X-LH-CSRF"] = self.csrf
        conn, response = self.raw(method, path, body, sent)
        data = response.read()
        conn.close()
        return response.status, response, data

    def api(self, method, path, json_body=None, **kwargs):
        status, _response, data = self.call(method, path, json_body=json_body, **kwargs)
        try:
            return status, json.loads(data or b"{}")
        except ValueError:
            return status, {}

    def launch(self, secret=SECRET):
        status, response, _ = self.call("GET", f"/launch?secret={secret}", auth=False, csrf=False)
        if status == 303:
            self.cookie = response.getheader("Set-Cookie").split(";")[0]
            status, response, page = self.call("GET", "/", csrf=False)
            self.csrf = re.search(rb'name="lh-csrf" content="([^"]+)"', page).group(1).decode()
        return status

    def events(self, path, json_body=None, method="POST", stop_after=None):
        sent = {"Cookie": self.cookie, "X-LH-CSRF": self.csrf}
        body = None
        if json_body is not None:
            body, sent["Content-Type"] = json.dumps(json_body), "application/json"
        conn, response = self.raw(method, path, body, sent)
        out = []
        for block in response.read().decode().split("\n\n"):
            lines = [x for x in block.split("\n") if x and not x.startswith(":")]
            if lines:
                out.append((lines[0][len("event: "):], json.loads(lines[1][len("data: "):])))
            if stop_after and len(out) >= stop_after:
                break
        conn.close()
        return response.status, out

    def upload(self, name, data, chat_id=None, content_type="application/octet-stream"):
        boundary = "----lhtest"
        parts = []
        if chat_id:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat_id}\r\n'.encode())
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                      f"Content-Type: {content_type}\r\n\r\n").encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        status, _response, data = self.call("POST", "/api/files", b"".join(parts),
                                            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        return status, json.loads(data or b"{}")


class Home:
    def __init__(self, tmp_path, hardware="dual_1070"):
        self.root = tmp_path / "home"
        self.services, self.world = fixture_services(self.root, hardware)
        self.app = HomeApp(self.services)
        self.server = create_server(self.app, launch_secret=SECRET, instance_token="instance-token")
        self.server.start()
        self.client = Client(self.server)
        assert self.client.launch() == 200
        self.control = self.world.control

    def api(self, *a, **k):
        return self.client.api(*a, **k)

    def install(self):
        status, data = self.api("POST", "/api/setup/start", {})
        assert status == 202, data
        for _ in range(400):
            time.sleep(0.05)
            state = self.api("GET", "/api/state")[1]
            if state["phase"] == "ready":
                return state
        raise AssertionError("setup did not finish")

    def stop(self):
        try:
            self.server.shutdown()
        finally:
            self.server.server_close()
            self.app.close()
            for handler in list(self.server._access_log.handlers):
                handler.close()


@pytest.fixture
def home(tmp_path):
    h = Home(tmp_path)
    yield h
    h.stop()


def log_text(home) -> str:
    time.sleep(0.15)
    path = home.app.layout.logs / "home.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


# ---------------------------------------------------------------- listener, launch secret, sessions

def test_server_listens_on_loopback_only(home):
    assert home.server.server_address[0] == "127.0.0.1"
    assert home.app._listeners() == ["127.0.0.1", "127.0.0.1"] or all(a.startswith("127.") for a in home.app._listeners())


def test_the_page_needs_a_session_and_the_launch_link_works_once(tmp_path):
    h = Home.__new__(Home)
    h.root = tmp_path / "home"
    h.services, h.world = fixture_services(h.root, "dual_1070")
    h.app = HomeApp(h.services)
    h.server = create_server(h.app, launch_secret=SECRET)
    h.server.start()
    try:
        c = Client(h.server)
        status, _, page = c.call("GET", "/", auth=False, csrf=False)
        assert status == 401 and b"Open Long Haul from its shortcut" in page and b"lh-csrf" not in page
        assert c.launch("wrong-secret") == 403
        status, response, _ = c.call("GET", f"/launch?secret={SECRET}", auth=False, csrf=False)
        cookie = response.getheader("Set-Cookie")
        assert status == 303 and "HttpOnly" in cookie and "SameSite=Strict" in cookie and response.getheader("Location") == "/"
        status, _, _ = c.call("GET", f"/launch?secret={SECRET}", auth=False, csrf=False)
        assert status == 403  # one use only
    finally:
        h.stop()


def test_page_carries_the_csrf_token_and_the_fixture_flag(home):
    status, _response, page = home.client.call("GET", "/", csrf=False)
    assert status == 200 and b"{{CSRF}}" not in page and b"{{FIXTURE}}" not in page
    assert home.client.csrf.encode() in page and b'name="lh-fixture" content="1"' in page


def test_instance_ticket_needs_the_instance_token(home):
    status, _, _ = home.client.call("POST", "/internal/ticket", auth=False, csrf=False, headers={"X-LH-Instance": "wrong"})
    assert status == 403
    status, _, data = home.client.call("POST", "/internal/ticket", auth=False, csrf=False, headers={"X-LH-Instance": "instance-token"})
    assert status == 200 and json.loads(data)["secret"]


# ---------------------------------------------------------------- host, origin, csrf, unauthorized calls

def test_invalid_host_header_is_refused(home):
    for host in ("evil.example", "127.0.0.1", f"127.0.0.1.evil.example:{home.server.port}", "localhost:1"):
        status, _, _ = home.client.call("GET", "/api/state", headers={"Host": host})
        assert status == 421, host
    status, _, _ = home.client.call("GET", "/", headers={"Host": "evil.example"})
    assert status == 421
    status, _, _ = home.client.call("GET", "/api/state", headers={"Host": f"localhost:{home.server.port}"})
    assert status == 200


def test_foreign_origin_and_cross_site_requests_are_refused(home):
    for origin in ("https://evil.example", "http://127.0.0.1:1", "null"):
        status, _, _ = home.client.call("POST", "/api/engine/pause", headers={"Origin": origin})
        assert status == 403, origin
    status, _, _ = home.client.call("GET", "/api/state", headers={"Sec-Fetch-Site": "cross-site"})
    assert status == 403
    status, _, _ = home.client.call("GET", "/api/state", headers={"Origin": f"http://127.0.0.1:{home.server.port}"})
    assert status == 200
    assert not home.app.lifecycle.paused  # the refused pause never ran


def test_every_api_route_needs_the_session_and_the_csrf_token(home):
    api_routes = [(m, t) for m, t, _r, _n, mode in home_server.ROUTES if mode == "api"]
    assert len(api_routes) > 25
    for method, template in api_routes:
        path = template.replace("{id}", "x_1")
        if path == "/api/fixture/control":
            continue
        no_session, _, _ = home.client.call(method, path, auth=False, csrf=False)
        no_csrf, _, _ = home.client.call(method, path, csrf=False)
        wrong_csrf, _, _ = home.client.call(method, path, headers={"X-LH-CSRF": "nope"}, csrf=False)
        assert no_session == 401, (method, path)
        assert no_csrf == 403 and wrong_csrf == 403, (method, path)
    assert not home.app.lifecycle.paused and home.app.job is None


def test_the_gateway_administrator_surface_is_not_reachable(home):
    for path in ("/admin/status", "/admin/unload", "/admin/shutdown", "/v1/chat/completions", "/v1/models"):
        for method in ("GET", "POST"):
            status, _, _ = home.client.call(method, path)
            assert status == 404, (method, path)


def test_json_is_required_for_json_endpoints(home):
    status, _, _ = home.client.call("PUT", "/api/settings", body=b'{"theme":"dark"}', headers={"Content-Type": "text/plain"})
    assert status == 415
    status, _, _ = home.client.call("PUT", "/api/settings", body=b"{not json", headers={"Content-Type": "application/json"})
    assert status == 400


# ---------------------------------------------------------------- headers and the pages themselves

def test_security_headers_and_strict_csp_on_every_response(home):
    for path in ("/", "/app.js", "/styles.css"):
        status, response, _ = home.client.call("GET", path, csrf=False)
        assert status == 200
        assert response.getheader("Content-Security-Policy") == CSP
        assert response.getheader("X-Content-Type-Options") == "nosniff"
        assert response.getheader("Cache-Control") == "no-store" and response.getheader("Referrer-Policy") == "no-referrer"
        assert response.getheader("X-Frame-Options") == "DENY"
    assert "default-src 'none'" in CSP and "script-src 'self'" in CSP and "style-src 'self'" in CSP
    assert "unsafe-inline" not in CSP and "unsafe-eval" not in CSP and "http" not in CSP and "*" not in CSP
    assert "font-src 'none'" in CSP and "frame-ancestors 'none'" in CSP and "form-action 'none'" in CSP


def test_assets_are_self_contained_with_no_inline_code_and_no_remote_resources():
    html = (HOME_SRC / "assets" / "index.html").read_text(encoding="utf-8")
    js = (HOME_SRC / "assets" / "app.js").read_text(encoding="utf-8")
    css = (HOME_SRC / "assets" / "styles.css").read_text(encoding="utf-8")
    assert not re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline script"
    assert re.findall(r'<script[^>]*src="([^"]+)"', html) == ["/app.js"]
    assert re.findall(r'<link[^>]*href="([^"]+)"', html) == ["/styles.css"]
    assert not re.search(r"<style\b", html) and not re.search(r"\sstyle\s*=", html), "inline style"
    assert not re.search(r"\son[a-z]+\s*=", html), "inline event handler"
    assert "javascript:" not in html.lower()
    for name, text in (("index.html", html), ("app.js", js), ("styles.css", css)):
        assert not re.search(r"https?://|//cdn|@import|url\(|@font-face", text), f"remote or external resource in {name}"
    assert not re.search(r"\beval\s*\(|new Function|document\.write|\.innerHTML|\.outerHTML|insertAdjacentHTML", js)
    assert not re.search(r"fetch\(\s*[\"'`]https?:", js) and "XMLHttpRequest" not in js and "WebSocket" not in js
    assert "localStorage" not in js and "sessionStorage" not in js  # nothing about the person lives in the browser
    assert "navigator.onLine" not in js  # real reachability comes from the server-side probe
    assert "analytics" not in (html + js + css).lower() and "gtag" not in (html + js).lower()


def test_primary_markup_has_no_banned_jargon_outside_settings_and_hood():
    html = (HOME_SRC / "assets" / "index.html").read_text(encoding="utf-8")
    html = re.sub(r"<dialog id=\"settings-dialog\".*?</dialog>", "", html, flags=re.DOTALL)
    html = re.sub(r"<details.*?</details>", "", html, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", html)
    banned = r"\b(GGUF|quantization|KV|MTP|port|venv|llama|CUDA|VRAM|tokens?|gateway|admission|vessel|fleet|crew|slot|endpoint|API|GPU)\b"
    assert re.findall(banned, text, flags=re.IGNORECASE) == []


def test_hardware_card_primary_text_has_no_banned_jargon(home):
    banned = re.compile(r"\b(GGUF|quantization|KV|MTP|port|venv|llama|CUDA|VRAM|tokens?|gateway|admission|vessel|fleet|crew|slot|endpoint|API|GPU)\b", re.IGNORECASE)
    for hardware in ("dual_1070", "single_gpu", "cpu_only", "none"):
        home.control.hardware = hardware
        card = home.api("GET", "/api/hardware")[1]
        shown = [card["headline"], *(x["text"] for x in card["lines"]), *(x["message"] for x in card["reasons"])]
        for candidate in (card["primary"], card["alternative"]):
            if candidate:
                shown += [candidate["model_name"], candidate["blurb"], candidate["placement_label"], *candidate["notes"]]
        assert not [t for t in shown if banned.search(t)], (hardware, shown)


# ---------------------------------------------------------------- hardware, settings, cost

def test_hardware_card_matches_the_fixture_tier_and_none_installs_nothing(home):
    expected = {"dual_1070": "full", "single_gpu": "full", "cpu_only": "none", "none": "none"}
    for hardware, tier in expected.items():
        home.control.hardware = hardware
        status, card = home.api("POST", "/api/hardware/recheck")
        assert status == 200 and card["tier"] == tier, hardware
    home.control.hardware = "cpu_only"
    status, refused = home.api("POST", "/api/setup/start", {})
    assert status == 409 and refused["error"] == "not_a_match" and "Nothing was installed" in refused["message"]
    assert not any(home.app.layout.models.iterdir()) and home.app.job is None


def test_settings_are_validated_and_persist(home):
    for bad in ({"kwh_rate": -1}, {"kwh_rate": "free"}, {"kwh_rate": 99}, {"theme": "neon"}, {"idle_minutes": 0},
                {"save_chats": "yes"}, {"unknown": 1}, {"subscription": 5000}):
        status, data = home.api("PUT", "/api/settings", bad)
        assert status == 400 and data["error"] == "invalid_setting", bad
    status, data = home.api("PUT", "/api/settings", {"kwh_rate": 0.25, "theme": "dark", "subscription": 30})
    assert status == 200 and data["settings"]["kwh_rate"] == 0.25 and data["settings"]["theme"] == "dark"
    saved = json.loads(home.app.layout.settings.read_text(encoding="utf-8"))
    assert saved["kwh_rate"] == 0.25 and saved["subscription"] == 30.0
    assert home.api("GET", "/api/settings")[1]["settings"]["kwh_rate"] == 0.25  # survives a reload


def test_cost_is_an_example_until_measured_then_uses_real_readings(home):
    card = home.api("GET", "/api/hardware")[1]["cost"]
    assert card["example"] is True and card["basis"] == "estimated" and card["extra_watts"] == 241.6
    assert card["cents_per_reply"] == pytest.approx(241.6 / 1000 * 15 / 3600 * 0.16 * 100)
    assert "graphics card only" in card["scope_note"] and "Doesn't include what your PC cost" in card["caveat"]
    home.install()
    home.control.token_delay = 0.06  # long enough for the power sampler to see the card working
    sid = home.api("POST", "/api/chats", {})[1]["id"]
    _status, events = home.client.events(f"/api/chats/{sid}/messages", {"text": "hello"})
    usage = next(d for k, d in events if k == "usage")
    assert usage["watts_avg"] == pytest.approx(200.0) and usage["cost_cents"] == pytest.approx(200 / 1000 * 11.2 / 3600 * 0.16 * 100)
    after = home.api("GET", "/api/hardware")[1]["cost"]
    assert after["example"] is False and after["basis"] == "measured" and after["extra_watts"] == pytest.approx(200.0)
    home.api("PUT", "/api/settings", {"kwh_rate": 0.32})
    assert home.api("GET", "/api/hardware")[1]["cost"]["cents_per_reply"] == pytest.approx(2 * after["cents_per_reply"])


# ---------------------------------------------------------------- setup, trust, offline test

def test_setup_downloads_verifies_and_reaches_ready(home):
    assert home.api("GET", "/api/state")[1]["phase"] == "welcome"
    status, _data = home.api("POST", "/api/setup/start", {})
    assert status == 202
    status, events = home.client.events("/api/setup/events", method="GET")
    kinds = [k for k, _ in events]
    assert status == 200 and kinds[-1] == "done" and "progress" in kinds and "step" in kinds
    assert kinds.count("done") == 1  # the download's own "done" does not end setup early
    state = home.api("GET", "/api/state")[1]
    assert state["phase"] == "ready" and state["installed"] and state["model"]["name"] == "Qwen 4"
    assert (home.app.layout.state / "calibration.json").exists()


def test_trust_badge_is_green_amber_or_red_from_real_checks(home):
    assert home.api("GET", "/api/trust")[1]["verdict"] == "private"
    home.control.external_connections = [{"pid": 1, "local": "127.0.0.1:5", "remote": "93.184.216.34:443"}]
    red = home.api("GET", "/api/trust")[1]
    assert red["verdict"] == "attention" and red["external_connections"] == 1
    home.control.external_connections = []
    home.api("POST", "/api/fixture/control", {"download_hold": True})
    assert home.api("POST", "/api/setup/start", {})[0] == 202
    time.sleep(0.3)
    assert home.api("GET", "/api/trust")[1]["verdict"] == "setup"
    assert home.api("GET", "/api/state")[1]["trust"]["verdict"] == "setup"
    home.api("POST", "/api/fixture/control", {"download_hold": False})
    for _ in range(200):
        if home.api("GET", "/api/state")[1]["phase"] == "ready":
            break
        time.sleep(0.05)
    assert home.api("GET", "/api/trust")[1]["verdict"] == "private"
    assert home.api("GET", "/api/trust")[1]["bytes_sent_external"] == 0


def test_offline_probe_and_the_offline_test_pause_downloads(home):
    assert home.api("POST", "/api/trust/probe")[1]["online"] is True
    home.control.online = False
    probe = home.api("POST", "/api/trust/probe")[1]
    assert probe["online"] is False and probe["checked"] == ["1.1.1.1:443", "8.8.8.8:53", "dns"]
    assert probe["listeners_loopback_only"] is True
    assert home.api("POST", "/api/trust/offline-test", {"active": True})[1] == {"offline_test": True}
    status, data = home.api("POST", "/api/setup/start", {})
    assert status == 409 and data["error"] == "offline_test"
    assert home.api("POST", "/api/trust/offline-test", {"active": "yes"})[0] == 400
    home.api("POST", "/api/trust/offline-test", {"active": False})
    assert home.api("POST", "/api/setup/start", {})[0] == 202


def test_fixture_control_is_not_available_outside_fixture_mode(home):
    home.app.s.fixture = None
    assert home.api("POST", "/api/fixture/control", {"online": False})[0] == 404


# ---------------------------------------------------------------- chat, streaming, errors, pause

def start_chat(home):
    home.install()
    return home.api("POST", "/api/chats", {})[1]["id"]


def test_chat_streams_status_tokens_usage_and_done(home):
    chat = start_chat(home)
    status, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "Write a poem about my dog"})
    kinds = [k for k, _ in events]
    assert status == 200 and kinds[-1] == "done" and "usage" in kinds
    assert "".join(d["text"] for k, d in events if k == "token").startswith("Soft paws")
    assert events[-1][1]["finish_reason"] == "stop"
    stored = home.api("GET", f"/api/chats/{chat}")[1]
    assert [m["role"] for m in stored["messages"]] == ["user", "assistant"]


def test_a_sleeping_assistant_says_it_is_waking_before_the_first_word(home):
    chat = start_chat(home)
    home.app.engine.target.unload()
    _status, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "hi"})
    kinds = [k for k, _ in events]
    assert events[0] == ("status", {"phase": "waking", "eta_s": 18}) and kinds.index("token") > 0


@pytest.mark.parametrize("code", sorted(set(ERROR_COPY) - {"busy", "not_installed"}))
def test_every_engine_error_maps_to_plain_copy_a_next_step_and_a_code(home, code):
    chat = start_chat(home)
    home.control.fault = code
    _status, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "hi"})
    kind, data = events[-1]
    assert kind == "error" and data["code"] == code and data["message"] == ERROR_COPY[code]
    assert data["under_the_hood"] == code
    assert data["action"] == {"admission_deferred": "wake", "stop_unconfirmed": "fix", "too_large": "none"}.get(code, "retry")
    assert not any(k == "token" for k, _ in events)


def test_a_second_message_while_one_is_running_is_busy(home):
    chat = start_chat(home)
    home.control.token_delay, home.control.reply = 0.05, "word " * 40
    first = threading.Thread(target=lambda: home.client.events(f"/api/chats/{chat}/messages", {"text": "one"}))
    first.start()
    for _ in range(100):
        if chat in home.app.active_chats:
            break
        time.sleep(0.02)
    _status, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "two"})
    assert events[0][0] == "error" and events[0][1]["code"] == "busy" and events[0][1]["message"] == ERROR_COPY["busy"]
    home.api("POST", f"/api/chats/{chat}/stop")
    first.join(10)


def test_stop_ends_the_reply_and_records_it_as_cancelled(home):
    chat = start_chat(home)
    home.control.token_delay, home.control.reply = 0.05, "word " * 200
    result = {}

    def talk():
        result["events"] = home.client.events(f"/api/chats/{chat}/messages", {"text": "go"})[1]

    thread = threading.Thread(target=talk)
    thread.start()
    for _ in range(100):
        if chat in home.app.active_chats:
            break
        time.sleep(0.02)
    time.sleep(0.3)
    assert home.api("POST", f"/api/chats/{chat}/stop")[0] == 200
    thread.join(15)
    events = result["events"]
    assert events[-1] == ("done", {"message_id": events[-1][1]["message_id"], "finish_reason": "cancelled"})
    assert 0 < sum(1 for k, _ in events if k == "token") < 200
    assert chat not in home.app.active_chats


def test_closing_the_page_mid_reply_cancels_generation(home):
    chat = start_chat(home)
    home.control.token_delay, home.control.reply = 0.03, "word " * 600
    sock = socket.create_connection(("127.0.0.1", home.server.port), timeout=10)
    body = json.dumps({"text": "go"}).encode()
    request = (f"POST /api/chats/{chat}/messages HTTP/1.1\r\nHost: 127.0.0.1:{home.server.port}\r\n"
               f"Cookie: {home.client.cookie}\r\nX-LH-CSRF: {home.client.csrf}\r\nContent-Type: application/json\r\n"
               f"Content-Length: {len(body)}\r\n\r\n").encode() + body
    sock.sendall(request)
    seen = b""
    while b"event: token" not in seen:
        seen += sock.recv(4096)
    sock.close()  # the person closed the tab
    for _ in range(150):
        if chat not in home.app.active_chats and home.world.engine.in_flight == 0:
            break
        time.sleep(0.05)
    assert chat not in home.app.active_chats and home.world.engine.in_flight == 0


def test_pause_frees_the_card_blocks_chat_and_resume_restores_it(home):
    chat = start_chat(home)
    assert home.api("GET", "/api/state")[1]["engine"]["state"] == "ready"
    status, paused = home.api("POST", "/api/engine/pause")
    assert status == 200 and paused == {"paused": True, "vram_before_gb": 9.2, "vram_after_gb": 0.4}
    state = home.api("GET", "/api/state")[1]
    assert state["paused"] is True and state["engine"]["state"] == "paused"
    _s, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "hello?"})
    assert events == [("error", {"code": "admission_deferred", "message": ERROR_COPY["admission_deferred"],
                                 "action": "wake", "under_the_hood": "admission_deferred"})]
    assert home.api("POST", "/api/engine/wake")[0] == 503
    assert home.api("POST", "/api/engine/resume")[1] == {"paused": False}
    assert home.api("POST", "/api/engine/wake")[0] == 202
    _s, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "hello!"})
    assert events[-1][0] == "done"


def test_pause_that_cannot_be_confirmed_offers_a_fix(home):
    start_chat(home)
    home.control.unload_fails = True
    status, data = home.api("POST", "/api/engine/pause")
    assert status == 503 and data["error"] == "stop_unconfirmed" and data["action"] == "fix"
    home.control.unload_fails = False
    assert home.api("POST", "/api/engine/fix")[0] == 200


def test_message_validation(home):
    chat = start_chat(home)
    for bad in ({}, {"text": ""}, {"text": "   "}, {"text": 5}, {"text": "x" * 60_001}, {"text": "hi", "file_ids": "nope"},
                {"text": "hi", "file_ids": ["f_missing"]}):
        assert home.api("POST", f"/api/chats/{chat}/messages", bad)[0] == 400, bad
    assert home.api("POST", "/api/chats/c_unknown/messages", {"text": "hi"})[0] == 404


# ---------------------------------------------------------------- files

def test_files_are_read_locally_and_checked_for_fit(home):
    start_chat(home)
    status, ok = home.client.upload("notes.txt", b"Buy milk. Call the dentist. " * 20)
    assert status == 200 and ok["accepted"] and ok["fits"] == "whole" and ok["type"] == "txt"
    chat = ok["chat_id"]
    status, data = home.client.upload("big.md", ("word " * 140_000).encode(), chat_id=chat)
    assert data["accepted"] and data["fits"] == "parts" and "I'll read it in parts" in data["message"]
    status, data = home.client.upload("huge.txt", ("word " * 4_000_000).encode(), chat_id=chat)
    assert data["accepted"] is False and data["fits"] == "too_big" and "too long" in data["message"]
    status, data = home.client.upload("virus.exe", b"MZ")
    assert status == 415 and data["error"] == "unsupported_type"
    status, data = home.client.upload("fake.pdf", b"not really a pdf")
    assert status == 415
    scan = b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Subtype /Image /Width 10 >> stream\nxxxxxxxx\nendstream endobj\n%%EOF"
    status, data = home.client.upload("scan.pdf", scan, chat_id=chat)
    assert status == 200 and data["accepted"] is False and data["scanned"] is True
    assert data["message"] == "This looks like a scan. I can't read pictures yet."
    status, data = home.client.upload("empty.txt", b"   ", chat_id=chat)
    assert data["accepted"] is False and data["fits"] == "unreadable"


def test_pdf_and_docx_text_is_extracted_and_a_message_can_use_the_file(home):
    import io
    import zipfile

    chat = start_chat(home)
    pdf = (b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Length 80 >> stream\n"
           b"BT /F1 12 Tf (Your balance is 1234 dollars due on March first) Tj ET\nendstream endobj\n%%EOF")
    _status, data = home.client.upload("bill.pdf", pdf, chat_id=chat)
    assert data["accepted"] and data["type"] == "pdf" and data["pages"] == 1
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", "<w:document><w:p><w:r><w:t>Meeting at noon with the landlord about the lease</w:t></w:r></w:p></w:document>")
    _status, doc = home.client.upload("letter.docx", buf.getvalue(), chat_id=chat)
    assert doc["accepted"] and doc["type"] == "docx" and doc["words"] >= 8
    _s, events = home.client.events(f"/api/chats/{chat}/messages", {"text": "Summarize", "file_ids": [data["id"], doc["id"]]})
    assert ("status", {"phase": "reading"}) in events and events[-1][0] == "done"
    assert "short summary of your file" in "".join(d["text"] for k, d in events if k == "token")


def test_oversized_uploads_are_refused_before_reading(home):
    boundary = "----x"
    conn, response = home.client.raw("POST", "/api/files", None, {
        "Cookie": home.client.cookie, "X-LH-CSRF": home.client.csrf, "Content-Length": str(60 * 1024 * 1024),
        "Content-Type": f"multipart/form-data; boundary={boundary}"})
    assert response.status == 413 and json.loads(response.read())["message"] == "That file is over 50 MB."
    conn.close()


def test_deleting_a_chat_deletes_its_private_copies(home):
    start_chat(home)
    _s, data = home.client.upload("notes.txt", b"private words " * 30)
    chat = data["chat_id"]
    folder = home.app.layout.files / chat
    assert folder.is_dir() and any(folder.iterdir())
    assert home.api("DELETE", f"/api/chats/{chat}")[0] == 200
    assert not folder.exists() and home.api("GET", f"/api/chats/{chat}")[0] == 404
    assert home.api("DELETE", f"/api/files/{data['id']}")[0] == 404


def test_removing_one_file_removes_only_its_copy(home):
    start_chat(home)
    _s, one = home.client.upload("a.txt", b"alpha " * 40)
    _s, two = home.client.upload("b.txt", b"bravo " * 40, chat_id=one["chat_id"])
    folder = home.app.layout.files / one["chat_id"]
    assert len(list(folder.iterdir())) == 2
    assert home.api("DELETE", f"/api/files/{one['id']}")[0] == 200
    assert [p.name for p in folder.iterdir()] == [f"{two['id']}.bin"]


# ---------------------------------------------------------------- content-free logs, chat persistence

def test_logs_hold_methods_templates_and_statuses_but_never_content(home):
    chat = start_chat(home)
    secret_text = "ULTRA-SECRET-PROMPT about my medical results"
    home.client.events(f"/api/chats/{chat}/messages", {"text": secret_text})
    home.client.upload("secret-diagnosis.txt", b"classified file body " * 20, chat_id=chat)
    home.api("PUT", "/api/settings", {"kwh_rate": 0.4242})
    home.client.call("GET", f"/launch?secret={SECRET}", auth=False, csrf=False)
    home.api("POST", "/api/dev/reveal-key")
    key = home.app.keys.get_or_create()
    text = log_text(home)
    assert "POST /api/chats/{id}/messages 200" in text and "GET /api/state 200" in text
    for private in (secret_text, "ULTRA-SECRET", "medical", "secret-diagnosis", "classified", chat, home.client.csrf,
                    home.client.cookie.split("=")[1], SECRET, "0.4242", key, "instance-token"):
        assert private not in text, private
    assert not re.search(r"\b[cfm]_[0-9a-f]{8,}", text)  # no chat, file or message ids
    assert "?" not in text  # no query strings


def test_chats_stay_in_memory_unless_the_person_opts_in(home):
    chat = start_chat(home)
    home.client.events(f"/api/chats/{chat}/messages", {"text": "remember nothing"})
    assert not (home.app.layout.chats / f"{chat}.json").exists()
    home.api("PUT", "/api/settings", {"save_chats": True})
    home.client.events(f"/api/chats/{chat}/messages", {"text": "now remember this one"})
    saved = home.app.layout.chats / f"{chat}.json"
    assert saved.exists() and "now remember this one" in saved.read_text(encoding="utf-8")
    home.api("DELETE", f"/api/chats/{chat}")
    assert not saved.exists()


# ---------------------------------------------------------------- developer drawer: a chat-only key

def test_developer_key_is_scoped_masked_and_revocable(home):
    start_chat(home)
    status, info = home.api("GET", "/api/dev")
    assert status == 200 and info["scope"] == "chat only" and info["base_url"].startswith("http://127.0.0.1:")
    assert "•" in info["key_masked"] and info["models"] == ["qwen4-35b-a3b"]
    key = home.api("POST", "/api/dev/reveal-key")[1]["key"]
    assert key.startswith("lh-chat-") and key not in json.dumps(info)
    port = int(info["base_url"].split(":")[2].split("/")[0])
    assert port != home.server.port  # a separate chat-only listener, not the app's own

    def call(method, path, token=key, host=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        headers = {"Host": host or f"127.0.0.1:{port}"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, data

    assert call("GET", "/v1/models")[0] == 200
    assert call("GET", "/v1/models", token=None)[0] == 401 and call("GET", "/v1/models", token="lh-chat-wrong")[0] == 401
    assert call("GET", "/v1/models", host="evil.example")[0] == 421
    for admin in ("/admin/status", "/admin/unload", "/admin/shutdown", "/api/state", "/api/engine/pause"):
        assert call("GET", admin)[0] == 404 and call("POST", admin, body={})[0] == 404, admin
    reply = call("POST", "/v1/chat/completions", body={"model": "x", "messages": [{"role": "user", "content": "hi"}]})
    assert reply[0] == 200 and json.loads(reply[1])["choices"][0]["message"]["content"]
    rotated = home.api("POST", "/api/dev/rotate-key")[1]
    assert call("GET", "/v1/models")[0] == 401  # the old key stopped working at once
    assert rotated["key_masked"] != info["key_masked"]
    assert home.api("POST", "/api/dev/connect-t3")[0] == 409  # nothing else's settings are changed
    assert home.api("POST", "/api/dev/disconnect")[0] == 200
    with pytest.raises(OSError):
        call("GET", "/v1/models")


def test_the_developer_listener_does_not_exist_until_asked_for(home):
    assert home.app.api_proxy is None
    assert home.app.trust.snapshot()["listening"] == "127.0.0.1"


# ---------------------------------------------------------------- uninstall through the app

def test_uninstall_plan_and_removal_leave_nothing_running_or_behind(tmp_path):
    h = Home(tmp_path)
    try:
        h.install()
        status, plan = h.api("GET", "/api/uninstall/plan")
        assert status == 200 and [i["label"] for i in plan["items"]][:3] == [
            "The Long Haul program", "The background helper", "Your downloaded assistant"]
        assert all(i["size_bytes"] > 0 for i in plan["items"]) and plan["documents_dir"].endswith("Long Haul chats")
        assert h.api("POST", "/api/uninstall", {"delete_model": "yes"})[0] == 400
        assert h.api("POST", "/api/uninstall", {"save_chats_to": "relative/path"})[0] == 400
        assert h.api("POST", "/api/uninstall", {"save_chats_to": str(h.root / "chats-out")})[0] == 400  # inside the folder being removed
        status, data = h.api("POST", "/api/uninstall", {"delete_model": True})
        assert status == 202 and "Nothing is left running" in data["message"]
        assert h.server.exit_event.wait(20)
        for _ in range(100):
            if not h.root.exists():
                break
            time.sleep(0.05)
        assert not h.root.exists()
    finally:
        h.stop()


# ---------------------------------------------------------------- the consumer boundary

FORBIDDEN_MODULE_PARTS = ("bridge", "fleet", "azure", "tailnet", "tailscale", "host_contributor", "remote_deploy",
                          "flash_azure", "ssh_access", "paramiko", "t3_provider", "t3_settings", "start_fleet", "contribute")


def imported_modules(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
            names.update(("." * node.level) + (node.module or "") + "." + alias.name for alias in node.names)
    return names


def test_home_sources_import_no_fleet_bridge_azure_or_tailnet_code():
    offenders = []
    for path in sorted(HOME_SRC.glob("*.py")):
        for name in imported_modules(path):
            if any(part in name.lower() for part in FORBIDDEN_MODULE_PARTS):
                offenders.append((path.name, name))
    assert offenders == []


def test_home_never_uses_the_operator_install_flow():
    """provider/lifecycle.py prepares Pi, registers T3 and schedules tasks: consumer onboarding must not call it."""
    for path in sorted(HOME_SRC.glob("*.py")):
        for name in imported_modules(path):
            assert not name.endswith("provider.lifecycle") and not name.endswith("provider.cli"), (path.name, name)
            assert "pi_agent" not in name and "pi_files" not in name and "pi_nacre" not in name, (path.name, name)
    code = "\n".join(p.read_text(encoding="utf-8") for p in HOME_SRC.glob("*.py"))
    assert ".long-haul" not in re.sub(r'"""[\s\S]*?"""|#.*', "", code).replace("never touches ~/.long-haul", "")


def run_python(code: str, extra_path: Path | None = None, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(extra_path or ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, env=env, timeout=120, check=False)


LOADED_CHECK = """
import sys, json
import long_haul.home.launcher, long_haul.home.server, long_haul.home.__main__
import long_haul.provider.config, long_haul.provider.gateway, long_haul.provider.layout, long_haul.provider.backends
import long_haul.discovery.windows
from long_haul.local_launch import worker_launch
assert worker_launch("ministral", "1")[:2] == ("single-cuda", "1")
assert worker_launch("kolibri", None)[:2] == ("cpu", None)
bad = ("bridge", "fleet", "azure", "tailnet", "tailscale", "host_contributor", "remote_deploy", "paramiko",
       "t3_provider", "t3_settings", "provider.lifecycle", "provider.cli", "pi_agent", "pi_files")
# Existing package roots (adapters/, work/) also load Pi and Flash-delivery modules in a full source tree. Home never
# calls them, and the Windows bundle does not ship them: the bundle test below demands this list be empty too.
extra = ("flash", "pi_nacre", "pi_rpc") if len(sys.argv) > 1 and sys.argv[1] == "strict" else ()
print(json.dumps(sorted(m for m in sys.modules if any(b in m.lower() for b in bad + extra))))
"""


def test_running_home_imports_no_operator_modules_at_runtime():
    result = run_python(LOADED_CHECK)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.splitlines()[-1]) == []


POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")


@pytest.mark.skipif(os.name != "nt" or POWERSHELL is None, reason="the bundle script is PowerShell for Windows")
def test_the_windows_bundle_is_a_reproducible_whitelist_without_operator_code(tmp_path):
    script = ROOT / "scripts" / "build-windows-home.ps1"

    def build(name):
        out = tmp_path / name
        done = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-OutDir", str(out)],
                              capture_output=True, text=True, timeout=300, check=False)
        assert done.returncode == 0, done.stdout + done.stderr
        return out

    first, second = build("a"), build("b")
    zip_a, zip_b = next(first.glob("*.zip")), next(second.glob("*.zip"))
    assert zip_a.read_bytes() == zip_b.read_bytes()  # byte-identical: reproducible
    assert (first / "bundle-manifest.json").read_bytes() == (second / "bundle-manifest.json").read_bytes()
    manifest = json.loads((first / "bundle-manifest.json").read_text(encoding="utf-8"))
    paths = [f["path"] for f in manifest["files"]]
    assert paths == sorted(paths) and all(len(f["sha256"]) == 64 for f in manifest["files"])
    lowered = [p.lower() for p in paths]
    for forbidden in ("bridge", "fleet", "tailnet", "azure", "contribute", "host_contributor", "t3_provider", "t3_settings",
                      "provider/lifecycle.py", "provider/cli.py", "pi_agent", "pi_files", "start_fleet", "flash_"):
        assert not [p for p in lowered if forbidden in p], forbidden
    assert any(p.endswith("home/assets/app.js") for p in lowered) and any(p.endswith("home/server.py") for p in lowered)
    # every staged .py is free of operator imports, and the staged tree runs by itself
    staged = first / "LongHaulHome" / "app"
    for path in staged.rglob("*.py"):
        for name in imported_modules(path):
            assert not any(part in name.lower() for part in ("bridge", "azure", "paramiko", "tailscale")), (path.name, name)
    check = run_python(LOADED_CHECK, staged, "strict")
    assert check.returncode == 0, check.stderr
    assert json.loads(check.stdout.splitlines()[-1]) == []
    assert (staged / "long_haul" / "__init__.py").read_text(encoding="utf-8").count("import") == 0
