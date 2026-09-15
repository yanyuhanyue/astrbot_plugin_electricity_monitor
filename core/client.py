"""Async client for the Yi Campus electricity endpoints."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import aiohttp

from .models import Reading, RoomRef, decimal_value


class ElectricityClientError(RuntimeError):
    """Base API client error."""


class AuthExpiredError(ElectricityClientError):
    """The Yi Campus login state is missing or expired."""

    def __init__(
        self,
        message: str,
        *,
        credential_version: int | None = None,
    ) -> None:
        super().__init__(message)
        self.credential_version = credential_version


class ElectricityApiError(ElectricityClientError):
    """The remote API returned an invalid or failed response."""


class RequestCoordinator:
    """Serialize every Yi Campus request made by one plugin instance."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    @asynccontextmanager
    async def slot(self, interval_seconds: float) -> AsyncIterator[None]:
        async with self._lock:
            wait = max(0.0, float(interval_seconds)) - (
                time.monotonic() - self._last_request_at
            )
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                yield
            finally:
                self._last_request_at = time.monotonic()


class ElectricityClient:
    BASE_URL = "https://application.xiaofubao.com/app/electric"
    APPLICATION_BASE = "https://application.xiaofubao.com"

    def __init__(
        self,
        data_dir: Path,
        *,
        request_interval: float = 2.0,
        timeout_seconds: float = 20.0,
        session: Any | None = None,
        initial_credentials: dict[str, str] | None = None,
        persist_credentials: bool = True,
        request_coordinator: RequestCoordinator | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.credentials_path = self.data_dir / "credentials.json"
        self.request_interval = max(2.0, float(request_interval))
        self.timeout_seconds = max(3.0, float(timeout_seconds))
        self._session = session
        self._owns_session = session is None
        self._persist_credentials = bool(persist_credentials)
        self._request_coordinator = request_coordinator or RequestCoordinator()
        self._credential_version = 0
        self._credential_generation = 0
        self._credentials = (
            {
                "shiroJID": str(initial_credentials.get("shiroJID", "") or "").strip(),
                "ymId": str(initial_credentials.get("ymId", "") or "").strip(),
            }
            if initial_credentials is not None
            else self._load_credentials()
        )

    async def initialize(self) -> None:
        if self._session is None:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            self._session = aiohttp.ClientSession(
                timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()
            )

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
        self._session = None

    def credential_status(self) -> dict[str, Any]:
        shiro_jid = self._credentials.get("shiroJID", "")
        ym_id = self._credentials.get("ymId", "")
        return {
            "configured": bool(shiro_jid),
            "ym_id_configured": bool(ym_id),
            "shiro_jid_masked": _mask(shiro_jid),
            "ym_id_masked": _mask(ym_id),
        }

    @property
    def credential_version(self) -> int:
        return self._credential_version

    @property
    def credential_generation(self) -> int:
        """Explicit replacement/clear generation; cookie renewal does not change it."""
        return self._credential_generation

    def set_credentials(self, shiro_jid: str, ym_id: str) -> None:
        shiro = _normalize_shiro_jid(shiro_jid)
        account = str(ym_id or "").strip()
        if not shiro:
            raise ValueError("shiroJID 不能为空。")
        self._commit_credentials({"shiroJID": shiro, "ymId": account})
        self._credential_generation += 1

    def clear_credentials(self) -> None:
        if self._persist_credentials:
            self.credentials_path.unlink(missing_ok=True)
        self._credentials = {}
        self._credential_version += 1
        self._credential_generation += 1

    def credential_values(self) -> tuple[str, str]:
        """Return a private snapshot for atomic hand-off inside the plugin."""

        return (
            str(self._credentials.get("shiroJID", "") or ""),
            str(self._credentials.get("ymId", "") or ""),
        )

    def temporary_client(self, shiro_jid: str, ym_id: str = "") -> ElectricityClient:
        """Create an isolated client that still shares global request pacing."""

        return ElectricityClient(
            self.data_dir,
            request_interval=self.request_interval,
            timeout_seconds=self.timeout_seconds,
            initial_credentials={
                "shiroJID": _normalize_shiro_jid(shiro_jid),
                "ymId": str(ym_id or "").strip(),
            },
            persist_credentials=False,
            request_coordinator=self._request_coordinator,
        )

    async def verify_credentials(self) -> list[dict[str, str]]:
        return await self.query_areas()

    async def exchange_qr_authorization(
        self,
        authorization_code: str,
        *,
        rooms: list[tuple[int, RoomRef]],
        callback_context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Exchange a one-time ymCode and validate it before persistence."""

        code = str(authorization_code or "").strip()
        if not code:
            raise ValueError("易校园授权码为空。")
        context = callback_context or {}
        timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
        cookie_jar = aiohttp.CookieJar()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                "Chrome/120.0 Mobile Safari/537.36 YUNMA_APP"
            ),
            "Accept": "application/json",
        }
        try:
            async with aiohttp.ClientSession(
                timeout=timeout,
                cookie_jar=cookie_jar,
            ) as session:
                async with (
                    self._request_coordinator.slot(self.request_interval),
                    session.get(
                        f"{self.APPLICATION_BASE}/app",
                        headers=headers,
                    ) as response,
                ):
                    await response.read()
                    if response.status >= 400:
                        raise ElectricityApiError(
                            f"易校园会话初始化失败（HTTP {response.status}）。"
                        )
                async with (
                    self._request_coordinator.slot(self.request_interval),
                    session.post(
                        f"{self.APPLICATION_BASE}/app/login/getUser4Authorize",
                        data={
                            "code": code,
                            "userId": "",
                            "schoolCode": str(context.get("schoolCode", "") or ""),
                            "authType": str(context.get("authType", "2") or "2"),
                            "platform": str(context.get("platform", "") or ""),
                        },
                        headers={
                            **headers,
                            "X-Requested-With": "XMLHttpRequest",
                        },
                    ) as response,
                ):
                    text = await response.text()
                    if response.status >= 400:
                        raise ElectricityApiError(
                            f"易校园授权交换失败（HTTP {response.status}）。"
                        )
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ElectricityApiError(
                        "易校园授权接口返回了无法解析的数据。"
                    ) from exc
                if not isinstance(payload, dict) or payload.get("success") is not True:
                    message = (
                        str(payload.get("message", "") or "").strip()
                        if isinstance(payload, dict)
                        else ""
                    )
                    raise AuthExpiredError(message or "易校园拒绝了本次扫码授权。")
                auth_data = payload.get("data")
                ym_id = (
                    _first_text(auth_data, ("ymId", "id"))
                    if isinstance(auth_data, dict)
                    else ""
                )
                shiro_jid = _authorization_shiro_jid(
                    cookie_jar,
                    response,
                )
                if not shiro_jid:
                    raise AuthExpiredError("扫码授权成功，但未建立 shiroJID 会话。")
                temporary = ElectricityClient(
                    self.data_dir,
                    request_interval=self.request_interval,
                    timeout_seconds=self.timeout_seconds,
                    session=session,
                    initial_credentials={
                        "shiroJID": shiro_jid,
                        "ymId": ym_id,
                    },
                    persist_credentials=False,
                    request_coordinator=self._request_coordinator,
                )
                errors = []
                for subscription_id, room in rooms[:3]:
                    try:
                        await temporary.query_surplus(room)
                    except AuthExpiredError:
                        raise
                    except ElectricityClientError as exc:
                        errors.append(str(exc))
                        continue
                    current_shiro, current_ym_id = temporary.credential_values()
                    return {
                        "shiro_jid": current_shiro,
                        "ym_id": current_ym_id,
                        "verification": "room",
                        "subscription_id": subscription_id,
                    }
                if rooms and errors:
                    room_validation_error = "；".join(dict.fromkeys(errors))
                else:
                    room_validation_error = ""
                current_shiro, current_ym_id = temporary.credential_values()
                result = {
                    "shiro_jid": current_shiro,
                    "ym_id": current_ym_id,
                    "verification": "authorization",
                }
                if room_validation_error:
                    result["room_validation_error"] = room_validation_error
                return result
        except asyncio.TimeoutError as exc:
            raise ElectricityApiError("易校园扫码授权请求超时。") from exc
        except aiohttp.ClientError as exc:
            raise ElectricityApiError(
                f"易校园扫码授权网络请求失败：{_redact(str(exc), code)}"
            ) from exc

    async def query_areas(self) -> list[dict[str, str]]:
        payload = await self._request("queryArea", {"type": 1})
        return _location_rows(
            payload,
            # queryBuilding expects queryArea.rows[].id. Some deployments also
            # expose an areaId field with a different, non-query identifier.
            code_fields=("id", "areaId", "areaCode", "code"),
            name_fields=("areaName", "name", "displayName"),
        )

    async def query_buildings(self, area_id: str) -> list[dict[str, str]]:
        payload = await self._request("queryBuilding", {"areaId": area_id})
        return _location_rows(
            payload,
            code_fields=("buildingCode", "buildingId", "id", "code"),
            name_fields=("buildingName", "name", "displayName"),
        )

    async def query_floors(
        self,
        area_id: str,
        building_code: str,
    ) -> list[dict[str, str]]:
        payload = await self._request(
            "queryFloor",
            {"areaId": area_id, "buildingCode": building_code},
        )
        return _location_rows(
            payload,
            code_fields=("floorCode", "floorId", "id", "code"),
            name_fields=("floorName", "name", "displayName"),
        )

    async def query_rooms(
        self,
        area_id: str,
        building_code: str,
        floor_code: str,
    ) -> list[dict[str, str]]:
        payload = await self._request(
            "queryRoom",
            {
                "areaId": area_id,
                "buildingCode": building_code,
                "floorCode": floor_code,
            },
        )
        return _location_rows(
            payload,
            code_fields=("roomCode", "roomId", "id", "code"),
            name_fields=("roomName", "name", "displayRoomName", "displayName"),
        )

    async def query_surplus(
        self,
        room: RoomRef,
        *,
        captured_at: int | None = None,
    ) -> Reading:
        params = {
            "areaId": room.area_id,
            "buildingCode": room.building_code,
            "floorCode": room.floor_code,
            "roomCode": room.room_code,
        }
        try:
            payload = await self._request("queryRoomSurplus", params)
        except ElectricityApiError as exc:
            if not _is_isims_endpoint_mismatch(exc):
                raise
            payload = await self._request(
                "queryISIMSRoomSurplus",
                params,
                form_encoded=True,
            )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ElectricityApiError("电费接口响应缺少 data 对象。")
        if isinstance(data.get("surplusList"), list):
            return _isims_reading(room, data, captured_at=captured_at)
        reading_value = data.get("surplus", data.get("amount"))
        if reading_value is None:
            raise ElectricityApiError("电费接口响应缺少 surplus/amount 字段。")
        try:
            value: Decimal = decimal_value(reading_value, field="剩余电量")
        except ValueError as exc:
            raise ElectricityApiError(str(exc)) from exc
        balance = None
        if "amount" in data and data.get("amount") is not None:
            try:
                balance = decimal_value(data["amount"], field="余额")
            except ValueError:
                balance = None
        room_name = str(data.get("displayRoomName", "") or room.room_name).strip()
        return Reading(
            room_key=room.key,
            value=value,
            balance=balance,
            room_name=room_name,
            captured_at=int(captured_at if captured_at is not None else time.time()),
        )

    async def _request(
        self,
        endpoint: str,
        params: dict[str, Any],
        *,
        form_encoded: bool = False,
    ) -> dict[str, Any]:
        if self._session is None:
            await self.initialize()
        async with self._request_coordinator.slot(self.request_interval):
            shiro_jid = self._credentials.get("shiroJID", "")
            ym_id = self._credentials.get("ymId", "")
            credential_version = self._credential_version
            if not shiro_jid:
                raise AuthExpiredError(
                    "尚未配置易校园登录态。",
                    credential_version=credential_version,
                )
            query = {
                "platform": "YUNMA_APP",
                **{key: str(value) for key, value in params.items()},
            }
            if ym_id:
                query["ymId"] = ym_id
            headers = {
                "Cookie": f"shiroJID={shiro_jid}",
                "User-Agent": "YUNMA_APP",
                "Accept": "application/json",
            }
            response_shiro_jid = ""
            try:
                request_data = {"data": query} if form_encoded else {"params": query}
                async with self._session.post(
                    f"{self.BASE_URL}/{endpoint}",
                    headers=headers,
                    cookies={"shiroJID": shiro_jid},
                    **request_data,
                ) as response:
                    text = await response.text()
                    response_shiro_jid = _response_cookie(
                        response,
                        "shiroJID",
                    )
                    if response.status in {401, 403}:
                        raise AuthExpiredError(
                            "易校园登录态已过期，请在插件管理页更新。",
                            credential_version=credential_version,
                        )
                    if response.status >= 500:
                        raise ElectricityApiError(
                            f"易校园服务暂时不可用（HTTP {response.status}）。"
                        )
                    if response.status >= 400:
                        raise ElectricityApiError(
                            f"易校园请求失败（HTTP {response.status}）。"
                        )
            except asyncio.TimeoutError as exc:
                raise ElectricityApiError("易校园请求超时。") from exc
            except aiohttp.ClientError as exc:
                safe_message = _redact(
                    str(exc),
                    shiro_jid,
                    ym_id,
                )
                raise ElectricityApiError(
                    f"易校园网络请求失败：{safe_message}"
                ) from exc
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ElectricityApiError("易校园返回了无法解析的数据。") from exc
            if not isinstance(payload, dict):
                raise ElectricityApiError("易校园返回格式不是对象。")
            if payload.get("success") is True:
                self._adopt_refreshed_cookie(
                    response_shiro_jid,
                    request_shiro_jid=shiro_jid,
                )
                return payload
            status_code = payload.get("statusCode")
            message = str(payload.get("message", "") or "").strip()
            if str(status_code) == "204" or "重新登录" in message:
                raise AuthExpiredError(
                    "易校园登录态已过期，请在插件管理页更新。",
                    credential_version=credential_version,
                )
            detail = message or (
                f"状态码 {status_code}" if status_code is not None else "未知错误"
            )
            raise ElectricityApiError(f"易校园接口调用失败：{detail}")

    def _adopt_refreshed_cookie(
        self,
        response_shiro_jid: str,
        *,
        request_shiro_jid: str,
    ) -> bool:
        refreshed = str(response_shiro_jid or "").strip()
        if not refreshed or refreshed == request_shiro_jid:
            return False
        if self._credentials.get("shiroJID", "") != request_shiro_jid:
            return False
        updated = dict(self._credentials)
        updated["shiroJID"] = refreshed
        self._commit_credentials(updated)
        return True

    def _commit_credentials(self, values: dict[str, str]) -> None:
        previous = self._credentials
        self._credentials = values
        try:
            if self._persist_credentials:
                self._atomic_write_credentials()
        except OSError:
            self._credentials = previous
            raise
        self._credential_version += 1

    def _load_credentials(self) -> dict[str, str]:
        if not self.credentials_path.exists():
            return {}
        try:
            raw = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {
            "shiroJID": str(raw.get("shiroJID", "") or "").strip(),
            "ymId": str(raw.get("ymId", "") or "").strip(),
        }

    def _atomic_write_credentials(self) -> None:
        text = json.dumps(self._credentials, ensure_ascii=False, indent=2)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{self.credentials_path.name}.",
            suffix=".tmp",
            dir=self.data_dir,
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = -1
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp_path, self.credentials_path)
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            os.chmod(self.credentials_path, 0o600)
        except OSError:
            pass


def _is_isims_endpoint_mismatch(exc: ElectricityApiError) -> bool:
    message = str(exc)
    return any(
        marker in message
        for marker in (
            "房间信息不存在",
            "房间不存在",
        )
    )


def _isims_reading(
    room: RoomRef,
    data: dict[str, Any],
    *,
    captured_at: int | None,
) -> Reading:
    raw_meters = data.get("surplusList")
    meters = [item for item in raw_meters if isinstance(item, dict)]
    meter = next(
        (
            item
            for item in meters
            if "电" in str(item.get("mdname", "") or "")
            and _first_value(item, ("surplus", "totalSurplus")) is not None
        ),
        None,
    )
    if meter is None:
        meter = next(
            (
                item
                for item in meters
                if _first_value(item, ("surplus", "totalSurplus")) is not None
            ),
            {},
        )
    reading_value = _first_value(data, ("soc",))
    if reading_value is None:
        reading_value = _first_value(meter, ("surplus", "totalSurplus"))
    if reading_value is None:
        raise ElectricityApiError(
            "ISIMS 电费接口响应缺少 soc/surplus/totalSurplus 字段。"
        )
    try:
        value = decimal_value(reading_value, field="剩余电量")
    except ValueError as exc:
        raise ElectricityApiError(str(exc)) from exc
    balance_value = _first_value(data, ("totalSocAmount", "amount"))
    if balance_value is None:
        balance_value = _first_value(meter, ("amount",))
    balance = None
    if balance_value is not None:
        try:
            balance = decimal_value(balance_value, field="余额")
        except ValueError:
            pass
    room_name = str(data.get("displayRoomName", "") or room.room_name).strip()
    return Reading(
        room_key=room.key,
        value=value,
        balance=balance,
        room_name=room_name,
        captured_at=int(captured_at if captured_at is not None else time.time()),
    )


def _first_value(data: dict[str, Any], fields: tuple[str, ...]) -> Any | None:
    for field in fields:
        value = data.get(field)
        if value is not None and str(value).strip():
            return value
    return None


def _location_rows(
    payload: dict[str, Any],
    *,
    code_fields: tuple[str, ...],
    name_fields: tuple[str, ...],
) -> list[dict[str, str]]:
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ElectricityApiError("易校园位置接口响应缺少 rows 列表。")
    result = []
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        code = _first_text(raw, code_fields)
        name = _first_text(raw, name_fields)
        if not code:
            continue
        result.append({"code": code, "name": name or code})
    return result


def _first_text(data: dict[str, Any], fields: tuple[str, ...]) -> str:
    for field in fields:
        value = data.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _mask(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 6:
        return "*" * len(text)
    return f"{text[:3]}{'*' * min(len(text) - 6, 12)}{text[-3:]}"


def _redact(message: str, *secrets: str) -> str:
    result = str(message or "")
    for secret in secrets:
        if secret:
            result = result.replace(str(secret), "***")
    return result


def _response_cookie(response: Any, name: str) -> str:
    cookies = getattr(response, "cookies", None)
    if not cookies:
        return ""
    morsel = cookies.get(name)
    if morsel is None:
        return ""
    return str(getattr(morsel, "value", "") or "").strip()


def _cookie_jar_value(cookie_jar: Any, name: str) -> str:
    for cookie in cookie_jar:
        if str(getattr(cookie, "key", "") or "") == name:
            return str(getattr(cookie, "value", "") or "").strip()
    return ""


def _authorization_shiro_jid(cookie_jar: Any, response: Any) -> str:
    return _response_cookie(
        response,
        "shiroJID",
    ) or _cookie_jar_value(cookie_jar, "shiroJID")


def _normalize_shiro_jid(value: Any) -> str:
    text = str(value or "").strip()
    if "\r" in text or "\n" in text:
        raise ValueError("shiroJID 不能包含换行。")
    if text.casefold().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    if not text:
        return ""
    if "=" not in text and ";" not in text:
        return text
    parsed = SimpleCookie()
    try:
        parsed.load(text)
    except Exception as exc:
        raise ValueError("无法解析 shiroJID Cookie。") from exc
    for name, morsel in parsed.items():
        if name.casefold() == "shirojid":
            return str(morsel.value or "").strip()
    raise ValueError("Cookie 文本中未找到 shiroJID。")
