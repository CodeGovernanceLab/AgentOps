// Reads the independent brief that Autoland writes on a decision card.
import { displayLine } from "./telegram_api.js";

function cleanBriefPart(text) {
  return String(text || "")
    .replace(/^Coordinator follow-up:\s*/i, "")
    .replace(/`/g, "")
    .replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/^\s*\d+(?:[)）、]|\.(?!\d))\s*/, "")
    .replace(/^(?:改了什么|干了什么|行为变更|改动|主要改动|最大风险|敏感边界|风险|建议|建议操作|测试\/回滚|问题|缺陷|注意|What it does|Change|Biggest risk|Risk|Recommendation|Caution|Bug|Note)\s*[:：]\s*/i, "")
    .trim();
}

const CI_OR_GATE_NOISE_RE = /(?:(?:\bCI\b|检查|跑完|全绿|挂了|失败|未过|待跑|\bpending\b|\bwaiting\b)|risk[- ]?gate|owner[- ]?approved|审批门禁|人工审批|等待审批|暂未通过|需要批准)/i;
const GENERIC_ADVICE_ONLY_RE = /^(?:可以批准|建议批准|可批准|无明显问题|未发现(?:明显)?问题|暂无问题|建议合并|可以合并|建议先暂缓|先暂缓|建议关闭|approve|looks good|no issues?|lgtm)(?:[，,。.！!：:]|$)/i;
const CONCRETE_DIFF_PROBLEM_RE = /(?:漏洞|缺陷|逻辑错|越权|泄露|死循环|竞态|覆盖|丢失|崩溃|绕过|误删|异常|未校验|缺少校验|硬编码|破坏|冲突|错配|bug|leak|bypass|race|corrupt|crash|missing check|wrong|broken|inject)/i;

export function extractAiDiffCaution(rawThirdPart, aiReviewField, zh) {
  const raw = String(rawThirdPart || "").trim();
  const explicitPrefix = /^(?:\d+[)）.、]\s*)?(?:问题|缺陷|风险缺陷|注意|caution|bug)\s*[:：]/i.test(raw);
  const cleaned = cleanBriefPart(raw);
  if (cleaned && !CI_OR_GATE_NOISE_RE.test(cleaned)) {
    if (explicitPrefix && !GENERIC_ADVICE_ONLY_RE.test(cleaned)) {
      return cleaned;
    }
    if (CONCRETE_DIFF_PROBLEM_RE.test(cleaned) && !GENERIC_ADVICE_ONLY_RE.test(cleaned)) {
      return cleaned;
    }
  }
  const m = String(aiReviewField || "").match(/\b([1-9]\d*)\s*blocking finding/i);
  if (m) {
    return zh ? "审查发现 " + m[1] + " 处阻塞问题" : "Review found " + m[1] + " blocking issue(s)";
  }
  return "";
}

export function sentence(text) {
  const first = displayLine(cleanBriefPart(text), 260).split(/[。！？；;]|[.!?](?:\s|$)/, 1)[0];
  return first.length > 140 ? first.slice(0, 139) + "…" : first;
}

// The model numbers its points but does not always put a semicolon between them.
export function briefParts(brief) {
  const text = String(brief || "");
  const numbered = text.split(/(?:^|[\s。；;.])(?=[1-3][)）]\s*)/).map(part => part.trim()).filter(Boolean);
  return numbered.length > 1 ? numbered : text.split(/[;；]+/);
}

// Titles are English. A Chinese card leads with what the brief says was changed, if there is one.
export function briefLead(brief, locale) {
  return locale === "zh" && brief ? sentence(briefParts(brief)[0]) : "";
}
