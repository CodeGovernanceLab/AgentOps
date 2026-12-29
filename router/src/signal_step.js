const FRESH = { failures: 0, alerted: false, lastAlertDay: "" };

// Pure transition: alert on the Nth failure in a row, once a day, and report one recovery.
export function stepSignal(previous, failed, nowMs, threshold) {
  const cur = { ...FRESH, ...previous };
  const today = new Date(nowMs).toISOString().slice(0, 10);
  if (failed) {
    const failures = cur.failures + 1;
    if (failures >= threshold && cur.lastAlertDay !== today) {
      return {
        state: { failures, alerted: true, lastAlertDay: today },
        result: { action: "alert", consecutiveFailures: failures, threshold },
      };
    }
    return { state: { ...cur, failures }, result: { action: "suppress", consecutiveFailures: failures, threshold } };
  }
  const recovered = cur.alerted && cur.failures >= threshold;
  return {
    state: { ...FRESH, lastAlertDay: cur.lastAlertDay },
    result: recovered
      ? { action: "recover", priorFailures: cur.failures, threshold }
      : { action: "suppress", priorFailures: cur.failures, threshold },
  };
}
