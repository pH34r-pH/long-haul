import assert from "node:assert/strict";
import { test } from "node:test";

import { GatewayError, createGatewayClient, sha256Hex } from "../gateway.mjs";
import { solveToyJob } from "../toy-job.mjs";

function fakeFetch(handler) {
  const calls = [];
  const fetchImpl = async (url, init) => {
    calls.push({ url, init });
    return handler(url, init);
  };
  return { fetchImpl, calls };
}

const json = (body, status = 200) => ({ ok: status < 300, status, json: async () => body, arrayBuffer: async () => new TextEncoder().encode("apk").buffer });

test("toy job counts and sums, and refuses unexpected input", () => {
  assert.deepEqual(solveToyJob([3, 1, 4, 1, 5]), { count: 5, sum: 14 });
  for (const bad of [null, [1.5], [-1], [1000], ["1"], new Array(10001).fill(1)]) {
    assert.throws(() => solveToyJob(bad), TypeError);
  }
});

test("claim, complete and pair-code post JSON without credentials or caching", async () => {
  const { fetchImpl, calls } = fakeFetch(() => json({ ok: true }));
  const client = createGatewayClient(fetchImpl, "https://gw.example/api");
  await client.claim();
  await client.complete("tok", { count: 1, sum: 2 });
  await client.pairCode("sid", "sec");
  assert.deepEqual(calls.map((c) => c.url), ["https://gw.example/api/claim", "https://gw.example/api/complete", "https://gw.example/api/pair-code"]);
  for (const { init } of calls) {
    assert.equal(init.method, "POST");
    assert.equal(init.credentials, "omit");
    assert.equal(init.cache, "no-store");
  }
  assert.deepEqual(JSON.parse(calls[1].init.body), { token: "tok", result: { count: 1, sum: 2 } });
});

test("the access token travels only as a header on the release routes", async () => {
  const { fetchImpl, calls } = fakeFetch(() => json({}));
  await createGatewayClient(fetchImpl, "https://gw.example/api").appCurrent("access-token");
  assert.equal(calls[0].init.headers.Authorization, "Bearer access-token");
  assert.ok(!calls[0].url.includes("access-token"));
});

test("gateway errors surface the server message and status", async () => {
  const { fetchImpl } = fakeFetch(() => json({ error: "the result did not match the verifier" }, 422));
  await assert.rejects(createGatewayClient(fetchImpl, "https://gw.example/api").complete("t", {}),
    (error) => error instanceof GatewayError && error.status === 422 && /did not match/.test(error.message));
  const offline = createGatewayClient(async () => { throw new TypeError("network"); }, "https://gw.example/api");
  await assert.rejects(offline.claim(), (error) => error.status === 0);
});

test("sha256Hex matches a known digest", async () => {
  assert.equal(await sha256Hex(new TextEncoder().encode("abc").buffer),
    "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
});
