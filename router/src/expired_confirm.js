// A confirmation is valid for five minutes. After that its card had no working button left.
const RESTORE_WINDOW_SEC = 72 * 3600;
const CONFIRM_OPS = new Set(["A", "C", "R", "x"]);

/**
 * Turn a signed but expired confirmation into a cancel, which redraws the first step.
 * The original action is dropped here, so a late tap can never approve, reject or close.
 * Returns null for a bad signature, a first-step button or a confirmation older than 72 hours.
 */
export function expiredAsCancel(verified, nowSec) {
  if (verified.ok || verified.error !== "expired" || !CONFIRM_OPS.has(verified.op)) return null;
  if (!(nowSec <= verified.expSec + RESTORE_WINDOW_SEC)) return null;
  const { error: _error, ...signed } = verified;
  return { ...signed, ok: true, op: "x", restored: true };
}

export function restoredText(locale) {
  return locale === "zh" ? "确认已超时，未执行任何操作。卡片已恢复，请重新点一次。"
    : "Confirmation expired; nothing was done. The card is restored. Tap again.";
}
