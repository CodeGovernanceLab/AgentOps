// The private Owner settings (autoland/policy-overrides.json), keyed by repository.
import { gh, installationTokenForRepo } from "./github.js";

export async function readOwnerOverrides(env, fetchImpl) {
  const owner = String(env.DISPATCH_REPO || "").split("/")[0];
  const repo = env.POLICY_OVERRIDES_REPO || `${owner}/AgentOpsRecords`;
  const { token } = await installationTokenForRepo(env, repo, { contents: "read" }, fetchImpl);
  const file = await gh(fetchImpl, "GET", `/repos/${repo}/contents/autoland/policy-overrides.json`, token);
  const bytes = Uint8Array.from(atob(file.content.replace(/\s/g, "")), (c) => c.charCodeAt(0));
  return JSON.parse(new TextDecoder().decode(bytes));
}
