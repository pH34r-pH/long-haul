"""Long Haul Home in a real browser (Playwright, Chromium), against ``python -m long_haul.home --fixture``.

Every test runs its own throwaway fixture server (scripted hardware, engine, download and offline probe: no GPU,
no network, no ``~/.long-haul``). Every request the page makes is recorded, and anything that would leave
127.0.0.1 is blocked *and* fails the test (AC-06).
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

pytest.importorskip("playwright.sync_api", reason="Playwright for Python is not installed")
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
BANNED = re.compile(r"\b(GGUF|quantization|KV|MTP|port|venv|llama|CUDA|VRAM|tokens?|gateway|admission|vessel|fleet|crew|slot|endpoint|API|GPU)\b", re.I)
EXTERNAL = re.compile(r"^(https?|wss?|ftp)://(?!127\.0\.0\.1[:/])")
SECONDS = 1000


def _axe_source() -> str | None:
    candidates = [os.environ.get("LONG_HAUL_AXE_JS", ""), str(ROOT / "node_modules" / "axe-core" / "axe.min.js"),
                  str(Path(__file__).parent / "axe.min.js")]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate).read_text(encoding="utf-8")
    return None


AXE = _axe_source()


# ---------------------------------------------------------------- the fixture server

class FixtureServer:
    def __init__(self, tmp_path: Path, hardware: str = "dual_1070", *extra: str):
        self.root = tmp_path / "home-data"
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "long_haul.home", "--fixture", "--fixture-hardware", hardware, "--root", str(self.root),
             "--print-url", "--no-browser", *extra],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, cwd=str(tmp_path))
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self.url = self._wait_for_url()

    def _pump(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self.lines.put(line.rstrip())

    def _wait_for_url(self) -> str:
        seen: list[str] = []
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                line = self.lines.get(timeout=0.5)
            except queue.Empty:
                if self.proc.poll() is not None:
                    break
                continue
            seen.append(line)
            if line.startswith("LONG_HAUL_HOME_URL="):
                return line.split("=", 1)[1]
        raise RuntimeError("fixture server did not start:\n" + "\n".join(seen))

    @property
    def origin(self) -> str:
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()


@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(headless=True)
        yield b
        b.close()


class Ui:
    def __init__(self, browser, tmp_path, hardware="dual_1070", server_args=(), **context_args):
        self.server = FixtureServer(tmp_path, hardware, *server_args)
        self.context = browser.new_context(viewport={"width": 1100, "height": 900}, **context_args)
        self.requests: list[str] = []
        self.blocked: list[str] = []
        self.context.on("request", lambda r: self.requests.append(r.url))
        self.context.route(EXTERNAL, self._block)
        self.page: Page = self.context.new_page()
        self.page.set_default_timeout(15 * SECONDS)
        self.errors: list[str] = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))

    def _block(self, route) -> None:
        self.blocked.append(route.request.url)
        route.abort()

    def open(self) -> Page:
        self.page.goto(self.server.url)
        expect(self.page.locator("#s0")).to_be_visible()
        return self.page

    def control(self, **changes) -> None:
        self.page.evaluate(
            """async (c) => { const csrf = document.querySelector('meta[name="lh-csrf"]').content;
               const r = await fetch('/api/fixture/control', {method: 'POST', credentials: 'same-origin',
                 headers: {'X-LH-CSRF': csrf, 'Content-Type': 'application/json'}, body: JSON.stringify(c)});
               if (!r.ok) throw new Error('fixture control failed ' + r.status); }""", changes)

    def onboard(self, start_chat: bool = True) -> None:
        p = self.page
        p.click("#check-pc")
        p.click("#continue-cost")
        p.click("#set-up")
        expect(p.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
        if start_chat:
            p.click("#start-chatting")
            expect(p.locator("#chat")).to_be_visible()

    def say(self, text: str) -> None:
        self.page.fill("#composer-input", text)
        self.page.click("#send-btn")

    def check_network(self) -> None:
        origin = self.server.origin
        outside = [u for u in self.requests if urlsplit(u).scheme in ("http", "https", "ws", "wss") and not u.startswith(origin + "/")]
        assert outside == [] and self.blocked == [], f"requests left 127.0.0.1: {outside + self.blocked}"
        assert self.errors == [], f"page errors: {self.errors}"
        assert any(u.endswith("/app.js") for u in self.requests) and any("/api/state" in u for u in self.requests)

    def close(self) -> None:
        self.context.close()
        self.server.stop()


@pytest.fixture
def ui(browser, tmp_path):
    made: list[Ui] = []

    def make(hardware="dual_1070", server_args=(), **context_args) -> Ui:
        folder = tmp_path / f"u{len(made)}"
        folder.mkdir(parents=True, exist_ok=True)
        item = Ui(browser, folder, hardware, server_args, **context_args)
        made.append(item)
        return item

    yield make
    failures = []
    for item in made:
        try:
            item.check_network()
        except AssertionError as error:  # reported after cleanup so one bad test does not leak a server
            failures.append(str(error))
        item.close()
    assert not failures, failures


def shown(page: Page) -> str:
    """Everything the person can currently read (closed 'Under the hood' sections and closed dialogs are not rendered)."""
    return page.evaluate("document.body.innerText")


# ---------------------------------------------------------------- onboarding to first reply (AC-02, 04, 05, 06)

def test_onboarding_to_the_first_reply_and_nothing_leaves_this_pc(ui):
    h = ui()
    page = h.open()
    expect(page.locator("#s0 .primary")).to_have_count(1)  # one primary button
    expect(page.locator("#check-pc")).to_have_text("Check my PC")
    start = time.monotonic()
    page.click("#check-pc")  # click 1
    expect(page.locator("#pc-result")).to_be_visible()
    expect(page.locator("#pc-headline")).to_contain_text("Qwen 4")
    expect(page.locator("#pc-lines li").first).to_contain_text("NVIDIA GeForce GTX 1070 · 8 GB graphics memory")
    expect(page.locator("#pc-lines li .mark").first).to_have_text("✓")
    page.click("#continue-cost")  # click 2: the cost card
    expect(page.locator("#s2")).to_be_visible()
    assert time.monotonic() - start < 60
    expect(page.locator("#rec-title")).to_have_text("Recommended: Qwen 4 (35B)")
    expect(page.locator("#cost-example")).to_be_visible()
    expect(page.locator("#cmp-caveat")).to_contain_text("Doesn't include what your PC cost")
    expect(page.locator("#cmp-plan")).to_have_text("$20.00 a month")
    expect(page.locator("#cmp-nonstop")).to_contain_text("Even running nonstop all month")
    page.click("#set-up")
    expect(page.locator("#s3")).to_be_visible()
    expect(page.locator("#s3 .lead")).to_have_text("You can close this window. We'll finish in the background.")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    expect(page.locator("#s4-title")).to_have_text("Your assistant is ready.")
    page.click("#start-chatting")
    expect(page.locator("#empty h2")).to_have_text("What would you like help with?")
    h.control(token_delay=0.03)
    h.say("Write a 3-line poem about my dog.")
    expect(page.locator("#messages .msg.assistant .body")).to_contain_text("Soft paws by the door", timeout=20 * SECONDS)
    expect(page.locator("#messages .msg.assistant .foot")).to_contain_text(re.compile(r"Used (about|less than) .*¢ of electricity · \d+ s"), timeout=20 * SECONDS)
    expect(page.locator("#send-btn")).to_be_enabled()
    assert (h.server.root / "models").is_dir()


def test_cost_matches_the_formula_edits_live_and_persists_after_reload(ui):
    h = ui()
    page = h.open()
    page.click("#check-pc")
    page.click("#continue-cost")
    watts, seconds = 241.6, 15.0  # estimated from the fixture card's power limit; 15 s is the typical reply

    def cents(rate):
        return watts / 1000 * seconds / 3600 * rate * 100

    def shown_cents(sel):
        return float(page.locator(sel).get_attribute("data-cents"))

    assert shown_cents("#cost-reply") == pytest.approx(cents(0.16), abs=0.001)
    assert shown_cents("#cost-100") == pytest.approx(cents(0.16) * 100, abs=0.001)
    expect(page.locator("#cost-reply")).to_have_text(re.compile(r"^0\.016¢$"))
    page.fill("#rate-input", "0.32")  # recalculates immediately, no button
    assert shown_cents("#cost-reply") == pytest.approx(cents(0.32), abs=0.001)
    expect(page.locator("#cost-month")).to_have_text("$2.32")
    expect(page.locator("#cmp-local")).to_have_text("about $2.32 a month at 1 hour a day")
    page.fill("#rate-input", "")
    expect(page.locator("#cost-reply")).to_have_text("unknown")
    page.fill("#rate-input", "0.32")
    page.wait_for_timeout(700)  # the save is debounced
    page.reload()
    page.click("#check-pc")
    page.click("#continue-cost")
    expect(page.locator("#rate-input")).to_have_value("0.32")
    assert shown_cents("#cost-reply") == pytest.approx(cents(0.32), abs=0.001)
    text = page.locator("#cost-scope").inner_text()
    assert "graphics card only" in text.lower() and "Estimated" in text
    page.locator("#s2 details.hood summary").click()
    expect(page.locator("#cost-hood")).to_contain_text("estimated")


@pytest.mark.parametrize("hardware, tier_text, can_continue", [
    ("dual_1070", "Qwen 4", True),
    ("single_gpu", "Qwen 4", True),
    ("cpu_only", "isn't a match yet", False),
    ("none", "isn't a match yet", False),
])
def test_hardware_card_matches_each_fixture_and_none_installs_nothing(ui, hardware, tier_text, can_continue):
    h = ui(hardware)
    page = h.open()
    page.click("#check-pc")
    expect(page.locator("#pc-headline")).to_contain_text(tier_text)
    if can_continue:
        expect(page.locator("#continue-cost")).to_be_visible()
        expect(page.locator("#recheck-pc")).to_be_hidden()
        if hardware == "single_gpu":
            expect(page.locator("#pc-lines li").first).to_contain_text("RTX 3080 · 10 GB graphics memory")
            expect(page.locator("#pc-note")).to_contain_text("short pause the first time")
            page.click("#continue-cost")
            expect(page.locator("#rec-experimental")).to_have_text(
                "Experimental on your PC: we haven't measured this on a PC like yours yet.")
    else:
        expect(page.locator("#continue-cost")).to_be_hidden()
        expect(page.locator("#pc-none")).to_contain_text("Nothing was installed")
        expect(page.locator("#pc-reasons li").first).to_be_visible()
        page.click("#recheck-pc")  # check again works and stays honest
        expect(page.locator("#pc-headline")).to_contain_text("isn't a match yet")
        assert not any((h.server.root / "models").iterdir())
        assert "set it up" not in shown(page).lower()


def test_choosing_the_smaller_assistant_changes_what_is_installed(ui):
    h = ui()
    page = h.open()
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#choose-smaller")
    expect(page.locator("#rec-title")).to_have_text("Smaller option: Qwen 3.5 (9B)")
    expect(page.locator("#choose-smaller")).to_have_text("Choose the recommended assistant")
    page.click("#set-up")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    assert (h.server.root / "models" / "qwen3.5-9b" / "install.json").exists()
    assert not (h.server.root / "models" / "qwen4-35b-a3b" / "install.json").exists()


# ---------------------------------------------------------------- AC-01: no jargon on primary screens

def test_no_banned_jargon_on_any_primary_screen(ui):
    h = ui()
    page = h.open()
    seen = {}

    def check(name):
        text = shown(page)
        seen[name] = text
        assert BANNED.findall(text) == [], (name, BANNED.findall(text), text)

    check("s0")
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    check("s1")
    page.click("#continue-cost")
    expect(page.locator("#s2")).to_be_visible()
    check("s2")
    h.control(download_delay=0.05)  # keep S3 on screen long enough to read
    page.click("#set-up")
    expect(page.locator("#s3")).to_be_visible()
    page.click("#tour-btn")
    check("s3")
    expect(page.locator("#s4")).to_be_visible(timeout=60 * SECONDS)
    check("s4")
    page.click("#start-chatting")
    check("chat")
    page.click(".starter[data-starter='explain']")
    check("chat+starter")
    h.say("hello")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    check("chat+reply")
    page.click("#trust-badge")
    expect(page.locator("#proof-dialog")).to_be_visible()
    check("proof")
    page.keyboard.press("Escape")
    page.click("#try-offline-2")
    expect(page.locator("#offline-dialog")).to_be_visible()
    check("offline")
    page.keyboard.press("Escape")
    assert "Local" in seen["s0"] and "Works Offline" in seen["s0"] and "API" not in seen["chat"]


def test_under_the_hood_is_collapsed_and_holds_the_technical_details(ui):
    h = ui()
    page = h.open()
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    hood = page.locator("#pc-result details.hood")
    assert hood.evaluate("d => d.open") is False
    expect(page.locator("#pc-hood")).to_be_empty()  # not even in the page until someone opens it
    hood.locator("summary").click()
    expect(page.locator("#pc-hood")).to_contain_text("resident-mtp2")
    expect(page.locator("#pc-hood")).to_contain_text("551.23")


# ---------------------------------------------------------------- AC-08: the live trust badge

def test_trust_badge_is_green_amber_or_red_from_live_checks_with_a_working_see_why(ui):
    h = ui()
    page = h.open()
    badge = page.locator("#trust-badge")
    expect(badge).to_have_text("100% Local · Works Offline")
    expect(badge).to_have_attribute("data-verdict", "private")
    expect(page.locator("#trust-why")).to_be_hidden()
    # red: an outside connection appears
    h.control(external_connections=[{"pid": 4242, "local": "127.0.0.1:5000", "remote": "93.184.216.34:443"}])
    expect(badge).to_have_attribute("data-verdict", "attention", timeout=8 * SECONDS)
    expect(badge).to_have_text("Check needed")
    page.click("#trust-why")
    expect(page.locator("#proof-dialog")).to_be_visible()
    expect(page.locator("#proof-ext")).to_have_text("1")
    expect(page.locator("#proof-verdict")).to_contain_text("Check needed")
    page.click("#proof-dialog button[value=close]")
    expect(page.locator("#proof-dialog")).to_be_hidden()
    h.control(external_connections=[])
    expect(badge).to_have_attribute("data-verdict", "private", timeout=8 * SECONDS)
    # amber: a download is running
    h.control(download_hold=True)
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    expect(badge).to_have_attribute("data-verdict", "setup", timeout=8 * SECONDS)
    expect(badge).to_have_text("Setting up: downloading your assistant")
    h.control(download_hold=False)
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    expect(badge).to_have_attribute("data-verdict", "private", timeout=8 * SECONDS)


def test_proof_panel_states_what_was_checked(ui):
    h = ui()
    page = h.open()
    page.click("#trust-badge")
    expect(page.locator("#proof-verdict")).to_contain_text("Your assistant only talks to this PC")
    expect(page.locator("#proof-ext")).to_have_text("0")
    expect(page.locator("#proof-bytes")).to_have_text("0 bytes")
    expect(page.locator("#proof-listening")).to_contain_text("127.0.0.1")
    page.locator("#proof-dialog summary").click()
    expect(page.locator("#proof-raw")).to_contain_text('"external_connections": 0')


# ---------------------------------------------------------------- AC-07 / AC-09: offline

def test_everything_works_with_the_internet_off(ui):
    """Playwright's ``set_offline`` also cuts loopback in Chromium, so "internet off" is modelled the way the person
    experiences it: every request that is not to 127.0.0.1 fails (the fixture context aborts them) and the scripted
    online-probe says offline. Reloading and chatting must still work, with nothing even *trying* to go outside."""
    h = ui()
    page = h.open()
    h.onboard()
    h.control(online=False)
    page.reload()
    expect(page.locator("#chat")).to_be_visible()
    expect(page.locator("#trust-badge")).to_have_text("100% Local · Works Offline")
    h.say("Write a 3-line poem about my dog.")
    expect(page.locator("#messages .msg.assistant .body")).to_contain_text("Soft paws", timeout=20 * SECONDS)
    assert h.blocked == []  # the page never tried to reach the internet


def test_offline_trust_test_waits_for_the_internet_to_go_off_then_proves_it(ui):
    h = ui()
    page = h.open()
    h.onboard()
    h.control(token_delay=0.01)
    page.click("#try-offline-2")
    expect(page.locator("#offline-dialog")).to_be_visible()
    expect(page.locator("#off-step1")).to_be_visible()
    expect(page.locator("#off-step1 .strong")).to_have_text("Turn on Airplane Mode (or unplug your network). We'll notice.")
    expect(page.locator("#open-wifi")).to_have_attribute("href", "ms-settings:network-airplanemode")
    expect(page.locator("#off-step1 .fine").first).to_contain_text("turn off Wi-Fi or unplug the cable")
    page.wait_for_timeout(4500)  # still online: the dialog stays on step one
    expect(page.locator("#off-step1")).to_be_visible()
    expect(page.locator("#off-step2")).to_be_hidden()
    h.control(online=False)
    expect(page.locator("#off-step2")).to_be_visible(timeout=10 * SECONDS)
    expect(page.locator("#off-step2 .strong").first).to_have_text("✓ Internet is off")
    expect(page.locator("#off-answer")).to_contain_text("Soft paws by the door", timeout=20 * SECONDS)
    expect(page.locator("#off-success")).to_have_text("✓ It answered with the internet off. Nothing needed to leave your PC.")
    expect(page.locator("#off-back")).to_have_text("You can turn the internet back on.")
    page.fill("#off-prompt", "Say hello please")
    page.click("#off-send")
    expect(page.locator("#off-answer")).to_contain_text("Hello! I'm running on this PC", timeout=20 * SECONDS)
    page.click("#off-close")
    expect(page.locator("#offline-dialog")).to_be_hidden()
    page.wait_for_function(
        """() => fetch('/api/state', {headers: {'X-LH-CSRF': document.querySelector('meta[name=lh-csrf]').content}})
                 .then(r => r.json()).then(s => s.offline_test === false)""", timeout=8 * SECONDS)  # downloads are allowed again


def test_offline_test_can_be_skipped(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.click("#try-offline-2")
    page.click("#off-skip")
    expect(page.locator("#off-skip-note")).to_have_text(
        "Use the connection check instead: the badge at the top shows it any time.")
    expect(page.locator("#off-step1")).to_be_hidden()
    page.click("#off-close")
    expect(page.locator("#offline-dialog")).to_be_hidden()


def test_ready_screen_offers_the_offline_test(ui):
    h = ui()
    page = h.open()
    h.onboard(start_chat=False)
    page.click("#try-offline")
    expect(page.locator("#offline-dialog")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#offline-dialog")).to_be_hidden()


# ---------------------------------------------------------------- setup: progress, cancel, failure, recovery

def test_download_shows_honest_progress_can_pause_and_pick_up_where_it_left_off(ui):
    h = ui()
    page = h.open()
    h.control(download_delay=0.02)
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    expect(page.locator("#s3")).to_be_visible()
    expect(page.locator("#setup-step")).to_have_text("Downloading your assistant")
    expect(page.locator("#setup-detail")).to_contain_text(" of ", timeout=10 * SECONDS)
    page.click("#cancel-setup")
    expect(page.locator("#resume-setup")).to_be_visible()
    expect(page.locator("#setup-step")).to_have_text("Paused. Your progress is saved.")
    h.control(download_delay=0.0)
    page.click("#resume-setup")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    assert not list((h.server.root / "staging").glob("*.part"))  # nothing half-finished left behind


def test_download_recovers_from_a_dropped_connection(ui):
    h = ui()
    page = h.open()
    h.control(download_fail_after=300_000)  # one scripted drop per file, then the network recovers
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    expect(page.locator("#s4")).to_be_visible(timeout=60 * SECONDS)


def test_a_corrupt_download_is_explained_and_can_be_retried(ui):
    h = ui()
    page = h.open()
    h.control(download_corrupt=True)
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    expect(page.locator("#setup-error")).to_contain_text("didn't pass its safety check", timeout=30 * SECONDS)
    expect(page.locator("#setup-hood")).to_be_visible()
    page.locator("#setup-hood summary").click()
    expect(page.locator("#setup-code")).to_have_text("Code: corrupt")
    h.control(download_corrupt=False)
    page.click("#resume-setup")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)


def test_reloading_during_setup_comes_back_to_the_progress_screen(ui):
    h = ui()
    page = h.open()
    h.control(download_hold=True)
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    expect(page.locator("#s3")).to_be_visible()
    page.reload()
    expect(page.locator("#s3")).to_be_visible()
    h.control(download_hold=False)
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    page.reload()
    expect(page.locator("#chat")).to_be_visible()  # installed: straight to the chat next time


def test_quick_tour_is_a_non_clickable_preview(ui):
    h = ui()
    page = h.open()
    h.control(download_hold=True)
    page.click("#check-pc")
    page.click("#continue-cost")
    page.click("#set-up")
    page.click("#tour-btn")
    expect(page.locator("#tour")).to_be_visible()
    expect(page.locator("#tour")).to_contain_text("Summarize a document")
    expect(page.locator("#tour button")).to_have_count(0)
    expect(page.locator("#tour-cost")).to_contain_text("per 100 messages")
    h.control(download_hold=False)


# ---------------------------------------------------------------- chat: waking, stopping, errors, pause

def test_starter_workflows_are_everyday_and_private(ui):
    h = ui()
    page = h.open()
    h.onboard()
    names = page.locator(".starter strong").all_inner_texts()
    assert names == ["Summarize a document", "Draft a tricky email", "Explain a medical or financial PDF",
                     "Organize my notes", "Brainstorm privately"]
    page.click(".starter[data-starter='email']")
    expect(page.locator("#composer-input")).to_have_attribute("placeholder", "Who's it to and what happened?")
    page.click(".starter[data-starter='explain']")
    expect(page.locator("#composer-input")).to_have_value(re.compile(r"quote the exact line"))
    expect(page.locator("#starter-footer")).to_have_text("I can explain, but I'm not your doctor or accountant. Double-check numbers.")
    expect(page.locator("#file-note")).to_contain_text("Drop the file here")
    expect(page.locator(".caveat")).to_have_text("Your assistant can make mistakes. Check important facts and numbers.")
    page.click(".starter[data-starter='brainstorm']")
    expect(page.locator("#file-note")).to_have_text("Nothing is saved to anyone's server.")


def test_waking_message_appears_before_the_first_word_and_stop_works(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.click("#pause-toggle")  # pausing unloads the assistant
    expect(page.locator("#pause-toggle")).to_have_attribute("aria-checked", "true")
    page.click("#pause-toggle")
    expect(page.locator("#pause-toggle")).to_have_attribute("aria-checked", "false")
    h.control(wake_seconds=2.0, token_delay=0.1, reply="word " * 120)
    h.say("hello")
    expect(page.locator("#status-line")).to_have_text("Waking up your assistant (about 20 seconds the first time).")
    expect(page.locator("#messages .msg.assistant .body")).to_have_text("", timeout=1 * SECONDS)  # nothing written yet
    expect(page.locator("#status-line")).to_have_text("Writing…", timeout=15 * SECONDS)
    expect(page.locator("#stop-btn")).to_be_visible()
    page.wait_for_timeout(600)
    page.click("#stop-btn")
    expect(page.locator("#send-btn")).to_be_enabled(timeout=15 * SECONDS)  # the composer is usable again
    expect(page.locator("#stop-btn")).to_be_hidden()
    expect(page.locator("#messages .msg.assistant .aside")).to_have_text("Stopped.")
    body = page.locator("#messages .msg.assistant .body").inner_text()
    assert 0 < len(body.split()) < 120
    h.control(token_delay=0.01, reply="Second answer arrives fine.")
    h.say("again")
    expect(page.locator("#messages .msg.assistant").last).to_contain_text("Second answer arrives fine.", timeout=15 * SECONDS)


def test_pause_frees_the_card_shows_before_and_after_and_blocks_sending(ui):
    h = ui()
    page = h.open()
    expect(page.locator("#pause-wrap")).to_be_hidden()  # nothing to pause before setup
    h.onboard()
    toggle = page.locator("#pause-toggle")
    expect(toggle).to_have_attribute("role", "switch")
    expect(page.locator("#pause-wrap .switch-label")).to_have_text("Free my graphics card")
    expect(page.locator("#pause-sub")).to_have_text("Active")
    page.click("#pause-toggle")
    expect(toggle).to_have_attribute("aria-checked", "true")
    expect(page.locator("#pause-sub")).to_contain_text("Paused — your games and apps have your graphics card")
    expect(page.locator("#pause-sub")).to_contain_text("Graphics memory in use: 9.2 GB → 0.4 GB.")
    page.fill("#composer-input", "are you there?")
    page.click("#send-btn")
    expect(page.locator("#paused-note")).to_contain_text("Paused so your graphics card is free.")
    expect(page.locator("#messages .msg")).to_have_count(0)  # nothing was sent anywhere
    expect(page.locator("#composer-input")).to_have_value("are you there?")
    page.click("#pause-toggle")
    expect(toggle).to_have_attribute("aria-checked", "false")
    expect(page.locator("#paused-note")).to_be_hidden()
    page.click("#send-btn")
    expect(page.locator("#messages .msg.assistant .body")).to_contain_text("Hello!", timeout=20 * SECONDS)


def test_wake_it_up_button_resumes_from_the_paused_note(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.click("#pause-toggle")
    expect(page.locator("#paused-note")).to_be_visible()
    page.click("#wake-btn")
    expect(page.locator("#paused-note")).to_be_hidden()
    expect(page.locator("#pause-toggle")).to_have_attribute("aria-checked", "false")
    expect(page.locator("#status-line")).to_contain_text("Waking up your assistant")


ERRORS = [
    ("slot_busy", "Another Long Haul task is using your graphics card. Try again in a minute.", "Try again"),
    ("backend_failed", "Your assistant couldn't start.", "Try again"),
    ("stop_unconfirmed", "Couldn't free your graphics card.", "Fix it"),
    ("too_large", "That's too long for one message. Try a shorter section.", None),
    ("backend_connection", "Lost the connection to your assistant. Try again.", "Try again"),
    ("startup_cancelled", "The assistant was stopped before it finished starting.", "Try again"),
    ("admission_deferred", "Paused so your graphics card is free. Wake it up when you're ready.", "Wake it up"),
]


@pytest.mark.parametrize("code, copy, button", ERRORS)
def test_every_error_has_plain_words_a_next_step_and_a_code_under_the_hood(ui, code, copy, button):
    h = ui()
    page = h.open()
    h.onboard()
    h.control(fault=code)
    h.say("hello")
    expect(page.locator("#error-box")).to_be_visible()
    expect(page.locator("#error-text")).to_have_text(copy)
    if button:
        expect(page.locator("#error-action")).to_have_text(button)
    else:
        expect(page.locator("#error-action")).to_be_hidden()
    assert BANNED.findall(page.locator("#error-box").inner_text()) == []
    expect(page.locator("#composer-input")).to_have_value("hello")  # nothing was lost
    page.locator("#error-box summary").click()
    expect(page.locator("#error-code")).to_have_text(f"Code: {code}")
    if button == "Try again":
        h.control(fault=None)
        page.click("#error-action")
        expect(page.locator("#messages .msg.assistant .body")).to_contain_text("Hello!", timeout=20 * SECONDS)
        expect(page.locator("#error-box")).to_be_hidden()
    if button == "Wake it up":
        h.control(fault=None)
        page.click("#error-action")
        expect(page.locator("#error-box")).to_be_hidden()


def test_new_chat_and_delete_this_chat_clear_the_conversation(ui):
    h = ui()
    page = h.open()
    h.onboard()
    expect(page.locator("#delete-chat")).to_be_hidden()
    h.say("hello")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    expect(page.locator("#delete-chat")).to_be_visible()
    page.click("#delete-chat")
    expect(page.locator("#messages .msg")).to_have_count(0)
    expect(page.locator("#empty")).to_be_visible()
    h.say("one more")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    page.click("#new-chat")
    expect(page.locator("#messages .msg")).to_have_count(0)


# ---------------------------------------------------------------- files (AC-13)

def upload(page: Page, name: str, data: bytes) -> None:
    page.set_input_files("#file-input", files=[{"name": name, "mimeType": "application/octet-stream", "buffer": data}])


SCANNED_PDF = (b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Subtype /Image /Width 10 >> stream\n"
               b"xxxxxxxx\nendstream endobj\n%%EOF")
TEXT_PDF = (b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Length 80 >> stream\n"
            b"BT /F1 12 Tf (Your balance is 1234 dollars due on March first) Tj ET\nendstream endobj\n%%EOF")


def test_files_are_accepted_checked_and_removed(ui):
    h = ui()
    page = h.open()
    h.onboard()
    for name, data in (("notes.txt", b"Buy milk. Call the dentist. " * 30), ("table.csv", b"a,b\n1,2\n" * 30),
                       ("readme.md", b"# Title\n\nSome words here. " * 30), ("bill.pdf", TEXT_PDF)):
        upload(page, name, data)
        expect(page.locator("#attachments .chip").last).to_contain_text(name)
    expect(page.locator("#attachments .chip")).to_have_count(4)
    expect(page.locator("#file-note")).to_have_text("This fits. I'll read all of it.")
    expect(page.locator("#attachments .chip .fits").first).to_have_text("Fits: I'll read all of it")
    page.click("#attachments .chip:first-child button")
    expect(page.locator("#attachments .chip")).to_have_count(3)
    # a long document is read in parts and says so
    upload(page, "long.md", ("word " * 140_000).encode())
    expect(page.locator("#file-note")).to_contain_text("I'll read it in parts")
    expect(page.locator("#attachments .chip").last).to_contain_text("Long: I'll read it in parts")
    # ...and the question can use it
    page.fill("#composer-input", "Summarize")
    page.click("#send-btn")
    expect(page.locator("#status-line")).to_have_text(re.compile(r"Reading your file\. It stays on this PC\.|Writing…|Thinking…"),
                                                      timeout=10 * SECONDS)
    expect(page.locator("#messages .msg.assistant .body")).to_contain_text("short summary of your file", timeout=20 * SECONDS)
    expect(page.locator("#messages .msg.user .aside")).to_contain_text("Attached:")
    expect(page.locator("#attachments .chip")).to_have_count(0)


def test_scanned_pdfs_unreadable_files_and_wrong_types_get_plain_answers(ui):
    h = ui()
    page = h.open()
    h.onboard()
    upload(page, "scan.pdf", SCANNED_PDF)
    expect(page.locator("#file-note")).to_contain_text("This looks like a scan. I can't read pictures yet.")
    upload(page, "blank.txt", b"    ")
    expect(page.locator("#file-note")).to_have_text("I couldn't read any text in this file.")
    upload(page, "program.exe", b"MZ")
    expect(page.locator("#file-note")).to_have_text("I can read PDF, Word, text, Markdown and CSV files.")
    upload(page, "huge.txt", ("word " * 4_000_000).encode())
    expect(page.locator("#file-note")).to_contain_text("too long for me to read, even in parts")
    big = h.server.root.parent / "big.pdf"
    big.write_bytes(b"%PDF-1.4\n" + b"0" * (51 * 1024 * 1024))
    page.set_input_files("#file-input", files=str(big))  # too large for an in-memory upload helper, so from disk
    expect(page.locator("#file-note")).to_have_text("That file is over 50 MB. Try a smaller one.")
    expect(page.locator("#attachments .chip")).to_have_count(0)


def test_dropping_a_file_onto_the_chat_adds_it(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.evaluate(
        """() => {
          const dt = new DataTransfer();
          dt.items.add(new File(['Dropped notes about the move. '.repeat(30)], 'dropped.txt', {type: 'text/plain'}));
          const zone = document.getElementById('chat');
          zone.dispatchEvent(new DragEvent('dragenter', {dataTransfer: dt, bubbles: true, cancelable: true}));
          zone.dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true}));
        }""")
    expect(page.locator("#attachments .chip")).to_contain_text("dropped.txt")
    expect(page.locator("#drop-hint")).to_contain_text("A copy is kept in Long Haul's private folder until you delete this chat.")


def test_deleting_a_chat_removes_its_private_file_copies(ui):
    h = ui()
    page = h.open()
    h.onboard()
    upload(page, "private.txt", b"my private words " * 40)
    expect(page.locator("#attachments .chip")).to_have_count(1)
    folders = [p for p in (h.server.root / "files").iterdir() if p.is_dir()]
    assert len(folders) == 1 and any(folders[0].iterdir())
    page.click("#delete-chat")
    expect(page.locator("#attachments .chip")).to_have_count(0)
    page.wait_for_function("true")
    for _ in range(40):
        if not folders[0].exists():
            break
        time.sleep(0.1)
    assert not folders[0].exists()


def test_file_button_works_from_the_keyboard(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.focus("#file-label")
    with page.expect_file_chooser() as chooser:
        page.keyboard.press("Enter")
    assert chooser.value is not None


# ---------------------------------------------------------------- settings, developer drawer, uninstall (AC-14, AC-15)

def test_settings_save_immediately_and_survive_a_reload(ui):
    h = ui()
    page = h.open()
    page.click("#settings-btn")
    expect(page.locator("#settings-dialog")).to_be_visible()
    page.select_option("#set-theme", "dark")
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.fill("#set-plan", "35")
    page.locator("#set-plan").blur()
    page.fill("#set-idle", "10")
    page.locator("#set-idle").blur()
    page.fill("#set-rate", "0.5")
    page.locator("#set-rate").blur()
    page.check("#set-save")
    page.fill("#set-rate", "99")  # out of range: put back, not saved
    page.locator("#set-rate").blur()
    expect(page.locator("#set-rate")).to_have_value("0.5")
    page.click("#settings-close")
    page.wait_for_timeout(300)
    page.reload()
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.click("#settings-btn")
    expect(page.locator("#set-plan")).to_have_value("35")
    expect(page.locator("#set-idle")).to_have_value("10")
    expect(page.locator("#set-rate")).to_have_value("0.5")
    expect(page.locator("#set-save")).to_be_checked()
    assert "Off by default" in page.locator("#settings-dialog").inner_text()
    expect(page.locator("#settings-dialog")).to_contain_text("can't phone home")
    expect(page.locator("#settings-dialog")).to_contain_text("Your assistant can make mistakes. Check important facts and numbers.")


def test_theme_button_cycles_system_light_dark(ui):
    h = ui()
    page = h.open()
    html = page.locator("html")
    expect(html).to_have_attribute("data-theme", "system")
    expect(page.locator("#theme-toggle")).to_have_attribute("aria-label", "Change colors: following your PC")
    page.click("#theme-toggle")
    expect(html).to_have_attribute("data-theme", "light")
    page.click("#theme-toggle")
    expect(html).to_have_attribute("data-theme", "dark")
    expect(page.locator("#theme-toggle")).to_have_attribute("aria-label", "Change colors: dark")
    page.click("#theme-toggle")
    expect(html).to_have_attribute("data-theme", "system")


def test_delete_all_conversations_asks_twice(ui):
    h = ui()
    page = h.open()
    h.onboard()
    h.say("one")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    page.click("#settings-btn")
    page.click("#delete-all")
    expect(page.locator("#delete-all")).to_have_text("Click again to delete everything")
    expect(page.locator("#messages .msg")).to_have_count(2)  # the first click deleted nothing
    page.click("#delete-all")
    page.click("#settings-close")
    expect(page.locator("#messages .msg")).to_have_count(0)


def test_developer_drawer_is_collapsed_masked_and_never_in_the_primary_ui(ui):
    h = ui()
    page = h.open()
    h.onboard()
    primary = shown(page)
    assert not re.search(r"\b(API|developer|OpenAI|T3|endpoint)\b", primary, re.I)
    page.click("#settings-btn")
    drawer = page.locator("#dev-drawer")
    assert drawer.evaluate("d => d.open") is False
    expect(page.locator("#dev-key")).to_be_hidden()  # not rendered while collapsed
    drawer.locator("summary").click()
    expect(page.locator("#dev-url")).to_contain_text("http://127.0.0.1:")
    expect(page.locator("#dev-url")).to_contain_text("/v1")
    expect(page.locator("#dev-models")).to_have_text("qwen4-35b-a3b")
    masked = page.locator("#dev-key").inner_text()
    assert masked.startswith("lh-chat-") and "•" in masked and len(masked) < 30
    page.click("#dev-reveal")
    expect(page.locator("#dev-reveal")).to_have_text("Hide")
    revealed = page.locator("#dev-key").inner_text()
    assert revealed.startswith("lh-chat-") and "•" not in revealed and len(revealed) > len(masked) - 2
    page.click("#dev-reveal")
    expect(page.locator("#dev-key")).to_have_text(masked)
    page.click("#dev-connect")
    expect(page.locator("#dev-note")).to_contain_text("Copy the address and key into your tool")
    page.click("#dev-disconnect")
    expect(page.locator("#dev-note")).to_contain_text("The old key no longer works")
    page.click("#settings-close")


def test_copying_the_developer_key_uses_the_clipboard(ui):
    h = ui(permissions=["clipboard-read", "clipboard-write"])
    page = h.open()
    h.onboard()
    page.click("#settings-btn")
    page.locator("#dev-drawer summary").click()
    expect(page.locator("#dev-url")).to_contain_text("127.0.0.1")
    page.click("#dev-copy")
    expect(page.locator("#dev-note")).to_have_text("Copied. Paste it into your tool.")
    assert page.evaluate("navigator.clipboard.readText()").startswith("lh-chat-")


def test_uninstall_lists_what_goes_defaults_to_deleting_the_assistant_and_says_goodbye(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.click("#settings-btn")
    page.click("#remove-btn")
    dialog = page.locator("#uninstall-dialog")
    expect(dialog).to_be_visible()
    items = page.locator("#uninstall-items li").all_inner_texts()
    assert [i.split(" (")[0] for i in items] == ["The Long Haul program", "The background helper", "Your downloaded assistant", "Shortcuts"]
    assert all("(" in i for i in items), items  # each one shows its size
    expect(page.locator("#rm-model")).to_be_checked()  # delete the assistant: the default
    expect(page.locator("#rm-save")).not_to_be_checked()
    expect(page.locator("#rm-model-size")).to_contain_text("frees")
    expect(dialog).to_contain_text("Your own documents are never touched.")
    page.click("#rm-cancel")
    expect(dialog).to_be_hidden()
    assert (h.server.root / "manifest.json").exists()  # cancelling removed nothing
    page.click("#settings-btn")
    page.click("#remove-btn")
    page.click("#rm-confirm")
    expect(page.locator("#goodbye")).to_be_visible()
    expect(page.locator("#goodbye-title")).to_have_text("Long Haul has been removed.")
    expect(page.locator("#goodbye .lead")).to_have_text("Nothing is left running.")
    expect(page.locator("#app-header")).to_be_hidden()
    assert h.server.proc.wait(timeout=30) == 0  # the app really exited
    for _ in range(50):
        if not h.server.root.exists():
            break
        time.sleep(0.1)
    assert not h.server.root.exists()  # one folder, and it is gone


def test_uninstall_can_keep_the_downloaded_assistant(ui):
    h = ui()
    page = h.open()
    h.onboard()
    page.click("#settings-btn")
    page.click("#remove-btn")
    page.uncheck("#rm-model")
    page.click("#rm-confirm")
    expect(page.locator("#goodbye")).to_be_visible()
    assert h.server.proc.wait(timeout=30) == 0
    for _ in range(50):
        if not (h.server.root / "app").exists():
            break
        time.sleep(0.1)
    assert (h.server.root / "models" / "qwen4-35b-a3b" / "install.json").exists()  # kept, as asked
    assert not (h.server.root / "app").exists() and not (h.server.root / "manifest.json").exists()


# ---------------------------------------------------------------- accessibility (AC-16 to AC-19)

CONTRAST_JS = """() => {
  const parse = (c) => { const m = c.match(/rgba?\\(([^)]+)\\)/); if (!m) return null;
    const p = m[1].split(',').map(x => parseFloat(x)); return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const lum = (c) => { const f = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
    return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b); };
  const backdrop = (el) => { for (let n = el; n; n = n.parentElement) { const c = parse(getComputedStyle(n).backgroundColor);
      if (c && c.a > 0.9) return c; } return {r: 255, g: 255, b: 255, a: 1}; };
  const bad = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  for (let t = walker.nextNode(); t; t = walker.nextNode()) {
    const el = t.parentElement;
    if (!el || seen.has(el) || !t.textContent.trim()) continue;
    seen.add(el);
    const cs = getComputedStyle(el);
    if (cs.visibility === 'hidden' || cs.display === 'none' || !(el.offsetWidth || el.offsetHeight)) continue;
    if (el.closest('.sr-only')) continue;
    const fg = parse(cs.color), bg = backdrop(el);
    if (!fg) continue;
    const l1 = lum(fg), l2 = lum(bg), ratio = (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
    const size = parseFloat(cs.fontSize), bold = parseInt(cs.fontWeight, 10) >= 700;
    const need = (size >= 24 || (size >= 18.66 && bold)) ? 3 : 4.5;
    if (ratio < need) bad.push({text: t.textContent.trim().slice(0, 40), ratio: Math.round(ratio * 100) / 100, need});
  }
  return bad;
}"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_text_contrast_meets_aa_on_every_screen_in_light_and_dark(ui, scheme):
    h = ui(color_scheme=scheme)
    page = h.open()
    problems = {"s0": page.evaluate(CONTRAST_JS)}
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    problems["s1"] = page.evaluate(CONTRAST_JS)
    page.click("#continue-cost")
    problems["s2"] = page.evaluate(CONTRAST_JS)
    page.click("#set-up")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    problems["s4"] = page.evaluate(CONTRAST_JS)
    page.click("#start-chatting")
    h.say("hello")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    problems["chat"] = page.evaluate(CONTRAST_JS)
    for name, opener, dialog in (("proof", "#trust-badge", "#proof-dialog"), ("settings", "#settings-btn", "#settings-dialog")):
        page.click(opener)
        expect(page.locator(dialog)).to_be_visible()
        problems[name] = page.evaluate(CONTRAST_JS)
        page.keyboard.press("Escape")
        expect(page.locator(dialog)).to_be_hidden()
    h.control(external_connections=[{"pid": 1, "local": "127.0.0.1:1", "remote": "93.184.216.34:443"}])
    expect(page.locator("#trust-badge")).to_have_attribute("data-verdict", "attention", timeout=8 * SECONDS)
    problems["badge-red"] = page.evaluate(CONTRAST_JS)
    assert {k: v for k, v in problems.items() if v} == {}


