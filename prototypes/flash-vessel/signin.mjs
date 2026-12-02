// Microsoft sign-in for the owner's download page: authorization code with PKCE, no library.
// Only the one-time verifier is kept (in this tab, across the redirect). The access token stays in
// memory, and no refresh token is requested. The gateway decides whether the account may download.
export const TENANT_ID = "ad36a6e2-f870-4894-bb0c-e68dd78d177d";
export const CLIENT_ID = "f5dd442d-9ea2-484b-993f-2586ebc8ea69";

const SCOPE = `api://${CLIENT_ID}/download`;
const PENDING = "long-haul-signin";
const AUTHORITY = `https://login.microsoftonline.com/${TENANT_ID}/oauth2/v2.0`;

const base64Url = (bytes) => btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");

export function createSignIn({
  fetchImpl = globalThis.fetch.bind(globalThis),
  storage = globalThis.sessionStorage,
  location = globalThis.location,
  history = globalThis.history,
  crypto = globalThis.crypto,
} = {}) {
  const redirectUri = () => new URL("app.html", location.origin + location.pathname).href;
  const random = () => base64Url(crypto.getRandomValues(new Uint8Array(32)));

  async function begin() {
    const verifier = random();
    const state = random();
    const challenge = base64Url(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));
    storage.setItem(PENDING, JSON.stringify({ verifier, state }));
    const query = new URLSearchParams({
      client_id: CLIENT_ID, response_type: "code", redirect_uri: redirectUri(), response_mode: "query",
      scope: SCOPE, state, code_challenge: challenge, code_challenge_method: "S256", prompt: "select_account",
    });
    location.assign(`${AUTHORITY}/authorize?${query}`);
  }

  // Returns null when this page load is not a sign-in redirect, otherwise the access token.
  async function finish() {
    const params = new URLSearchParams(location.search);
    if (!params.has("code") && !params.has("error")) return null;
    const pending = JSON.parse(storage.getItem(PENDING) ?? "null");
    storage.removeItem(PENDING);
    history.replaceState(null, "", location.pathname);
    if (!pending || params.get("state") !== pending.state) throw new Error("That sign-in did not start in this tab. Sign in again.");
    if (params.has("error")) {
      throw new Error(params.get("error") === "access_denied" ? "Sign-in was cancelled or that account is not allowed." : "Microsoft sign-in failed. Try again.");
    }
    const response = await fetchImpl(`${AUTHORITY}/token`, {
      method: "POST",
      body: new URLSearchParams({
        client_id: CLIENT_ID, grant_type: "authorization_code", code: params.get("code"),
        redirect_uri: redirectUri(), code_verifier: pending.verifier, scope: SCOPE,
      }),
      cache: "no-store",
      credentials: "omit",
    });
    const body = response.ok ? await response.json() : null;
    if (!body?.access_token) throw new Error("Microsoft sign-in failed. Try again.");
    return body.access_token;
  }

  return { begin, finish };
}
