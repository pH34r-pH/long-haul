import assert from "node:assert/strict";
import { createHash, webcrypto } from "node:crypto";
import { test } from "node:test";

import { CLIENT_ID, createSignIn } from "../signin.mjs";

function page(search = "", saved = new Map(), reply = { ok: true, json: async () => ({ access_token: "token" }) }) {
  const seen = { assigned: null, replaced: null, calls: [] };
  const signIn = createSignIn({
    fetchImpl: async (url, init) => { seen.calls.push({ url, init }); return reply; },
    storage: { getItem: (k) => saved.get(k) ?? null, setItem: (k, v) => saved.set(k, v), removeItem: (k) => saved.delete(k) },
    location: { origin: "https://flash.tyharbin.com", pathname: "/app.html", search, assign: (url) => { seen.assigned = new URL(url); } },
    history: { replaceState: (_s, _t, url) => { seen.replaced = url; } },
    crypto: webcrypto,
  });
  return { signIn, seen, saved };
}

async function started() {
  const first = page();
  await first.signIn.begin();
  return first;
}

test("signing in redirects with a PKCE challenge for the saved verifier", async () => {
  const { seen, saved } = await started();
  const query = seen.assigned.searchParams;
  const { verifier, state } = JSON.parse([...saved.values()][0]);
  assert.equal(query.get("client_id"), CLIENT_ID);
  assert.equal(query.get("redirect_uri"), "https://flash.tyharbin.com/app.html");
  assert.equal(query.get("state"), state);
  assert.equal(query.get("code_challenge"), createHash("sha256").update(verifier).digest("base64url"));
  assert.equal(query.get("scope"), `api://${CLIENT_ID}/download`);
  assert.ok(!seen.assigned.href.includes(verifier));
});

test("an ordinary visit is not a sign-in", async () => {
  const { signIn, seen } = page();
  assert.equal(await signIn.finish(), null);
  assert.equal(seen.calls.length, 0);
});

test("the redirect is exchanged once and the code leaves the address bar", async () => {
  const { saved } = await started();
  const { verifier, state } = JSON.parse([...saved.values()][0]);
  const back = page(`?code=abc&state=${state}`, saved);
  assert.equal(await back.signIn.finish(), "token");
  assert.equal(back.seen.replaced, "/app.html");
  assert.equal(back.seen.calls[0].init.body.get("code_verifier"), verifier);
  assert.equal(saved.size, 0);
  await assert.rejects(back.signIn.finish(), /did not start in this tab/);
});

test("a foreign state, a refusal and a failed exchange are errors", async () => {
  const foreign = page("?code=abc&state=other", (await started()).saved);
  await assert.rejects(foreign.signIn.finish(), /did not start in this tab/);
  assert.equal(foreign.seen.calls.length, 0);

  for (const [search, reply, expected] of [
    ["error=access_denied", undefined, /not allowed/],
    ["code=abc", { ok: false, json: async () => ({}) }, /failed/],
  ]) {
    const { saved } = await started();
    const { state } = JSON.parse([...saved.values()][0]);
    await assert.rejects(page(`?${search}&state=${state}`, saved, reply).signIn.finish(), expected);
  }
});