@pytest.mark.skipif(AXE is None, reason="axe-core is not installed (set LONG_HAUL_AXE_JS to axe.min.js to run this check)")
@pytest.mark.parametrize("mode", ["light", "dark", "forced-colors"])
def test_axe_finds_no_serious_or_critical_violations(ui, mode):
    h = ui(color_scheme="dark" if mode == "dark" else "light", forced_colors="active" if mode == "forced-colors" else "none")
    page = h.open()
    page.evaluate(AXE)  # evaluated by the test harness, not injected as a page script, so the page's CSP stays strict

    def audit(name):
        result = page.evaluate("axe.run(document, {resultTypes: ['violations']}).then(r => r.violations.map(v => ({id: v.id, impact: v.impact, nodes: v.nodes.map(n => n.target.join(' ')).slice(0, 3)})))")
        serious = [v for v in result if v["impact"] in ("serious", "critical")]
        assert serious == [], (mode, name, serious)

    audit("s0")
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    audit("s1")
    page.click("#continue-cost")
    audit("s2")
    page.click("#set-up")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    audit("s4")
    page.click("#start-chatting")
    audit("chat")
    page.click("#settings-btn")
    expect(page.locator("#settings-dialog")).to_be_visible()
    audit("settings")
    page.keyboard.press("Escape")


