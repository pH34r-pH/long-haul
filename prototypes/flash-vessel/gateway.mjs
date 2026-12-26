// Client for the Flash gateway (infra/azure/flash). The page calls it only after an explicit
// "Contribute a toy job" action; joining a session never touches the network.
export const GATEWAY_URL = "https://longhaul-flash-3244b5f686.azurewebsites.net/api";

export class GatewayError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

export function createGatewayClient(fetchImpl = globalThis.fetch.bind(globalThis), base = GATEWAY_URL) {
  async function send(path, { method = "POST", body, headers = {}, binary = false } = {}) {
    let response;
    try {
      response = await fetchImpl(`${base}/${path}`, {
        method,
        headers: { ...(body === undefined ? {} : { "Content-Type": "application/json" }), ...headers },
        body: body === undefined ? undefined : JSON.stringify(body),
        cache: "no-store",
        credentials: "omit",
      });
    } catch {
      throw new GatewayError("Could not reach the Flash gateway. Check your connection.", 0);
    }
    if (!response.ok) {
      let detail = `HTTP ${response.status}`;
      try { detail = (await response.json()).error ?? detail; } catch { /* keep the status text */ }
      throw new GatewayError(detail, response.status);
    }
    return binary ? response.arrayBuffer() : response.json();
  }

  return {
    claim: () => send("claim", { body: {} }),
    complete: (token, result) => send("complete", { body: { token, result } }),
    pairCode: (sessionId, sessionSecret) => send("pair-code", { body: { sessionId, sessionSecret } }),
    appCurrent: (token) => send("app/current", { method: "GET", headers: { Authorization: `Bearer ${token}` } }),
    appApk: (token) => send("app/apk", { method: "GET", headers: { Authorization: `Bearer ${token}` }, binary: true }),
  };
}

export async function sha256Hex(buffer, subtle = globalThis.crypto.subtle) {
  const digest = new Uint8Array(await subtle.digest("SHA-256", buffer));
  return Array.from(digest, (byte) => byte.toString(16).padStart(2, "0")).join("");
}
