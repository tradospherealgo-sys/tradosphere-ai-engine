// Dev/preview proxy helper: forwards the backend's auto-provisioned local API token.
// The backend writes ../.runtime/local_api_token on first start and requires the
// token on mutating requests; reading it here (per request, so a token created after
// Vite started is picked up) keeps it out of the browser bundle entirely.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const tokenFile = fileURLToPath(new URL("../.runtime/local_api_token", import.meta.url));

export function readLocalApiToken() {
  const explicit = (process.env.LOCAL_API_TOKEN ?? "").trim();
  if (explicit) return explicit;
  try {
    const value = readFileSync(tokenFile, "utf8").trim();
    return value.length > 0 ? value : null;
  } catch {
    return null;
  }
}

export function attachLocalApiToken(proxy) {
  proxy.on("proxyReq", (proxyReq) => {
    const token = readLocalApiToken();
    if (token && !proxyReq.getHeader("x-tradosphere-token")) {
      proxyReq.setHeader("X-Tradosphere-Token", token);
    }
  });
}