def test_forced_colors_mode_keeps_everything_visible_and_operable(ui):
    h = ui(forced_colors="active")
    page = h.open()
    badge = page.locator("#trust-badge")
    expect(badge).to_be_visible()
    assert float(badge.evaluate("e => parseFloat(getComputedStyle(e).borderTopWidth)")) >= 1
    page.keyboard.press("Tab")
    page.keyboard.press("Tab")
    outline = page.evaluate("(() => { const s = getComputedStyle(document.activeElement); return [s.outlineStyle, parseFloat(s.outlineWidth)]; })()")
    assert outline[0] != "none" and outline[1] >= 2
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()


def test_page_has_landmarks_names_and_labels_for_everything_interactive(ui):
    h = ui()
    page = h.open()
    h.onboard()
    problems = page.evaluate("""() => {
      const out = [];
      if (!document.querySelector('main')) out.push('no main landmark');
      if (document.documentElement.lang !== 'en') out.push('no lang');
      const name = (el) => (el.getAttribute('aria-label') || el.innerText || el.value || '').trim()
        || (el.id && (document.querySelector(`label[for="${el.id}"]`) || {}).innerText) || (el.closest('label') || {}).innerText;
      for (const el of document.querySelectorAll('button, a[href], input, select, textarea, summary, [role=switch]')) {
        if (!(el.offsetWidth || el.offsetHeight) || el.closest('.sr-only') || el.classList.contains('sr-only')) continue;
        if (!name(el)) out.push('unnamed: ' + el.outerHTML.slice(0, 80));
        const r = el.getBoundingClientRect();
        if (el.matches('button, summary, select, input:not([type=checkbox]), textarea') && r.height < 43.5 && !el.matches('.chip button'))
          out.push('target under 44px: ' + el.id + ' ' + Math.round(r.height));
      }
      const levels = [...document.querySelectorAll('h1,h2')].filter(h => h.offsetWidth).map(h => h.tagName);
      if (levels.filter(l => l === 'H1').length > 1) out.push('more than one visible h1');
      return out;
    }""")
    assert problems == []


