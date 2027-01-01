#!/usr/bin/env python3
"""Owner gate: unlocks the full-credential account only after the Owner approves on Telegram.

Runs as root. The dev account may submit a text request over a unix socket. Once the Owner
approves it, dev can run commands as the full-credential account with that request id for at
most UNLOCK_SECONDS (counted from when the task actually starts).

Concurrency is dynamically sized from host memory, ownerbox.slice headroom, memory PSI, swap
and CPU load, weighted by task tier (cli / browser / heavy) with hard safety caps. Approved
tasks that do not fit immediately enter a FIFO queue instead of being dropped, and start
automatically as soon as capacity frees up. The GUI desktop + Chrome start lazily on demand.
"""

import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from budget import (  # noqa: E402
    MAX_ACTIVE_HARD,
    TIER_LABEL,
    TIER_WEIGHT,
    command_needs_gui,
    compute_budget,
    infer_tier,
    probe_resources,
)
from cards import CardMessenger, format_queue_line, format_request_card, format_status_text  # noqa: E402
from transport import (  # noqa: E402
    CONFIG_DIR,
    FIELDS,
    MAX_RESULT,
    STATE_DIR,
    Box,
    Telegram,
    log,
    pair,
    serve_forever,
    text_problem,
)

UNLOCK_SECONDS = 3600
MAX_OPEN_SECONDS = 4 * 3600  # RuntimeMaxSec of the desktop is the backstop
IDLE_TIMEOUT_SECONDS = 20 * 60
REQUEST_TTL = 12 * 3600
QUEUE_TTL = 2 * 3600

MAX_PENDING = 8
MAX_QUEUED = 8
COMMAND_MAX_AGE = 120

SOCKET_PATH = os.environ.get("OWNERGATE_SOCKET", "/run/ownergate/gate.sock")
DEV_USER = os.environ.get("OWNERGATE_DEV_USER", "dev")


class Gate:
    def __init__(self, telegram, box, owner_id, clock=time.time, resource_probe=probe_resources):
        self.telegram = telegram
        self.box = box
        self.owner_id = owner_id
        self.clock = clock
        self.resource_probe = resource_probe
        self.mutex = threading.RLock()
        self.gui_lock = threading.Lock()
        self.pending = {}
        self.queue = []
        self.grants = {}
        self.opened = None
        self.gui_active = False
        self.owner_until = 0
        self.states = {}
        self.cards = {}
        self.password = ""
        self.warned = False
        self._pending_gui_warm = False
        self.messenger = CardMessenger(telegram, owner_id, self.cards, STATE_DIR / "open_card")

    @property
    def open_card(self):
        return self.messenger.open_card

    @open_card.setter
    def open_card(self, path):
        self.messenger.open_card = path

    @property
    def deadline(self):
        """When the account locks, or None while it is locked."""
        if self.opened is None:
            return None
        candidates = [self.owner_until, *(grant["until"] for grant in self.grants.values())]
        return min(max(candidates), self.opened + MAX_OPEN_SECONDS)

    def _used_weight(self):
        return sum(g["weight"] for g in self.grants.values())

    def _active_browsers(self):
        return sum(1 for g in self.grants.values() if g["tier"] == "browser")

    def _budget_snapshot(self):
        m = self.resource_probe()
        return {**m, **compute_budget(m)}

    def _admission_blocker(self, tier, snap):
        if not self.grants:
            return None
        if tier == "browser" and self._active_browsers() >= snap["max_browser"]:
            return "browser"
        if len(self.grants) >= min(snap["max_active"], MAX_ACTIVE_HARD):
            return "capacity"
        return "weight" if self._used_weight() + TIER_WEIGHT[tier] > snap["budget_weight"] else None

    def tell(self, text, rows=()):
        return self.messenger.tell(text, rows)

    def try_tell(self, text, rows=()):
        return self.messenger.try_tell(text, rows)

    def _mark(self, task_id, icon, line, rows=()):
        self.messenger.mark(task_id, icon, line, rows)

    def _flush_gui_warm(self):
        with self.mutex:
            need, self._pending_gui_warm = self._pending_gui_warm, False
        if need:
            self._ensure_gui()

    def _ensure_gui(self):
        """Start VNC + desktop + Chrome lazily. Never call while holding self.mutex."""
        with self.gui_lock:
            with self.mutex:
                if self.opened is None:
                    return False
                if self.gui_active and self.password:
                    return True
                epoch = self.opened
            try:
                password = self.box.start_gui()
            except Exception as error:
                log(f"gui start failed: {type(error).__name__}")
                return False
            with self.mutex:
                if self.opened != epoch:
                    return False
                self.password, self.gui_active = password, True
                log("desktop GUI started lazily")
                return True

    def _show_desktop(self):
        if not self._ensure_gui():
            self.try_tell("⚠️ 电脑画面启动失败，请稍后重试")
            return
        self.messenger.show_desktop(self.password, self.box)

    def _remove_open_card(self):
        self.messenger.remove_open_card()

    # --- requests from the dev account -----------------------------------------

    def request(self, fields, tier=None):
        for name, (_, longest) in FIELDS.items():
            problem = text_problem(name, fields.get(name), longest)
            if problem:
                return {"error": problem}
        resolved_tier = infer_tier(fields, tier)
        with self.mutex:
            self._expire_pending()
            self._expire_queue()
            if len(self.pending) >= MAX_PENDING:
                return {"error": f"{MAX_PENDING} requests are already waiting for the Owner"}
            if len(self.queue) >= MAX_QUEUED:
                return {"error": f"{MAX_QUEUED} approved tasks are already queued"}
            task_id = secrets.token_hex(8)
            nonce = secrets.token_urlsafe(16)
            self.pending[task_id] = {"nonce": nonce, "at": self.clock(), "tier": resolved_tier}
            title, details, card_text, card_rows = format_request_card(
                task_id, fields, TIER_LABEL[resolved_tier], nonce
            )
            try:
                sent = self.tell(card_text, card_rows)
            except Exception as error:
                del self.pending[task_id]
                log(f"card not sent: {type(error).__name__}")
                return {"error": "the Telegram card could not be sent"}
            self.states[task_id] = "waiting"
            if sent and sent.get("message_id"):
                self.cards[task_id] = {
                    "message_id": sent["message_id"],
                    "title": title,
                    "details": details,
                    "tier": resolved_tier,
                }
            log(f"request {task_id}: card sent ({resolved_tier})")
            return {"id": task_id, "state": "waiting", "tier": resolved_tier}

    def status(self, task_id=None):
        with self.mutex:
            self._expire_pending()
            self._expire_queue()
            if task_id:
                info = {"id": task_id, "state": self.states.get(task_id, "unknown")}
                if task_id in self.grants:
                    info["tier"] = self.grants[task_id]["tier"]
                else:
                    for idx, item in enumerate(self.queue):
                        if item["id"] == task_id:
                            info["tier"] = item["tier"]
                            info["queue_position"] = idx + 1
                            break
                return info
            snap = self._budget_snapshot()
            return {
                "unlocked": self.opened is not None, "gui_active": self.gui_active,
                "waiting": len(self.pending), "queued": len(self.queue), "open": len(self.grants),
                "used_weight": self._used_weight(), "budget_weight": snap["budget_weight"],
                "max_active": snap["max_active"], "pressure": snap["pressure"],
                "mem_avail_mb": snap["mem_avail_mb"], "box_headroom_mb": snap["box_headroom_mb"],
                "psi_full_avg10": snap["psi_full_avg10"],
            }

    def allows(self, task_id):
        with self.mutex:
            return task_id in self.grants and self.clock() < self.grants[task_id]["until"]

    def begin_command(self, task_id, argv):
        needs_gui = command_needs_gui(argv)
        with self.mutex:
            if not self.allows(task_id):
                return False, "not approved or already locked"
            grant = self.grants[task_id]
            if needs_gui and grant["tier"] == "cli":
                snap = self._budget_snapshot()
                extra_weight = TIER_WEIGHT["browser"] - grant["weight"]
                if len(self.grants) > 1:
                    if self._active_browsers() >= snap["max_browser"]:
                        return False, "browser task limit reached; wait or request with --tier browser"
                    if self._used_weight() + extra_weight > snap["budget_weight"]:
                        return False, "resource budget full for browser upgrade; retry shortly or use --tier browser"
                grant["tier"] = "browser"
                grant["weight"] = TIER_WEIGHT["browser"]
            grant["commands"] += 1
            grant["active_cmds"] += 1
            grant["last_active"] = self.clock()
            log(f"task {task_id[:6]}: {os.path.basename(argv[0])[:40]}")
        if needs_gui and not self._ensure_gui():
            self.end_command(task_id)
            return False, "desktop GUI failed to start"
        return True, None

    def end_command(self, task_id):
        with self.mutex:
            grant = self.grants.get(task_id)
            if grant:
                grant["active_cmds"] = max(0, grant["active_cmds"] - 1)
                grant["last_active"] = self.clock()

    def finish(self, task_id, result=None):
        if result is not None:
            problem = text_problem("result", result, MAX_RESULT)
            if problem:
                return {"error": problem}
        with self.mutex:
            if not self.allows(task_id):
                return {"error": "not approved or already locked"}
            self._end(task_id, "已完成" + (f"：{result.strip()}" if result else ""), "✅")
            status = self.status(task_id)
        self._flush_gui_warm()
        return status

    def _end(self, task_id, reason, icon="🔒"):
        if len(self.grants) == 1 and not self.queue and self.clock() >= self.owner_until:
            self.lock(reason, icon)
            return
        grant = self.grants.pop(task_id, None)
        if grant is None:
            return
        commands = grant["commands"]
        self.states[task_id] = "locked"
        try:
            ended = self.box.end_task(task_id)
        except Exception as error:
            log(f"task {task_id[:6]}: {type(error).__name__}")
            ended = False
        if not ended:
            self.lock("有任务的程序停不下来，已全部上锁")
            return
        log(f"task {task_id[:6]}: ended")
        self._mark(task_id, icon, f"{reason}（{commands} 条命令）")
        self._promote_queue()
        if not self.grants and not self.queue and self.clock() >= self.owner_until:
            self.lock("")

    def _cancel_queued(self, task_id, reason="你已取消排队", icon="⏹"):
        idx = next((i for i, item in enumerate(self.queue) if item["id"] == task_id), None)
        if idx is None:
            return False
        self.queue.pop(idx)
        self.states[task_id] = "denied"
        log(f"request {task_id}: cancelled from queue")
        self._mark(task_id, icon, reason)
        self._refresh_queue_cards()
        self._promote_queue()
        if not self.grants and not self.queue and self.opened is not None and self.clock() >= self.owner_until:
            self.lock("")
        return True

    def _expire_pending(self):
        for task_id, job in list(self.pending.items()):
            if self.clock() - job["at"] > REQUEST_TTL:
                self.states[task_id] = "expired"
                del self.pending[task_id]
                self._mark(task_id, "⌛", "已过期，没有授权")

    def _expire_queue(self):
        changed = False
        now = self.clock()
        for item in list(self.queue):
            if now - item["approved_at"] > QUEUE_TTL:
                self.queue.remove(item)
                self.states[item["id"]] = "expired"
                log(f"request {item['id']}: expired in queue")
                self._mark(item["id"], "⌛", "排队超过 2 小时未启动，已自动取消")
                changed = True
        if changed:
            self._refresh_queue_cards()

    def _refresh_queue_cards(self):
        for idx, item in enumerate(self.queue):
            if item.get("shown_ahead") == idx:
                continue
            item["shown_ahead"] = idx
            line = format_queue_line(idx, TIER_LABEL[item["tier"]])
            self._mark(item["id"], "⏳", line, [[("⏹ 取消排队", f"stop:{item['id']}")]])

    def _promote_queue(self):
        self._expire_queue()
        if not self.queue:
            return
        snap = self._budget_snapshot()
        promoted = False
        idx = 0
        while idx < len(self.queue):
            item = self.queue[idx]
            blocker = self._admission_blocker(item["tier"], snap)
            if blocker is None:
                self.queue.pop(idx)
                promoted = True
                if not self._approve(item["id"], item["tier"]):
                    break
                if self.queue:
                    snap = self._budget_snapshot()
                continue
            if blocker == "browser":
                idx += 1
                continue
            break
        if promoted:
            self._refresh_queue_cards()

    # --- decisions from the Owner ----------------------------------------------

    def handle_update(self, update):
        query = update.get("callback_query")
        if query:
            if query.get("from", {}).get("id") == self.owner_id:
                self._handle_tap(query)
            return
        message = update.get("message") or {}
        sender = message.get("from", {}).get("id")
        if sender != self.owner_id or message.get("chat", {}).get("id") != self.owner_id:
            return
        if self.clock() - message.get("date", 0) > COMMAND_MAX_AGE:
            return
        command = (message.get("text") or "").strip().split("@")[0]
        if command == "/unlock":
            self._unlock_desktop()
        elif command == "/lock":
            if self.lock("你已停止"):
                self.try_tell("🔒 已上锁")
        elif command in ("/status", "/start"):
            self.try_tell(self._describe())

    def _describe(self):
        with self.mutex:
            return format_status_text(
                self._budget_snapshot(), self._used_weight(), self.deadline, self.clock(),
                self.gui_active, self.grants, self.queue, self.cards, TIER_LABEL,
            )

    def _dispatch_tap(self, action, value):
        self._expire_pending()
        self._expire_queue()
        if action == "lock":
            return ("已上锁" if self.lock("你已停止") else "还没停下来，会继续重试"), False
        if action == "stop" and value in self.grants:
            self._end(value, "你已停止")
            return "已停止", False
        if action == "stop" and any(item["id"] == value for item in self.queue):
            self._cancel_queued(value)
            return "已取消排队", False
        if action == "desk" and value in self.grants:
            return "画面在最新一条消息里", True
        return self._decide(action, value), False

    def _handle_tap(self, query):
        action, _, value = (query.get("data") or "").partition(":")
        with self.mutex:
            reply, want_desktop = self._dispatch_tap(action, value)
        if want_desktop:
            self._show_desktop()
        else:
            self._flush_gui_warm()
        try:
            self.telegram.call("answerCallbackQuery", callback_query_id=query["id"], text=reply or "这张卡片已失效")
            message = query.get("message") or {}
            if reply is None and message.get("message_id"):
                self.telegram.call(
                    "editMessageReplyMarkup", chat_id=self.owner_id, message_id=message["message_id"]
                )
        except Exception as error:
            log(f"card update failed: {type(error).__name__}")

    def _decide(self, action, nonce):
        task_id = next(
            (key for key, job in self.pending.items() if secrets.compare_digest(nonce.encode(), job["nonce"].encode())),
            None,
        )
        if task_id is None:
            return None
        tier = self.pending.pop(task_id)["tier"]
        if action != "yes":
            self.states[task_id] = "denied"
            log(f"request {task_id}: denied")
            self._mark(task_id, "❌", "已拒绝")
            return "已拒绝"
        snap = self._budget_snapshot()
        if not self.queue and self._admission_blocker(tier, snap) is None:
            return "已同意" if self._approve(task_id, tier) else "解锁失败"
        if len(self.queue) >= MAX_QUEUED:
            self.states[task_id] = "failed"
            self._mark(task_id, "⚠️", f"排队已满（已有 {MAX_QUEUED} 个等待），AI 之后会重新申请")
            return "排队已满，没有打开"
        self.queue.append({"id": task_id, "tier": tier, "approved_at": self.clock(), "shown_ahead": -1})
        self.states[task_id] = "queued"
        log(f"request {task_id}: approved and queued ({tier}, queue={len(self.queue)})")
        self._promote_queue()
        if task_id in self.grants:
            return "已同意"
        self._refresh_queue_cards()
        return "已同意，排队等待空位"

    def _approve(self, task_id, tier):
        log(f"request {task_id}: approved ({tier})")
        if self.opened is None and not self._open():
            self.states[task_id] = "failed"
            self._mark(task_id, "⚠️", "解锁失败，AI 之后会重新申请")
            return False
        if tier == "browser" and not self.gui_active:
            self._pending_gui_warm = True
        now = self.clock()
        self.grants[task_id] = {
            "until": min(now + UNLOCK_SECONDS, self.opened + MAX_OPEN_SECONDS),
            "commands": 0,
            "tier": tier,
            "weight": TIER_WEIGHT[tier],
            "last_active": now,
            "active_cmds": 0,
        }
        self.states[task_id] = "approved"
        self._mark(
            task_id,
            "🔓",
            f"使用中（{TIER_LABEL[tier]}），最长 1 小时",
            [[("🖥 看电脑画面", f"desk:{task_id}"), ("⏹ 停止", f"stop:{task_id}")]],
        )
        return True

    def _unlock_desktop(self):
        opened_ok = True
        with self.mutex:
            if self.opened is None:
                log("desktop unlocked by the Owner")
                if not self._open():
                    self.try_tell("⚠️ 解锁失败")
                    opened_ok = False
                else:
                    self.owner_until = self.clock() + UNLOCK_SECONDS
        if opened_ok:
            self._show_desktop()

    def _open(self):
        self.opened = self.clock()
        self.gui_active = False
        self.password = ""
        try:
            self.box.open()
        except Exception as error:
            log(f"unlock failed: {type(error).__name__}")
            self.lock("解锁失败")
            return False
        return True

    # --- locking ----------------------------------------------------------------

    def lock(self, reason, icon="🔒"):
        with self.mutex:
            ended, cancelled_queue = self.grants, self.queue
            for task_id in ended:
                self.states[task_id] = "locked"
            for item in cancelled_queue:
                self.states[item["id"]] = "locked"
            self.grants, self.queue, self.owner_until = {}, [], 0
            closed = self.box.close()
            self.opened = None if closed else self.clock() - MAX_OPEN_SECONDS
            self.gui_active = False
            log(f"locked: {closed}")
            if not closed:
                if not self.warned:
                    self.try_tell("⚠️ 上锁没有完成，仍有程序在运行，会继续重试。")
                self.warned = True
                return False
            if self.warned:
                self.try_tell("🔒 已上锁")
            self.password, self.warned = "", False
            self._remove_open_card()
            for task_id in [key for key in self.cards if self.states.get(key) == "locked"]:
                count = f"（{ended[task_id]['commands']} 条命令）" if task_id in ended else ""
                self._mark(task_id, icon, f"{reason or '已上锁'}{count}")
            return True

    def _reap_idle_grants(self, now):
        for task_id, grant in list(self.grants.items()):
            if grant["active_cmds"] != 0 or now - grant["last_active"] < IDLE_TIMEOUT_SECONDS:
                continue
            try:
                alive = self.box.task_alive(task_id)
            except Exception:
                alive = True
            if alive:
                grant["last_active"] = now - IDLE_TIMEOUT_SECONDS + 300
            else:
                log(f"task {task_id[:6]}: idle timeout")
                self._end(task_id, "超过 20 分钟无操作，已自动收口")

    def tick(self):
        with self.mutex:
            self.messenger.retry_edits()
            now = self.clock()
            self._expire_pending()
            self._expire_queue()
            if self.opened is not None:
                if now >= self.opened + MAX_OPEN_SECONDS:
                    self.lock("已达最长解锁时间")
                    return
                for task_id in [key for key, grant in self.grants.items() if now >= grant["until"]]:
                    if task_id in self.grants:
                        self._end(task_id, "时间到了")
                self._reap_idle_grants(now)
                if self.queue:
                    self._promote_queue()
                if self.opened is not None and not self.grants and not self.queue and now >= self.owner_until:
                    self.lock("时间到了")
                    return
            elif self.queue:
                self._promote_queue()
            if self.opened is None and self.box.processes():
                log("process found while locked")
                self.lock("")
        self._flush_gui_warm()


def main():
    os.umask(0o077)
    telegram = Telegram((CONFIG_DIR / "token").read_text().strip())
    if sys.argv[1:] == ["pair"]:
        return pair(telegram)
    owner_id = json.loads((CONFIG_DIR / "config.json").read_text())["owner_id"]
    gate = Gate(telegram, Box(), owner_id)
    gate.lock("")
    return serve_forever(gate, telegram, SOCKET_PATH, DEV_USER)


if __name__ == "__main__":
    sys.exit(main())
