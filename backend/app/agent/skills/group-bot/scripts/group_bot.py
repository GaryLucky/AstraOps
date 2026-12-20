"""Send a text alert through the group-bot skill."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

CHANNELS = ("feishu", "wecom", "weixin")


class DeliveryError(Exception):
    def __init__(self, message, retryable=False):
        super().__init__(message)
        self.retryable = retryable


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def payload(channel, text):
    if channel not in CHANNELS or not text.strip():
        raise DeliveryError("Choose a supported channel and non-empty text")
    limit = 2048 if channel == "wecom" else 16000
    if len(text.encode("utf-8")) > limit:
        raise DeliveryError(f"Message exceeds {limit} UTF-8 bytes")
    if channel == "weixin":
        return {"text": text}
    if channel == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    data = {"msg_type": "text", "content": {"text": text}}
    secret = os.getenv("ASTRAOPS_FEISHU_SECRET")
    if secret:
        ts = str(int(time.time()))
        digest = hmac.digest(f"{ts}\n{secret}".encode(), b"", hashlib.sha256)
        data.update(timestamp=ts, sign=base64.b64encode(digest).decode("ascii"))
    return data


def deliver_weixin(text):
    spec = spec_from_file_location("astraops_weixin_bridge", Path(__file__).with_name("weixin_bridge.py"))
    bridge = module_from_spec(spec)
    spec.loader.exec_module(bridge)
    try:
        bridge.send(text)
    except bridge.BridgeError as exc:
        raise DeliveryError(str(exc)) from None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise DeliveryError("微信桥接配置无法读取，请重新运行 bind。") from None
    return {"channel": "weixin", "status": "accepted"}


def deliver(channel, text):
    data = payload(channel, text)
    if channel == "weixin":
        return deliver_weixin(text)
    key = f"ASTRAOPS_{channel.upper()}_WEBHOOK"
    url = os.getenv(key, "")
    try:
        parts = urlsplit(url)
        local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "::1", "localhost")
        if parts.port == 0 or any(c.isspace() for c in url):
            raise ValueError
    except ValueError:
        raise DeliveryError(f"Invalid webhook URL in {key}") from None
    if not parts.hostname or parts.username or parts.password or (not local and parts.scheme != "https"):
        raise DeliveryError(f"Set {key} to the group HTTPS webhook")
    req = Request(url, data=json.dumps(data, ensure_ascii=False).encode("utf-8"),
                  headers={"Content-Type": "application/json; charset=utf-8"}, method="POST")
    try:
        with build_opener(NoRedirect()).open(req, timeout=5) as response:
            raw = response.read(16385)
    except HTTPError as exc:
        raise DeliveryError(f"HTTP {exc.code}", exc.code == 429 or exc.code >= 500) from None
    except (OSError, URLError) as exc:
        raise DeliveryError(f"Transport failure ({type(exc).__name__})", True) from None
    try:
        reply = json.loads(raw)
        if not isinstance(reply, dict):
            raise ValueError
        code = reply.get("errcode") if channel == "wecom" else reply.get("code", reply.get("StatusCode"))
        if type(code) is not int:
            raise ValueError
    except (ValueError, UnicodeError):
        raise DeliveryError("Unrecognized webhook acknowledgement") from None
    if code:
        raise DeliveryError(f"Provider rejected message (code={code})", code in (45009, 9499, 11232))
    return {"channel": channel, "status": "accepted"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", choices=CHANNELS)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--text")
    group.add_argument("--file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        text = args.text if args.file is None else args.file.read_text(encoding="utf-8-sig")
        if args.dry_run:
            payload(args.channel, text)
            result = {"channel": args.channel, "status": "preview", "text": text}
        else:
            result = deliver(args.channel, text)
        print(json.dumps(result))
    except (DeliveryError, OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
