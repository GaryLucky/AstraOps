"""Ephemeral web pairing for the workspace's personal WeChat alert recipient."""
import asyncio
import base64
from importlib import import_module
from pathlib import Path
import secrets
import time
from typing import Literal

from pydantic import BaseModel, Field

from ...core.errors import APIError

bridge = import_module("backend.app.agent.skills.group-bot.scripts.weixin_bridge")


class PairRequest(BaseModel):
    action: Literal["open", "rebind", "poll", "cancel"]
    attempt: str = Field(default="", max_length=64)
    code: str = Field(default="", pattern=r"^[0-9]{0,12}$")


def _qr_image(pairing) -> str:
    import qrcode
    from qrcode.image.svg import SvgPathFillImage

    image = qrcode.make(pairing.start(), image_factory=SvgPathFillImage)
    return "data:image/svg+xml;base64," + base64.b64encode(image.to_string()).decode("ascii")


class WeixinBinding:
    """Only the current attempt may commit credentials after an iLink long poll."""

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self._reset()

    def _reset(self):
        self.attempt = ""
        self.pairing = None
        self.deadline = 0
        self.polling = False

    @property
    def active(self):
        return self.pairing is not None and (not self.attempt or time.monotonic() < self.deadline)

    async def handle(self, body: PairRequest) -> dict:
        try:
            if body.action in ("open", "rebind"):
                return await self._open(body.action == "rebind")
            if not self.attempt or body.attempt != self.attempt:
                return {"status": "expired"}
            if body.action == "cancel" or time.monotonic() >= self.deadline:
                self._reset()
                return {"status": "expired"}
            if self.polling:
                raise APIError(409, "WEIXIN_BUSY", "正在等待微信确认。")
            self.polling = True
            try:
                return await self._poll(body.code)
            finally:
                if body.attempt == self.attempt:
                    self.polling = False
        except ImportError:
            raise APIError(503, "QR_UNAVAILABLE", "请在后端环境安装 qrcode 依赖。") from None
        except bridge.BridgeError as exc:
            raise APIError(502, "WEIXIN_ERROR", str(exc)) from None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise APIError(502, "WEIXIN_INVALID", "无法读取微信绑定信息，请重新扫码。") from None

    async def _open(self, rebind: bool) -> dict:
        self._reset()
        pairing = bridge.Pairing()
        image = None
        if not rebind and bridge.state_path(self.workspace).is_file():
            pairing.state = bridge.load_state(self.workspace)
            if pairing.state.get("context"):
                return {"status": "ready"}
            pairing.status = "message"
        else:
            self.pairing = pairing
            try:
                image = await asyncio.to_thread(_qr_image, pairing)
            except BaseException:
                if self.pairing is pairing:
                    self._reset()
                raise
            if self.pairing is not pairing:
                return {"status": "expired"}
        self.pairing = pairing
        self.attempt = secrets.token_urlsafe(24)
        self.deadline = time.monotonic() + (180 if image else 90)
        return {"status": pairing.status, "attempt": self.attempt, "image": image}

    async def _poll(self, code: str) -> dict:
        pairing = self.pairing
        checking_messages = pairing.status == "message"
        if checking_messages:
            ready = await asyncio.to_thread(bridge.poll_message, pairing.state)
            if ready:
                pairing.status = "ready"
        else:
            if (pairing.status == "verify") != bool(code):
                raise APIError(422, "WEIXIN_CODE", "请按微信提示在绑定卡片中输入验证码。")
            await asyncio.to_thread(pairing.poll, code)
        if self.pairing is not pairing:
            return {"status": "expired"}
        if time.monotonic() >= self.deadline:
            self._reset()
            return {"status": "expired"}
        if pairing.state:
            bridge.save_state(pairing.state, self.workspace)
            if not checking_messages:
                self.deadline = time.monotonic() + 90
        status = pairing.status
        if status in ("expired", "ready"):
            self._reset()
        return {"status": status}
