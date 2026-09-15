"""Short-lived Yi Campus QR authorization flow."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import secrets
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import qrcode
import qrcode.image.svg
from aiohttp import web

from .models import RoomRef

AUTH_ENDPOINT = "https://auth.xiaofubao.com/authoriz/getCodeV2"
YM_APP_ID = "1810181825222034"
FLOW_TTL_SECONDS = 300
CALLBACK_PATH = "/electricity-monitor/qr/callback"
PROBE_PATH = "/electricity-monitor/qr/health"
PROBE_SERVICE = "electricity-monitor-qr-callback"
TERMINAL_PHASES = {"authorized", "rejected", "expired"}
log = logging.getLogger(__name__)


@dataclass
class QrAuthorizationFlow:
    token: str
    authorization_url: str
    public_callback_url: str
    created_at: int
    expires_at: int
    phase: str = "waiting_scan"
    result: str = "请使用易校园 App 扫描二维码。"
    callback_at: int | None = None
    completed_at: int | None = None
    verification: str = ""
    credential_generation: int | None = None
    authorization_code: str = field(default="", repr=False)
    callback_context: dict[str, str] = field(default_factory=dict, repr=False)

    def snapshot(self, now: int | None = None) -> dict[str, Any]:
        current = int(time.time()) if now is None else int(now)
        return {
            "flow_id": self.token,
            "phase": self.phase,
            "result": self.result,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "seconds_remaining": max(0, self.expires_at - current),
            "callback_at": self.callback_at,
            "completed_at": self.completed_at,
            "verification": self.verification,
            "secure_callback": self.public_callback_url.startswith("https://"),
            "callback_origin": _safe_origin(self.public_callback_url),
        }


class QrAuthorizationManager:
    """Owns the public callback listener and a single one-time auth flow."""

    def __init__(
        self,
        plugin: Any,
        *,
        bind_host: str = "0.0.0.0",
        bind_port: int = 6190,
        ttl_seconds: int = FLOW_TTL_SECONDS,
    ):
        self.plugin = plugin
        self.bind_host = str(bind_host or "0.0.0.0").strip()
        self.bind_port = int(bind_port)
        self.ttl_seconds = max(60, min(int(ttl_seconds), 600))
        self._lock = asyncio.Lock()
        self._flow: QrAuthorizationFlow | None = None
        self._exchange_task: asyncio.Task | None = None
        self._runner: web.AppRunner | None = None
        self._listener_error = ""

    async def start_listener(self) -> None:
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_get(PROBE_PATH, self._handle_probe)
        app.router.add_options(PROBE_PATH, self._handle_probe_options)
        app.router.add_get(
            f"{CALLBACK_PATH}/{{token}}",
            self._handle_callback,
        )
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(
                runner,
                host=self.bind_host,
                port=self.bind_port,
            )
            await site.start()
        except Exception as exc:
            await runner.cleanup()
            self._listener_error = str(exc)
            log.warning(
                "扫码回调监听器启动失败（%s:%s）：%s",
                self.bind_host,
                self.bind_port,
                exc,
            )
            return
        self._runner = runner
        self._listener_error = ""
        log.info(
            "扫码回调监听器已启动（%s:%s）。",
            self.bind_host,
            self.bind_port,
        )

    def preflight(self, public_base_url: str) -> dict[str, Any]:
        if self._runner is None:
            detail = f"：{self._listener_error}" if self._listener_error else ""
            raise RuntimeError(f"扫码回调服务未启动{detail}")
        public_base = _normalize_public_base(public_base_url)
        return {
            "probe_url": f"{public_base}{PROBE_PATH}",
            "callback_origin": _safe_origin(public_base),
            "secure_callback": public_base.startswith("https://"),
            "service": PROBE_SERVICE,
            "bind_port": self.bind_port,
        }

    async def close(self) -> None:
        task = self._exchange_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._exchange_task = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def cancel(self) -> None:
        task = self._exchange_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._exchange_task = None
        async with self._lock:
            if self._flow and self._flow.phase not in TERMINAL_PHASES:
                self._flow.authorization_code = ""
                self._flow.callback_context = {}
                self._flow.phase = "expired"
                self._flow.completed_at = int(time.time())
                self._flow.result = "扫码登录已取消。"

    async def begin(self, public_base_url: str) -> dict[str, Any]:
        if self._runner is None:
            detail = f"：{self._listener_error}" if self._listener_error else ""
            raise RuntimeError(f"扫码回调服务未启动{detail}")
        public_base = _normalize_public_base(public_base_url)
        now = int(time.time())
        async with self._lock:
            self._expire_locked(now)
            if self._flow and self._flow.phase in {
                "callback_received",
                "exchanging",
            }:
                raise ValueError("上一次扫码授权正在处理中，请稍候。")
            token = secrets.token_urlsafe(32)
            callback_url = (
                f"{public_base}{CALLBACK_PATH}/{urllib.parse.quote(token, safe='')}"
            )
            query = urllib.parse.urlencode(
                {
                    "bindSkip": "1",
                    "authType": "2",
                    "ymAppId": YM_APP_ID,
                    "callbackUrl": callback_url,
                }
            )
            authorization_url = f"{AUTH_ENDPOINT}?{query}"
            self._flow = QrAuthorizationFlow(
                token=token,
                authorization_url=authorization_url,
                public_callback_url=callback_url,
                created_at=now,
                expires_at=now + self.ttl_seconds,
                credential_generation=self.plugin.client.credential_generation,
            )
            snapshot = self._flow.snapshot(now)
            snapshot["qr_image"] = _qr_data_url(authorization_url)
            return snapshot

    async def status(self, token: str) -> dict[str, Any]:
        async with self._lock:
            now = int(time.time())
            self._expire_locked(now)
            if not self._flow or not secrets.compare_digest(
                self._flow.token,
                str(token or ""),
            ):
                raise ValueError("扫码登录任务不存在或已被新的二维码替换。")
            return self._flow.snapshot(now)

    async def _handle_callback(self, request: web.Request) -> web.Response:
        token = request.match_info.get("token", "")
        accepted, message = await self._receive_callback(
            token,
            dict(request.query),
        )
        status = 200 if accepted else 410
        body = (
            "<!doctype html><html lang='zh-CN'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>易校园扫码登录</title>"
            "<body style='font-family:system-ui,sans-serif;padding:32px;"
            "max-width:620px;margin:auto'>"
            f"<h2>{_html_escape(message)}</h2>"
            "<p>现在可以关闭此页面，电脑上的插件页面会自动更新。</p>"
            "</body></html>"
        )
        return web.Response(
            text=body,
            status=status,
            content_type="text/html",
            charset="utf-8",
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _handle_probe(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "service": PROBE_SERVICE,
            },
            headers=_probe_headers(),
        )

    async def _handle_probe_options(
        self,
        _request: web.Request,
    ) -> web.Response:
        return web.Response(status=204, headers=_probe_headers())

    async def _receive_callback(
        self,
        token: str,
        callback_params: dict[str, str],
    ) -> tuple[bool, str]:
        now = int(time.time())
        async with self._lock:
            self._expire_locked(now)
            if not self._flow or not secrets.compare_digest(
                self._flow.token,
                str(token or ""),
            ):
                return False, "二维码无效、已被替换或已过期。"
            if self._flow.phase != "waiting_scan":
                return False, "该二维码已经使用，不能重复提交。"
            code = str(
                callback_params.get("ymCode") or callback_params.get("code") or ""
            ).strip()
            self._flow.callback_at = now
            if not code:
                self._flow.phase = "rejected"
                self._flow.completed_at = now
                self._flow.result = "易校园没有返回授权码，请重新扫码。"
                return True, self._flow.result
            self._flow.authorization_code = code
            self._flow.callback_context = {
                key: str(callback_params.get(key, "") or "")
                for key in ("authType", "platform", "schoolCode")
            }
            self._flow.phase = "callback_received"
            self._flow.result = "已收到授权，正在建立并验证临时会话。"
            self._exchange_task = asyncio.create_task(self._exchange(self._flow.token))
            return True, "授权已收到，正在验证登录态。"

    async def _exchange(self, token: str) -> None:
        code = ""
        context: dict[str, str] = {}
        try:
            async with self._lock:
                if not self._flow or self._flow.token != token:
                    return
                self._flow.phase = "exchanging"
                self._flow.result = "正在验证寝室电量接口，请稍候。"
                code = self._flow.authorization_code
                context = dict(self._flow.callback_context)
                generation = self._flow.credential_generation
            rooms = _verification_rooms(self.plugin)
            result = await self.plugin.client.exchange_qr_authorization(
                code,
                rooms=rooms,
                callback_context=context,
            )
            await self.plugin.service.replace_credentials(
                result["shiro_jid"],
                str(result.get("ym_id", "") or ""),
                verified=True,
                expected_generation=generation,
            )
            room_validation_error = str(
                result.get("room_validation_error", "") or ""
            ).strip()
            if room_validation_error:
                self.plugin.store.add_diagnostic(
                    "auth",
                    "扫码登录成功，但现有寝室暂未通过查询验证："
                    f"{room_validation_error}",
                    level="warning",
                )
            else:
                self.plugin.store.add_diagnostic(
                    "auth",
                    "扫码登录成功，新的易校园登录态已通过验证。",
                    level="info",
                )
            async with self._lock:
                if not self._flow or self._flow.token != token:
                    return
                self._flow.authorization_code = ""
                self._flow.callback_context = {}
                self._flow.phase = "authorized"
                self._flow.completed_at = int(time.time())
                self._flow.verification = result["verification"]
                self._flow.result = (
                    "扫码登录成功，已通过已有寝室查询验证。"
                    if result["verification"] == "room"
                    else (
                        "扫码登录成功，官方授权会话已建立；"
                        "现有寝室暂未通过查询验证，请稍后立即查询。"
                        if room_validation_error
                        else "扫码登录成功，官方授权会话已建立。"
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe_message = str(exc)
            if code:
                safe_message = safe_message.replace(code, "[REDACTED]")
            async with self._lock:
                if not self._flow or self._flow.token != token:
                    return
                self._flow.authorization_code = ""
                self._flow.callback_context = {}
                self._flow.phase = "rejected"
                self._flow.completed_at = int(time.time())
                self._flow.result = f"扫码登录失败：{safe_message}"

    def _expire_locked(self, now: int) -> None:
        if (
            self._flow
            and self._flow.phase == "waiting_scan"
            and now >= self._flow.expires_at
        ):
            self._flow.phase = "expired"
            self._flow.completed_at = now
            self._flow.result = "二维码已过期，请重新生成。"


def _verification_rooms(plugin: Any) -> list[tuple[int, RoomRef]]:
    if plugin.store is None:
        return []
    rooms = []
    for subscription in plugin.store.list_subscriptions()[:3]:
        try:
            rooms.append(
                (
                    int(subscription["id"]),
                    RoomRef.from_dict(subscription["room"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return rooms


def _normalize_public_base(value: str) -> str:
    text = str(value or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("扫码回调公网地址必须是完整的 http:// 或 https:// 地址。")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("扫码回调公网地址不能包含账号、查询参数或片段。")
    return text


def _safe_origin(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    return f"{parsed.scheme}://{parsed.netloc}"


def _qr_data_url(value: str) -> str:
    image = qrcode.make(
        value,
        image_factory=qrcode.image.svg.SvgPathImage,
        box_size=7,
        border=3,
    )
    output = io.BytesIO()
    image.save(output)
    encoded = base64.b64encode(output.getvalue()).decode("ascii")
    return f"data:image/svg+xml;base64,{encoded}"


def _html_escape(value: str) -> str:
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#x27;")
    )


def _probe_headers() -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Allow-Private-Network": "true",
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }
