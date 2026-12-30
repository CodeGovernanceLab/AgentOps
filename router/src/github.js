const API = "https://api.github.com";
const UA = "agentops-router";
const enc = new TextEncoder();

export function pemToDer(pem) {
  const b64 = pem.replace(/-----[^-]+-----/g, "").replace(/\s+/g, "");
  return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
}

function derLength(n) {
  if (n < 0x80) return [n];
  const bytes = [];
  while (n > 0) { bytes.unshift(n & 0xff); n >>= 8; }
  return [0x80 | bytes.length, ...bytes];
}

// GitHub App keys are PKCS#1; WebCrypto imports PKCS#8.
export function pkcs1ToPkcs8(pkcs1) {
  const algo = [0x30, 0x0d, 0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01, 0x05, 0x00];
  const octet = [0x04, ...derLength(pkcs1.length), ...pkcs1];
  const body = [0x02, 0x01, 0x00, ...algo, ...octet];
  return Uint8Array.from([0x30, ...derLength(body.length), ...body]);
}

const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

export async function appJwt(appId, pem, now = Math.floor(Date.now() / 1000)) {
  let der = pemToDer(pem);
  if (pem.includes("BEGIN RSA PRIVATE KEY")) der = pkcs1ToPkcs8(der);
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const head = b64url(enc.encode(JSON.stringify({ alg: "RS256", typ: "JWT" })));
  const claims = b64url(enc.encode(JSON.stringify({ iat: now - 60, exp: now + 540, iss: String(appId) })));
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, enc.encode(`${head}.${claims}`));
  return `${head}.${claims}.${b64url(sig)}`;
}

export async function gh(fetchImpl, method, path, token, body) {
  const res = await fetchImpl(API + path, {
    method,
    headers: { authorization: `Bearer ${token}`, accept: "application/vnd.github+json", "user-agent": UA, "x-github-api-version": "2022-11-28" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(`${method} ${path}: ${res.status}`);
  return res.status === 204 ? null : res.json();
}

// `also` names more repositories of the same owner that the one token may read.
export async function installationTokenForRepo(env, repoFullName, permissions, fetchImpl = fetch, also = []) {
  const [owner, name] = String(repoFullName || "").split("/");
  if (!owner || !name) throw new Error("invalid repo");
  const jwt = await appJwt(env.COORDINATOR_APP_ID, env.COORDINATOR_PRIVATE_KEY);
  const inst = await gh(fetchImpl, "GET", `/repos/${owner}/${name}/installation`, jwt);
  const tok = await gh(fetchImpl, "POST", `/app/installations/${inst.id}/access_tokens`, jwt, {
    repositories: [...new Set([name, ...also])],
    permissions,
  });
  return { owner, name, token: tok.token };
}

export async function installationToken(env, permissions, fetchImpl = fetch) {
  return installationTokenForRepo(env, env.DISPATCH_REPO, permissions, fetchImpl);
}

export const READ_PERMISSIONS = {
  checks: "read",
  contents: "read",
  issues: "read",
  pull_requests: "read",
  statuses: "read",
};

export async function coordinatorReadToken(env, repo, fetchImpl = fetch) {
  if (!env?.COORDINATOR_APP_ID || !env?.COORDINATOR_PRIVATE_KEY) return "";
  try {
    const { token } = await installationTokenForRepo(env, repo, READ_PERMISSIONS, fetchImpl);
    return token || "";
  } catch {
    return "";
  }
}

export async function dispatchAll(env, list, fetchImpl = fetch, eventType = "autoland") {
  const { owner, name, token } = await installationToken(env, { contents: "write" }, fetchImpl);
  for (const t of list) {
    await gh(fetchImpl, "POST", `/repos/${owner}/${name}/dispatches`, token, { event_type: eventType, client_payload: t });
  }
}
