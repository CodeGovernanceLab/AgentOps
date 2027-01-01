"""Telegram card rendering and delivery helpers for OwnerGate."""

import html

from transport import CONFIG_DIR, FIELDS, STATE_DIR, build_message, log


def format_request_card(task_id, fields, tier_label, nonce):
    clean = {name: html.escape(fields[name].strip()) for name in FIELDS}
    details = "\n".join(f"<b>{label}</b>：{clean[name]}" for name, (label, _) in FIELDS.items() if label)
    text = f"🔐 <b>{clean['title']}</b>\n等你决定 · 编号 {task_id[:6]} · {tier_label}\n\n{details}"
    rows = [[("✅ 同意 1 小时", f"yes:{nonce}"), ("❌ 拒绝", f"deny:{nonce}")]]
    return clean["title"], details, text, rows


def format_desktop_card(password, web_url, address):
    text = f"🖥 <b>电脑画面</b>\n密码：<code>{password}</code>（点一下可复制）"
    rows = []
    if web_url:
        rows.append([("🖥 打开画面", f"{web_url}#password={password}")])
    elif address:
        text += f"\nhttp://{address}:6080/vnc.html?autoconnect=true&amp;resize=scale"
    if address:
        text += f"\n<blockquote expandable>打不开时用 VNC（先开 Tailscale）：{address}:5901</blockquote>"
    elif not web_url:
        text += "\nTailscale 还没连上，暂时看不到画面。"
    rows.append([("🔒 全部停止并上锁", "lock:")])
    return text, rows


def format_queue_line(ahead, tier_label):
    if ahead > 0:
        return f"已批准，排队中（前面还有 {ahead} 个任务 · {tier_label}），有空位会自动启动"
    return f"已批准，等待资源释放后自动启动（{tier_label}）"


def format_status_text(snap, used_weight, deadline, now, gui_active, grants, queue, cards, tier_labels):
    pressure_cn = {"low": "充裕", "medium": "中等", "high": "紧张"}[snap["pressure"]]
    res_line = (
        f"资源：{pressure_cn}（可用内存 {snap['mem_avail_mb']}M，并发额度 "
        f"{used_weight}/{snap['budget_weight']}，上限 {snap['max_active']}）"
    )
    if not deadline:
        return f"🔒 已上锁\n{res_line}\n/unlock 打开电脑画面 1 小时"
    minutes = max(1, int((deadline - now) / 60))
    names = "".join(
        f"\n· {cards[key]['title']}（{tier_labels[grant['tier']]}）"
        for key, grant in grants.items()
        if key in cards
    )
    queued = "".join(
        f"\n· [排队] {cards[item['id']]['title']}（{tier_labels[item['tier']]}）"
        for item in queue
        if item["id"] in cards
    )
    gui_tag = "桌面已开" if gui_active else "纯命令模式（按需开桌面）"
    return f"🔓 使用中（{gui_tag}），还剩约 {minutes} 分钟\n{res_line}{names}{queued}\n/lock 全部停止并上锁"


EDIT_ATTEMPTS = 20


class CardMessenger:
    """Sends, edits, and cleans up Owner Telegram cards."""

    def __init__(self, telegram, owner_id, cards, open_card=None):
        self.telegram = telegram
        self.owner_id = owner_id
        self.cards = cards
        self.open_card = open_card or (STATE_DIR / "open_card")
        self.unsent = {}

    def tell(self, text, rows=()):
        return self.telegram.call("sendMessage", **build_message(self.owner_id, text, rows))

    def try_tell(self, text, rows=()):
        try:
            return (self.tell(text, rows) or {}).get("message_id")
        except Exception as error:
            log(f"telegram send failed: {type(error).__name__}")

    def mark(self, task_id, icon, line, rows=()):
        card = self.cards.get(task_id) if rows else self.cards.pop(task_id, None)
        if not card:
            return
        details = card["details"] if rows else f"<blockquote expandable>{card['details']}</blockquote>"
        text = f"{icon} <b>{card['title']}</b>\n{html.escape(line)}\n\n{details}"
        self._edit(card["message_id"], build_message(self.owner_id, text, rows), EDIT_ATTEMPTS)

    def _edit(self, message_id, message, attempts, timeout=15):
        """Show the newest text of a card; a lost edit is kept for retry_edits."""
        self.unsent.pop(message_id, None)
        try:
            self.telegram.call("editMessageText", timeout=timeout, message_id=message_id, **message)
        except Exception as error:
            log(f"telegram edit failed: {type(error).__name__}")
            # 400 means that Telegram will never take this edit.
            if getattr(error, "code", None) != 400 and attempts > 1:
                self.unsent[message_id] = (message, attempts - 1)

    def retry_edits(self):
        """Send one lost edit again, so that a card does not keep an old state."""
        if self.unsent:
            message_id, (message, attempts) = next(iter(self.unsent.items()))
            self._edit(message_id, message, attempts, timeout=5)

    def remove_open_card(self):
        try:
            message_id = int(self.open_card.read_text())
            self.open_card.unlink()
        except (OSError, ValueError):
            return
        try:
            self.telegram.call("deleteMessage", chat_id=self.owner_id, message_id=message_id)
        except Exception as error:
            log(f"telegram delete failed: {type(error).__name__}")

    def show_desktop(self, password, box):
        self.remove_open_card()
        web_url = address = ""
        try:
            web_url = (CONFIG_DIR / "web_url").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        try:
            address = box.address()
        except Exception as error:
            log(f"no address: {type(error).__name__}")
        text, rows = format_desktop_card(password, web_url, address)
        message_id = self.try_tell(text, rows)
        if message_id:
            self.open_card.write_text(str(message_id))
