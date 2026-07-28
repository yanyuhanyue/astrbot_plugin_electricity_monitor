"""PROTOTYPE: test the official ymCode flow without touching plugin credentials."""

from __future__ import annotations

import argparse
import html
import io
import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import qrcode
import qrcode.image.svg

from state_machine import ProbeState, new_state, transition


AUTH_ENDPOINT = "https://auth.xiaofubao.com/authoriz/getCodeV2"
APPLICATION_BASE = "https://application.xiaofubao.com"
YM_APP_ID = "1810181825222034"


class ProbeRuntime:
    def __init__(
        self,
        *,
        public_base: str,
        ttl_seconds: int,
        room: dict[str, str],
    ):
        self.public_base = public_base.rstrip("/")
        self.ttl_seconds = ttl_seconds
        self.room = room
        self.lock = threading.RLock()
        self.authorization_code = ""
        self.callback_context: dict[str, str] = {}
        self.state = self._fresh_state()

    def _fresh_state(self) -> ProbeState:
        now = int(time.time())
        return new_state(
            token=secrets.token_urlsafe(24),
            now=now,
            ttl_seconds=self.ttl_seconds,
        )

    def reset(self) -> None:
        with self.lock:
            self.authorization_code = ""
            self.callback_context = {}
            self.state = self._fresh_state()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            self.state = transition(self.state, "tick", now=int(time.time()))
            data = self.state.as_dict()
            data["probe_url"] = self.probe_url()
            data["authorization_url"] = self.authorization_url()
            data["seconds_remaining"] = max(
                0,
                self.state.expires_at - int(time.time()),
            )
            return data

    def probe_url(self) -> str:
        return f"{self.public_base}/probe/{self.state.token}"

    def callback_url(self) -> str:
        return f"{self.public_base}/callback/{self.state.token}"

    def authorization_url(self) -> str:
        query = urllib.parse.urlencode(
            {
                "bindSkip": "1",
                "authType": "2",
                "ymAppId": YM_APP_ID,
                "callbackUrl": self.callback_url(),
            }
        )
        return f"{AUTH_ENDPOINT}?{query}"

    def receive_callback(
        self,
        token: str,
        callback_params: dict[str, list[str]],
    ) -> bool:
        with self.lock:
            self.state = transition(self.state, "tick", now=int(time.time()))
            if token != self.state.token or self.state.phase != "waiting_scan":
                return False
            code = str(
                (
                    callback_params.get("ymCode")
                    or callback_params.get("code")
                    or [""]
                )[0]
            )
            self.authorization_code = code
            self.callback_context = {
                key: str(values[0] if values else "")
                for key, values in callback_params.items()
                if key in {"authType", "platform", "schoolCode"}
            }
            self.state = transition(
                self.state,
                "callback",
                now=int(time.time()),
                has_authorization_code=bool(code),
                callback_fields=", ".join(sorted(callback_params)),
            )
            if not code:
                self.state = transition(
                    self.state,
                    "exchange_failed",
                    now=int(time.time()),
                    result="官方回调未携带 ymCode。",
                )
                return True
            worker = threading.Thread(target=self._exchange, daemon=True)
            worker.start()
            return True

    def _exchange(self) -> None:
        with self.lock:
            self.state = transition(
                self.state,
                "exchange_started",
                now=int(time.time()),
            )
            code = self.authorization_code
            callback_context = dict(self.callback_context)
        try:
            cookie, room_verified = exchange_authorization(
                code,
                self.room,
                callback_context,
            )
        except Exception as exc:
            safe_message = str(exc).replace(code, "[REDACTED]")
            with self.lock:
                self.authorization_code = ""
                self.callback_context = {}
                self.state = transition(
                    self.state,
                    "exchange_failed",
                    now=int(time.time()),
                    result=f"授权交换失败：{safe_message}",
                )
            return
        with self.lock:
            self.authorization_code = ""
            self.callback_context = {}
            self.state = transition(
                self.state,
                "exchange_succeeded",
                now=int(time.time()),
                masked_cookie=mask_cookie(cookie),
                room_verified=room_verified,
                result=(
                    "已取得临时 shiroJID，并成功验证寝室电量接口。"
                    if room_verified
                    else "已取得临时 shiroJID；本次未配置寝室验证参数。"
                ),
            )


