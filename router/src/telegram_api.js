const API = "https://api.github.com";
const TELEGRAM_API = "https://api.telegram.org";
const UA = "agentops-router";
const FIELD_MAX = 260;

export function resolveLocale(raw) {
  return String(raw || "en").trim().toLowerCase().startsWith("zh") ? "zh" : "en";
}

export function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export function clip(text, max = FIELD_MAX) {
  return text.length > max ? text.slice(0, max - 3) + "..." : text;
}

// Keep free-form titles, notes and diagnostics on one line, separate from card links.
export function displayLine(value, max = 100) {
  return clip(String(value || "").replace(/https?:\/\/[^\s，。；）]+|\b(?!\d{7,12}\b)[0-9a-f]{7,40}\b/gi, "")
    .replace(/\s+/g, " ").trim(), max);
}

const FIELD_LABEL_RE = /^(改了什么：|最坏情况：|下一步：|原因：|风险：|状态：|次数：|已启用：|What changed: |Worst case: |Next step: |Reason: |Risk: |Status: |Failures in \d+ min: |Consecutive failures: |Prior consecutive failures: )/;

// Telegram Bot API entities use UTF-16 code unit offsets (matching JS string indices),
// giving native bold headers, bold labels, and monospace SHA pills without altering plain text.
export function buildTelegramEntities(text) {
  const str = String(text || "");
  if (!str) return [];
  const entities = [];
  let offset = 0;
  const lines = str.split("\n");
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (line.trim()) {
      if (i === 0) {
        entities.push({ type: "bold", offset, length: line.length });
      } else if (!/^https?:\/\/\S+$/.test(line.trim())) {
        const labelMatch = FIELD_LABEL_RE.exec(line);
        if (labelMatch) {
          entities.push({ type: "bold", offset, length: labelMatch[1].length });
        }
        const shaRe = / · ([0-9a-f]{7})\b/g;
        let m;
        while ((m = shaRe.exec(line)) !== null) {
          entities.push({ type: "code", offset: offset + m.index + 3, length: m[1].length });
        }
      }
    }
    offset += line.length + 1;
  }
  return entities;
}

