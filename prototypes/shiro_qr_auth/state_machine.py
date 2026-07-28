"""Pure state machine for the throwaway Yi Campus QR authorization probe."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any


TERMINAL_PHASES = {"authorized", "rejected", "expired"}


@dataclass(frozen=True)
class ProbeState:
    phase: str
    token: str
    created_at: int
    expires_at: int
    callback_at: int = 0
    completed_at: int = 0
    has_authorization_code: bool = False
    callback_fields: str = ""
    masked_cookie: str = ""
    room_verified: bool = False
    result: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def new_state(*, token: str, now: int, ttl_seconds: int) -> ProbeState:
    return ProbeState(
        phase="waiting_scan",
        token=token,
        created_at=now,
        expires_at=now + ttl_seconds,
        result="等待使用易校园 App 扫码。",
    )


def transition(
    state: ProbeState,
    action: str,
    *,
    now: int,
    **payload: Any,
) -> ProbeState:
    if state.phase not in TERMINAL_PHASES and now >= state.expires_at:
        return replace(
            state,
            phase="expired",
            completed_at=now,
            result="二维码已过期，请生成新的实验链接。",
        )

    if action == "tick":
        return state
    if action == "callback" and state.phase == "waiting_scan":
        return replace(
            state,
            phase="callback_received",
            callback_at=now,
            has_authorization_code=bool(payload.get("has_authorization_code")),
            callback_fields=str(payload.get("callback_fields", "")),
            result="已收到官方回调。",
        )
    if action == "exchange_started" and state.phase == "callback_received":
        return replace(
            state,
            phase="exchanging",
            result="正在通过隔离会话交换一次性授权码。",
        )
    if action == "exchange_succeeded" and state.phase == "exchanging":
        return replace(
            state,
            phase="authorized",
            completed_at=now,
            masked_cookie=str(payload.get("masked_cookie", "")),
            room_verified=bool(payload.get("room_verified")),
            result=str(payload.get("result", "授权交换成功。")),
        )
    if action == "exchange_failed" and state.phase in {
        "callback_received",
        "exchanging",
    }:
        return replace(
            state,
            phase="rejected",
            completed_at=now,
            result=str(payload.get("result", "授权交换失败。")),
        )
    return state