def exchange_authorization(
    authorization_code: str,
    room: dict[str, str],
    callback_context: dict[str, str] | None = None,
) -> tuple[str, bool]:
    callback_context = callback_context or {}
    cookies = CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(cookies)
    )
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
            "Chrome/120.0 Mobile Safari/537.36 YUNMA_APP"
        ),
        "Accept": "application/json",
    }
    opener.open(
        urllib.request.Request(
            f"{APPLICATION_BASE}/app",
            headers=headers,
        ),
        timeout=15,
    ).read(1)
    payload = urllib.parse.urlencode(
        {
            "code": authorization_code,
            "userId": "",
            "schoolCode": callback_context.get("schoolCode", ""),
            "authType": callback_context.get("authType", "2"),
            "platform": callback_context.get("platform", ""),
        }
    ).encode()
    request = urllib.request.Request(
        f"{APPLICATION_BASE}/app/login/getUser4Authorize",
        data=payload,
        headers={
            **headers,
            "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
        },
        method="POST",
    )
    with opener.open(request, timeout=20) as response:
        result = json.loads(response.read().decode("utf-8"))
    if result.get("success") is not True:
        message = str(result.get("message") or "官方拒绝了授权码。")
        raise RuntimeError(message)
    shiro_jid = next(
        (
            cookie.value
            for cookie in cookies
            if cookie.name == "shiroJID" and cookie.value
        ),
        "",
    )
    if not shiro_jid:
        raise RuntimeError("授权成功响应没有建立 shiroJID 会话。")
    if not all(room.values()):
        return shiro_jid, False

    query = urllib.parse.urlencode(
        {
            "platform": "YUNMA_APP",
            "areaId": room["area_id"],
            "buildingCode": room["building_code"],
            "floorCode": room["floor_code"],
            "roomCode": room["room_code"],
        }
    )
    verify_request = urllib.request.Request(
        f"{APPLICATION_BASE}/app/electric/queryRoomSurplus?{query}",
        data=b"",
        headers=headers,
        method="POST",
    )
    with opener.open(verify_request, timeout=20) as response:
        verification = json.loads(response.read().decode("utf-8"))
    if verification.get("success") is not True:
        message = str(verification.get("message") or "寝室电量验证失败。")
        raise RuntimeError(message)
    return shiro_jid, True


def mask_cookie(value: str) -> str:
    if len(value) <= 10:
        return "*" * len(value)
    return f"{value[:5]}…{value[-5:]}"


def qr_svg(value: str) -> bytes:
    image = qrcode.make(
        value,
        image_factory=qrcode.image.svg.SvgPathImage,
        box_size=8,
        border=3,
    )
    output = io.BytesIO()
    image.save(output)
    return output.getvalue()