export function telegramRequest(fetchImpl, token, method, body) {
  let payload = body;
  if ((method === "sendMessage" || method === "editMessageText")
      && typeof body?.text === "string"
      && !body.parse_mode
      && !body.entities) {
    const entities = buildTelegramEntities(body.text);
    if (entities.length > 0) payload = { ...body, entities };
  }
  return fetchImpl(`${TELEGRAM_API}/bot${token}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json", "user-agent": UA },
    body: JSON.stringify(payload),
  });
}

export async function tgApi(fetchImpl, token, method, body) {
  const res = await telegramRequest(fetchImpl, token, method, body);
  if (method === "sendMessage" && body.reply_markup) return cardReceipt(res);
  if (!res.ok) throw new Error(`Telegram ${method}: ${res.status}`);
  return res.json();
}

// A reserved card needs a receipt. Only an explicit rejection is safe to
// retry immediately. A transport failure or missing receipt may hide a send.
export async function cardReceipt(res) {
  const data = await res.json().catch(() => null);
  if (data?.ok === false || (res.status >= 400 && res.status < 500)) {
    throw Object.assign(Error("Telegram rejected card"), { rejected: true });
  }
  const id = data?.result?.message_id;
  if (!res.ok || !Number.isSafeInteger(id) || id < 1) throw Error("Missing Telegram card receipt");
  return data;
}

export function resolveOwnerPat(env, repo) {
  const owner = String(repo || "").split("/")[0].trim().toLowerCase();
  if (owner) {
    const envKey = `OWNER_APPROVAL_PAT_${owner.replace(/[^a-z0-9]/g, "_").toUpperCase()}`;
    const direct = String(env?.[envKey] || "").trim();
    if (direct) return direct;
  }
  const rawMap = String(env?.OWNER_APPROVAL_PATS || "").trim();
  return mappedPat(owner, rawMap) || String(env?.OWNER_APPROVAL_PAT || "").trim();
}

function mappedPat(owner, rawMap) {
  if (owner && rawMap) {
    try {
      const parsed = JSON.parse(rawMap);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        for (const [k, v] of Object.entries(parsed)) {
          if (k.trim().toLowerCase() === owner && typeof v === "string" && v.trim()) {
            return v.trim();
          }
        }
      }
    } catch {
      console.error(`OWNER_APPROVAL_PATS JSON parse failed while resolving org=${owner}`);
    }
  }
  return "";
}

const PAT_EXPIRY_WARN_DAYS = 7;

export function evaluatePatExpiries(rawExpiries, nowMs = Date.now(), warnDays = PAT_EXPIRY_WARN_DAYS) {
  const raw = String(rawExpiries || "").trim();
  if (!raw) return [];
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [{ org: "OWNER_APPROVAL_PAT_EXPIRIES", expiresAt: "invalid-json", daysLeft: -1, expired: true }];
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return [];
  return expiryAlerts(parsed, nowMs, warnDays);
}

function expiryAlerts(parsed, nowMs, warnDays) {
  const alerts = [];
  for (const [org, dateStr] of Object.entries(parsed)) {
    const cleanOrg = String(org || "").trim();
    const cleanDate = String(dateStr || "").trim();
    if (!cleanOrg || !cleanDate) continue;
    const iso = /^\d{4}-\d{2}-\d{2}$/.test(cleanDate) ? `${cleanDate}T00:00:00Z` : cleanDate;
    const expMs = Date.parse(iso);
    if (!Number.isFinite(expMs)) {
      alerts.push({ org: cleanOrg, expiresAt: cleanDate, daysLeft: -1, expired: true });
      continue;
    }
    const daysLeft = Math.ceil((expMs - nowMs) / (24 * 3600 * 1000));
    if (daysLeft <= warnDays) {
      alerts.push({ org: cleanOrg, expiresAt: cleanDate.slice(0, 10), daysLeft, expired: daysLeft <= 0 });
    }
  }
  alerts.sort((a, b) => a.daysLeft - b.daysLeft || a.org.localeCompare(b.org));
  return alerts;
}

export function formatPatExpiryReminder(alerts, localeRaw = "en") {
  if (!Array.isArray(alerts) || !alerts.length) return "";
  const zh = resolveLocale(localeRaw) === "zh";
  if (alerts[0].org === "OWNER_APPROVAL_PAT_EXPIRIES" && alerts[0].expiresAt === "invalid-json") {
    return zh ? "⚠️ 审批令牌到期日配置有误\n\n下一步：修正 OWNER_APPROVAL_PAT_EXPIRIES 的 JSON"
      : "⚠️ Invalid approval token dates\n\nNext step: Fix the JSON in OWNER_APPROVAL_PAT_EXPIRIES";
  }
  const lines = [zh ? "⚠️ 审批令牌到期提醒" : "⚠️ Approval token expiry", ""];
  for (const item of alerts.slice(0, 8)) {
    const status = item.expired ? (zh ? "已过期或日期无效" : "Expired or invalid date")
      : (zh ? "剩余 " + item.daysLeft + " 天" : item.daysLeft + (item.daysLeft === 1 ? " day left" : " days left"));
    const org = clip(item.org.replace(/\s+/g, " "), 40);
    lines.push("· " + org + " " + status + " · " + displayLine(item.expiresAt, 24));
  }
  if (alerts.length > 8) lines.push(zh ? "另 " + (alerts.length - 8) + " 个" : "+" + (alerts.length - 8) + " more");
  const org = alerts.length === 1 ? alerts[0].org.replace(/[^A-Za-z0-9]/g, "_").toUpperCase() : "<ORG>";
  lines.push(zh ? "下一步：在 GitHub 续签，再更新对应组织的令牌" : "Next step: Renew on GitHub and update each token");
  lines.push((zh ? "命令：" : "Command: ") + "wrangler secret put OWNER_APPROVAL_PAT_" + org);
  return lines.join("\n");
}

export async function ghPat(fetchImpl, method, path, pat, body, op = "") {
  const opName = String(op || `${method}_github`).trim();
  let res;
  try {
    res = await fetchImpl(API + path, {
      method,
      headers: {
        authorization: `Bearer ${pat}`,
        accept: "application/vnd.github+json",
        "user-agent": UA,
        "x-github-api-version": "2022-11-28",
        ...(body ? { "content-type": "application/json" } : {}),
      },
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    console.error(`ghPat op=${opName} status=0 msg=request failed`);
    return { status: 0, ok: false, data: null };
  }
  let text = "";
  try {
    text = await res.text();
  } catch {
    console.error(`ghPat op=${opName} status=${res.status || 0} msg=response read failed`);
    return { status: res.status || 0, ok: false, data: null };
  }
  let json = null;
  try { json = text ? JSON.parse(text) : null; } catch { json = null; }
  if (!res.ok) {
    console.error(`ghPat op=${opName} status=${res.status} msg=github api error`);
  }
  return { status: res.status, ok: res.ok, data: json };
}

// The single code path that records an Owner approval: ONLY adds `owner-approved`, never merges or removes labels.
// Used by the single-PR card and by every item of a batch approval.
export function addOwnerApprovedLabel(fetchImpl, pat, repo, pr) {
  return ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["owner-approved"] }, "pr_add_owner_approved_label");
}

export function callbackMethods(cb, env, fetchImpl) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = String(cb.message.chat?.id ?? "");
  const msgId = cb.message.message_id;

  const answer = (text, showAlert = false) =>
    token ? tgApi(fetchImpl, token, "answerCallbackQuery", { callback_query_id: cb.id, text: clip(text, 190), show_alert: showAlert }) : Promise.resolve();
  const edit = (text, replyMarkup) =>
    token
      ? tgApi(fetchImpl, token, "editMessageText", {
        chat_id: chatId,
        message_id: msgId,
        text,
        disable_web_page_preview: true,
        ...(replyMarkup !== undefined ? { reply_markup: replyMarkup } : {}),
      })
      : Promise.resolve();

  return { chatId, answer, edit };
}
