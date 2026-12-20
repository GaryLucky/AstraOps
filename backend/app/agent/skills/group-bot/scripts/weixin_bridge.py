"""Pair a personal WeChat ClawBot and exchange messages over Tencent iLink."""
import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://ilinkai.weixin.qq.com"
VERSION = "3.0.1"


class BridgeError(Exception):
    pass


class BridgeTimeout(BridgeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def state_path(workspace=None):
    workspace = workspace or Path(os.getenv("ASTRAOPS_WEB_WORKSPACE") or Path.cwd())
    return workspace / ".agent" / "weixin-bridge.json"


def load_state(workspace=None):
    try:
        return json.loads(state_path(workspace).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BridgeError("先在聊天框输入 /weixin 或运行 weixin_bridge.py bind 扫码绑定。") from None


def save_state(state, workspace=None):
    path = state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def trusted_origin(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or not host.endswith((".weixin.qq.com", ".wechat.com"))
            or parsed.username is not None or parsed.port not in (None, 443)
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise BridgeError("微信接口返回了无法识别的服务地址。")
    return f"https://{host}"


def build_request(origin, endpoint, body=None, token=None):
    headers = {"iLink-App-Id": "bot", "iLink-App-ClientVersion": str(3 * 65536 + 1)}
    data = None
    if body is not None:
        uin = str(secrets.randbits(32)).encode("ascii")
        headers.update({
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "X-WECHAT-UIN": base64.b64encode(uin).decode("ascii"),
        })
        if token:
            headers["Authorization"] = "Bearer " + token
            body = {**body, "base_info": {"channel_version": VERSION, "bot_agent": "AstraOps"}}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return Request(trusted_origin(origin) + "/ilink/bot/" + endpoint, data=data, headers=headers)


def request(origin, endpoint, body=None, token=None, timeout=10):
    req = build_request(origin, endpoint, body, token)
    try:
        with build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise BridgeError(f"微信接口返回 HTTP {exc.code}。") from None
    except (OSError, URLError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
            raise BridgeTimeout("微信请求超时。若正在发送，请先检查微信会话再重试。") from None
        raise BridgeError("微信请求未取得回执。若正在发送，请先检查微信会话再重试。") from None
    except ValueError:
        raise BridgeError("微信返回了无法识别的回执。") from None
    return check_result(result)


def check_result(result):
    if not isinstance(result, dict):
        raise BridgeError("微信返回了无法识别的回执。")
    for field in ("ret", "errcode"):
        code = result.get(field, 0)
        if type(code) is not int or code != 0:
            if code == -14:
                raise BridgeError("微信授权已失效，请重新扫码绑定。")
            raise BridgeError(f"微信拒绝了请求，错误码 {code if type(code) is int else '未知'}。")
    return result


class Pairing:
    """One iLink login attempt. Callers control polling, presentation and persistence."""

    def __init__(self):
        self.origin = ORIGIN
        self.status = "waiting"
        self.state = None
        self.key = None

    def start(self):
        reply = request(ORIGIN, "get_bot_qrcode?bot_type=3", {"local_token_list": []})
        self.key = reply.get("qrcode")
        content = reply.get("qrcode_img_content")
        if not self.key or not isinstance(content, str) or not content:
            raise BridgeError("微信未返回有效的二维码。")
        return content

    def poll(self, code=""):
        query = {"qrcode": self.key}
        if code:
            query["verify_code"] = code
        try:
            reply = request(self.origin, "get_qrcode_status?" + urlencode(query), timeout=40)
        except BridgeTimeout:
            return
        status = reply.get("status", "")
        if status == "confirmed":
            token, owner = reply.get("bot_token"), reply.get("ilink_user_id")
            if not token or not owner:
                raise BridgeError("微信未返回有效的绑定凭据。")
            self.state = {"base_url": trusted_origin(reply.get("baseurl") or self.origin),
                          "token": token, "owner": owner}
            self.key = None
            self.status = "message"
        elif status == "scaned_but_redirect":
            self.origin = trusted_origin("https://" + reply["redirect_host"])
            self.status = "scanned"
        elif "need_verifycode" in status:
            self.status = "verify"
        elif status in ("expired", "verify_code_blocked", "binded_redirect"):
            self.status = "expired"
        elif status in ("wait", "scaned"):
            self.status = "waiting" if status == "wait" else "scanned"
        else:
            raise BridgeError("微信返回了无法识别的绑定状态。")


async def updates(client, state):
    """Cancellable long poll for the Web worker, using the CLI's iLink request format."""
    import httpx

    req = build_request(state["base_url"], "getupdates", {"get_updates_buf": state.get("cursor", "")},
                        state["token"])
    try:
        response = await client.post(req.full_url, headers=dict(req.header_items()), content=req.data,
                                     timeout=40, follow_redirects=False)
        response.raise_for_status()
        return check_result(response.json())
    except httpx.ReadTimeout:
        return {}
    except (httpx.HTTPError, ValueError):
        raise BridgeError("微信收信失败，请检查网络或重新扫码。") from None


def owner_messages(state, reply):
    for message in reply.get("msgs") or []:
        if (isinstance(message, dict) and message.get("from_user_id") == state["owner"]
                and message.get("message_type") == 1 and not message.get("group_id")
                and message.get("context_token")):
            yield message


def message_text(message):
    parts = []
    for item in message.get("item_list") or []:
        if isinstance(item, dict) and item.get("type") == 1:
            payload = item.get("text_item")
            text = payload.get("text") if isinstance(payload, dict) else None
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return "\n".join(parts)


def poll_message(state):
    try:
        reply = request(state["base_url"], "getupdates", {"get_updates_buf": state.get("cursor", "")},
                        state["token"], timeout=40)
    except BridgeTimeout:
        return False
    state["cursor"] = reply.get("get_updates_buf") or state.get("cursor", "")
    messages = list(owner_messages(state, reply))
    if not messages:
        return False
    state["context"] = messages[-1]["context_token"]
    return True


def bind():
    import qrcode

    pairing = Pairing()
    qr = qrcode.QRCode(border=2)
    qr.add_data(pairing.start())
    qr.print_ascii(invert=True)
    print("请用手机微信扫描二维码并确认绑定。", flush=True)
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        code = input("输入手机微信显示的验证码：").strip() if pairing.status == "verify" else ""
        pairing.poll(code)
        if pairing.state:
            save_state(pairing.state)
            print("绑定成功。请在微信 ClawBot 单聊发一条消息以完成收件人确认。", flush=True)
            refresh(pairing.state)
            return
        if pairing.status == "expired":
            raise BridgeError("微信未完成绑定，请重新运行 bind。")
        time.sleep(1)
    raise BridgeError("扫码等待超时，请重新运行 bind。")


def refresh(state):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        ready = poll_message(state)
        save_state(state)
        if ready:
            print("微信桥接已就绪。", flush=True)
            return
        time.sleep(1)
    raise BridgeError("还未收到绑定账号的单聊消息，请运行 refresh 后再从微信发一条消息。")


def send(text, state=None):
    if state is None:
        state = load_state()
    if not state.get("context"):
        raise BridgeError("请运行 weixin_bridge.py refresh，然后在 ClawBot 单聊发一条消息。")
    reply = request(state["base_url"], "sendmessage", {"msg": {
        "from_user_id": "", "to_user_id": state["owner"], "client_id": secrets.token_hex(16),
        "message_type": 2, "message_state": 2, "context_token": state["context"],
        "item_list": [{"type": 1, "text_item": {"text": text}}],
    }}, state["token"])
    if reply.get("ret") != 0 and reply.get("errcode") != 0:
        raise BridgeError("微信未返回明确的投递回执，请检查手机会话。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("bind", "refresh", "status"))
    args = parser.parse_args()
    try:
        if args.action == "bind":
            bind()
        else:
            state = load_state()
            if args.action == "refresh":
                refresh(state)
            else:
                print("微信桥接已就绪。" if state.get("context") else "已绑定，等待 ClawBot 单聊消息。")
    except ImportError:
        parser.exit(1, "请先安装依赖：python -m pip install qrcode\n")
    except (BridgeError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    except (ValueError, KeyError, TypeError, AttributeError):
        parser.exit(1, "微信配置或回执格式无效，请重新运行 bind。\n")


if __name__ == "__main__":
    main()