def test_everything_is_operable_by_keyboard_with_visible_focus(ui):
    h = ui()
    page = h.open()
    order = []
    for _ in range(5):  # skip link, badge, colors, settings, and the one big button
        page.keyboard.press("Tab")
        order.append(page.evaluate("document.activeElement.id || document.activeElement.className || document.activeElement.tagName"))
        ring = page.evaluate("(() => { const s = getComputedStyle(document.activeElement); return [s.outlineStyle, parseFloat(s.outlineWidth)]; })()")
        assert ring[0] != "none" and ring[1] >= 2, (order[-1], ring)  # a visible focus ring everywhere
    assert order[0] == "skip" and order[-1] == "check-pc", order  # skip link first; the one big button is reachable
    assert order[1:4] == ["trust-badge", "theme-toggle", "settings-btn"]
    page.focus("#check-pc")
    page.keyboard.press("Enter")
    expect(page.locator("#pc-result")).to_be_visible()
    page.focus("#continue-cost")
    page.keyboard.press("Space")
    expect(page.locator("#s2")).to_be_visible()
    page.focus("#set-up")
    page.keyboard.press("Enter")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    page.focus("#start-chatting")
    page.keyboard.press("Enter")
    expect(page.locator("#composer-input")).to_be_focused()
    page.keyboard.type("hello from the keyboard")
    page.keyboard.press("Enter")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Escape")
    # dialogs trap focus and give it back
    page.focus("#settings-btn")
    page.keyboard.press("Enter")
    expect(page.locator("#settings-dialog")).to_be_visible()
    inside = page.evaluate("document.activeElement.closest('dialog') !== null")
    assert inside
    page.keyboard.press("Escape")
    expect(page.locator("#settings-dialog")).to_be_hidden()
    expect(page.locator("#settings-btn")).to_be_focused()