def html_page(runtime: ProbeRuntime) -> bytes:
    state = runtime.snapshot()
    token_json = json.dumps(state["token"])
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>易校园扫码授权实验</title>
  <style>
    body {{ font-family: system-ui,sans-serif; max-width: 720px; margin: 32px auto;
      padding: 0 20px; color: #18181b; }}
    .card {{ border: 1px solid #e4e4e7; border-radius: 16px; padding: 24px; }}
    img {{ display: block; width: min(78vw, 360px); margin: 16px auto; }}
    table {{ width: 100%; border-collapse: collapse; }}
    th,td {{ border-top: 1px solid #e4e4e7; padding: 10px; text-align: left; }}
    th {{ width: 34%; color: #71717a; }}
    .warning {{ color: #b45309; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>易校园扫码授权实验</h1>
    <p class="warning">请使用易校园 App 内的扫一扫。探针不会保存或覆盖正式凭据。</p>
    <img src="/qr/{state['token']}.svg" alt="易校园授权二维码">
    <table>
      <tr><th>状态</th><td id="phase">{html.escape(state["phase"])}</td></tr>
      <tr><th>结果</th><td id="result">{html.escape(state["result"])}</td></tr>
      <tr><th>剩余秒数</th><td id="seconds_remaining">{state["seconds_remaining"]}</td></tr>
      <tr><th>回调字段</th><td id="callback_fields">{html.escape(state["callback_fields"] or "—")}</td></tr>
      <tr><th>临时 Cookie</th><td id="masked_cookie">{html.escape(state["masked_cookie"] or "—")}</td></tr>
      <tr><th>寝室接口验证</th><td id="room_verified">{state["room_verified"]}</td></tr>
    </table>
  </div>
  <script>
    const token = {token_json};
    async function refreshStatus() {{
      const response = await fetch(`/status/${{token}}`, {{cache: "no-store"}});
      if (!response.ok) return;
      const state = await response.json();
      for (const field of ["phase", "result", "seconds_remaining",
        "callback_fields", "masked_cookie", "room_verified"]) {{
        const node = document.getElementById(field);
        if (node) node.textContent = state[field] || (field.includes("cookie") || field.includes("fields") ? "—" : state[field]);
      }}
    }}
    setInterval(refreshStatus, 2000);
  </script>
</body>
</html>""".encode("utf-8")


class ProbeHandler(BaseHTTPRequestHandler):
    runtime: ProbeRuntime

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) == 2 and parts[0] == "probe":
            if parts[1] != self.runtime.state.token:
                return self.send_not_found()
            return self.send_bytes("text/html; charset=utf-8", html_page(self.runtime))
        if len(parts) == 2 and parts[0] == "qr":
            token = parts[1].removesuffix(".svg")
            if token != self.runtime.state.token:
                return self.send_not_found()
            return self.send_bytes(
                "image/svg+xml",
                qr_svg(self.runtime.authorization_url()),
            )
        if len(parts) == 2 and parts[0] == "status":
            if parts[1] != self.runtime.state.token:
                return self.send_not_found()
            body = json.dumps(
                self.runtime.snapshot(),
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8")
            return self.send_bytes("application/json; charset=utf-8", body)
        if len(parts) == 2 and parts[0] == "callback":
            query = urllib.parse.parse_qs(parsed.query)
            accepted = self.runtime.receive_callback(parts[1], query)
            message = (
                "回调已接收，可以关闭此页面并查看电脑上的实验状态。"
                if accepted
                else "实验链接无效、已使用或已过期。"
            )
            body = (
                "<!doctype html><meta charset='utf-8'>"
                f"<h2>{html.escape(message)}</h2>"
            ).encode("utf-8")
            return self.send_bytes("text/html; charset=utf-8", body)
        return self.send_not_found()

    def send_bytes(self, content_type: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_not_found(self) -> None:
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, _format: str, *_args: Any) -> None:
        return


def render_terminal(runtime: ProbeRuntime) -> None:
    state = runtime.snapshot()
    print("\033[2J\033[H", end="")
    print("\033[1mPROTOTYPE — 易校园扫码授权探针\033[0m")
    print(f"\033[1mphase\033[0m: {state['phase']}")
    print(f"\033[1mresult\033[0m: {state['result']}")
    print(f"\033[1mexpires_in\033[0m: {state['seconds_remaining']}s")
    print(f"\033[1mcallback_received\033[0m: {state['has_authorization_code']}")
    print(f"\033[1mcallback_fields\033[0m: {state['callback_fields'] or '—'}")
    print(f"\033[1mmasked_cookie\033[0m: {state['masked_cookie'] or '—'}")
    print(f"\033[1mroom_verified\033[0m: {state['room_verified']}")
    print(f"\n\033[2m实验页面：{state['probe_url']}\033[0m")
    print("\n[r] 生成新链接    [q] 退出    [Enter] 刷新")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=6190)
    parser.add_argument("--public-base", default="http://127.0.0.1:6190")
    parser.add_argument("--ttl", type=int, default=600)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--area-id", default="")
    parser.add_argument("--building-code", default="")
    parser.add_argument("--floor-code", default="")
    parser.add_argument("--room-code", default="")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    runtime = ProbeRuntime(
        public_base=args.public_base,
        ttl_seconds=max(60, args.ttl),
        room={
            "area_id": args.area_id,
            "building_code": args.building_code,
            "floor_code": args.floor_code,
            "room_code": args.room_code,
        },
    )
    ProbeHandler.runtime = runtime
    server = ThreadingHTTPServer((args.bind, args.port), ProbeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    if args.serve:
        state = runtime.snapshot()
        print(json.dumps({"probe_url": state["probe_url"]}, ensure_ascii=False))
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
        return
    try:
        while True:
            render_terminal(runtime)
            action = input().strip().casefold()
            if action == "q":
                break
            if action == "r":
                runtime.reset()
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
