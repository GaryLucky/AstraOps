"""Short-lived, thread-scoped WeChat decisions for existing permission requests."""
import json
import re
import secrets
import time
from dataclasses import dataclass

STALE = "审批编号无效、已过期或已处理。回复「待审批」查看当前请求。"
DECISION = re.compile(r"(?:/)?(同意|允许|批准|拒绝|approve|deny)\s+([0-9a-f]{8})", re.I)
SECRET = re.compile(r"password|token|api.?key|secret|authorization|cookie|密码|密钥|•••|已截断", re.I)


@dataclass
class Ticket:
    key: str
    worker: bool
    expires: float
    notice: str
    web_only: bool


class WeixinApprovals:
    def __init__(self):
        self.tickets: dict[str, Ticket] = {}

    def sync(self, cards, *, repeat=False):
        current = {(worker, key) for worker, key, _ in cards}
        now = time.monotonic()
        self.tickets = {code: t for code, t in self.tickets.items()
                        if (t.worker, t.key) in current and (not repeat or now < t.expires)}
        notices = []
        for worker, key, card in cards:
            existing = next((t for t in self.tickets.values() if (t.worker, t.key) == (worker, key)), None)
            if existing:
                if repeat:
                    notices.append(existing.notice)
                continue
            code = secrets.token_hex(4).upper()
            while code in self.tickets:
                code = secrets.token_hex(4).upper()
            detail = json.dumps({"执行者": card.get("actor"), "工具": card["tool"],
                                 "参数": card.get("args", {})}, ensure_ascii=False)
            web_only = bool(card.get("sensitive") or len(detail) > 1200 or SECRET.search(detail))
            if web_only:
                notice = "【权限审批】请求涉及敏感信息或内容过长，请在工作台查看详情并审批。"
            else:
                notice = (f"【权限审批 · 仅本次】\n{detail}\n"
                          f"请核对操作，10 分钟内回复「同意 {code}」或「拒绝 {code}」。")
            self.tickets[code] = Ticket(key, worker, now + 600, notice, web_only)
            notices.append(notice)
        return notices

    def lookup(self, code):
        ticket = self.tickets.get(code.upper())
        if ticket and not ticket.web_only and time.monotonic() < ticket.expires:
            return ticket
        return None