@pytest.mark.parametrize("width", [320, 400])
def test_layout_reflows_with_no_sideways_scrolling(ui, width):
    h = ui()
    page = h.open()
    page.set_viewport_size({"width": width, "height": 700})

    def no_scroll(name):
        wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert wide <= 0, (name, width, wide)

    no_scroll("s0")
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    no_scroll("s1")
    page.click("#continue-cost")
    no_scroll("s2")
    page.click("#set-up")
    expect(page.locator("#s4")).to_be_visible(timeout=40 * SECONDS)
    no_scroll("s4")
    page.click("#start-chatting")
    no_scroll("chat")
    h.say("hello")
    expect(page.locator("#messages .msg.assistant .foot")).to_be_visible(timeout=20 * SECONDS)
    no_scroll("chat+reply")
    page.click("#settings-btn")
    no_scroll("settings")


def test_reduced_motion_removes_transitions_and_animation(ui):
    h = ui(reduced_motion="reduce")
    page = h.open()
    h.onboard()
    h.control(token_delay=0.05)
    h.say("hello")
    durations = page.evaluate("""() => [...document.querySelectorAll('*')].map(e => {
        const s = getComputedStyle(e); return [s.transitionDuration, s.animationDuration]; }).flat()""")
    assert set(durations) <= {"0s", "0.00001s", "1e-05s"}, set(durations)
    assert page.evaluate("getComputedStyle(document.querySelector('#pause-toggle .thumb')).transitionDuration") in ("0s", "1e-05s")


def test_text_zoomed_to_200_percent_still_fits(ui):
    h = ui()
    page = h.open()
    page.evaluate("document.documentElement.style.fontSize = '200%'")  # the page's own text scales with the root size
    page.click("#check-pc")
    expect(page.locator("#pc-result")).to_be_visible()
    page.click("#continue-cost")
    wide = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert wide <= 0
