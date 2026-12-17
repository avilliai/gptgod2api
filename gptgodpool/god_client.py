"""Pure-Python async client for GPT-GOD OAuth/QR login, balance query, daily check-in, and API key discovery."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import time
from typing import Any
from urllib.parse import quote

import httpx

from .models import AGENT_WARMUP_MODEL_ID, DAILY_CHECKIN_EXPECTED_CREDITS

GPTGOD_API_BASE = os.getenv("GPTGOD_API_BASE", "https://gptgod.online/api").rstrip("/")
GPTGOD_SITE_ORIGIN = os.getenv("GPTGOD_SITE_ORIGIN", "https://gptgod.online").rstrip("/")
GPTGOD_OPENAI_BASE = os.getenv("GPTGOD_OPENAI_BASE", "https://api.gptgod.online/v1").rstrip("/")
GPTGOD_APP_VERSION = os.getenv("GPTGOD_APP_VERSION", "1.7.0")
GPTGOD_INSTALL_TS = int(time.time() * 1000) - 86400 * 30 * 1000


def hash_gptgod_password(password: str) -> str:
    """MD5 hex digest matching gptgod.online frontend module 61521 (ZM)."""
    return hashlib.md5(password.encode("utf-8")).hexdigest()


class GodApiError(Exception):
    def __init__(self, message: str, *, code: int = -1, http_status: int = 502):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


def _fmt_http_error(exc: httpx.HTTPError) -> str:
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _fmt_price_num(val: Any) -> str:
    try:
        num = float(val)
        return str(int(num)) if num.is_integer() else f"{num:g}"
    except (TypeError, ValueError):
        return str(val)


def format_pricing_entry(entry: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {}
    bt = str(entry.get("billing_type") or "").strip()
    inp = entry.get("input_price")
    out = entry.get("output_price")
    if inp is None:
        return {}
    if bt == "times":
        return {
            "billing_type": "times",
            "credits_per_call": inp,
            "price_label": f"{_fmt_price_num(inp)} 积分/次",
        }
    suffix = f"/{_fmt_price_num(out)}" if out not in (None, 0, inp) else ""
    if bt == "characters":
        lbl = f"{_fmt_price_num(inp)}{suffix} 积分/千字"
    elif bt == "token":
        lbl = f"{_fmt_price_num(inp)}{suffix} 积分/token"
    else:
        lbl = f"{_fmt_price_num(inp)}{suffix} 积分"
    return {
        "billing_type": bt or "token",
        "input_price": inp,
        "output_price": out,
        "price_label": lbl,
    }


def _extract_credits(user_obj: dict[str, Any]) -> float | None:
    for field in ("tokens", "credits", "points", "balance"):
        val = user_obj.get(field)
        if val is not None:
            with contextlib.suppress(TypeError, ValueError):
                return float(val)
    return None


class GodAccountClient:
    """Manages one isolated GPT-GOD account session (cookies + device_id + proxy + QR OAuth polling)."""

    def __init__(
        self,
        account_id: str,
        *,
        device_id: str = "",
        device_name: str = "Windows PC",
        proxy: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
        on_token_rotated=None,
    ):
        self.account_id = account_id
        self.device_id = device_id.strip()
        self.device_name = device_name.strip() or "Windows PC"
        self.proxy = proxy.strip() or os.getenv("GPTGODPOOL_PROXY", "").strip()
        self._transport = transport
        self._on_token_rotated = on_token_rotated
        self._auth_lock = asyncio.Lock()
        self._has_session = False
        self._client: httpx.AsyncClient | None = None
        self._device_tokens: dict[str, tuple[str, float]] = {}
        self._poll_task: asyncio.Task | None = None
        self.auth_state: dict[str, Any] = {
            "phase": "idle",
            "code": "",
            "display_code": "",
            "login_url": None,
            "expires_at": None,
            "error": "",
            "refresh_token": "",
            "user": None,
        }

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(connect=15.0, read=30.0, write=20.0, pool=10.0),
                "trust_env": False,
                "follow_redirects": True,
                "headers": {
                    "User-Agent": "GodAgent/1.0 (Windows NT 10.0; Win64; x64)",
                    "Origin": GPTGOD_SITE_ORIGIN,
                    "Referer": f"{GPTGOD_SITE_ORIGIN}/",
                },
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            elif self.proxy:
                kwargs["proxy"] = self.proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def _call(
        self,
        path: str,
        *,
        method: str = "POST",
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        cli = self._ensure_client()
        url = f"{GPTGOD_API_BASE}{path}"
        req_headers = dict(headers or {})
        try:
            if method.upper() == "GET":
                resp = await cli.get(url, params=params, headers=req_headers)
            else:
                resp = await cli.request(
                    method.upper(),
                    url,
                    json=json_body if json_body is not None else {},
                    params=params,
                    headers=req_headers,
                )
        except httpx.HTTPError as exc:
            raise GodApiError(f"请求 GPT-GOD {path} 失败: {_fmt_http_error(exc)}", http_status=502) from exc

        try:
            payload = resp.json()
        except ValueError as exc:
            raise GodApiError(
                f"GPT-GOD {path} 返回非 JSON (HTTP {resp.status_code})", http_status=resp.status_code
            ) from exc

        if not isinstance(payload, dict):
            raise GodApiError(f"GPT-GOD {path} 响应格式无效", http_status=resp.status_code)
        code = payload.get("code", -1)
        if code != 0:
            msg = str(payload.get("msg") or f"GPT-GOD 接口错误 (code={code})")
            http_status = 401 if code == -4 else (429 if code in (-10, -14) else resp.status_code or 502)
            raise GodApiError(msg, code=int(code), http_status=http_status)
        return payload.get("data")

    async def start_qr_login(self, on_complete=None) -> dict[str, Any]:
        """Start official GPT-GOD QR / browser approval OAuth flow and poll until approved."""
        await self.cancel_qr_login()
        requester = {
            "client": "God Agent",
            "platform": "windows",
            "device_name": self.device_name,
        }
        data = await self._call("/user/qr-auth/create", method="POST", json_body=requester)
        code = str((data or {}).get("code") or "").strip()
        secret = str((data or {}).get("secret") or "").strip()
        expires_in = int((data or {}).get("expires_in") or 180)
        if not code or not secret:
            raise GodApiError("GPT-GOD 未返回有效的登录授权码", http_status=502)

        display_code = f"{code[:4]}-{code[4:]}" if len(code) == 8 else code
        login_url = f"{GPTGOD_SITE_ORIGIN}/qr?c={quote(code, safe='')}"
        expires_at = time.time() + expires_in
        self.auth_state = {
            "phase": "waiting",
            "code": code,
            "display_code": display_code,
            "login_url": login_url,
            "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
            "error": "",
            "refresh_token": "",
            "user": None,
        }

        async def _poll():
            consecutive_errors = 0
            try:
                while time.time() < expires_at + 5.0:
                    await asyncio.sleep(2.0)
                    try:
                        res = await self._call(
                            "/user/qr-auth/poll",
                            method="POST",
                            json_body={"code": code, "secret": secret},
                        )
                        consecutive_errors = 0
                    except GodApiError as exc:
                        consecutive_errors += 1
                        if exc.code == -5 or consecutive_errors >= 8:
                            self.auth_state["phase"] = "failed"
                            self.auth_state["error"] = str(exc)
                            return
                        continue

                    status = str((res or {}).get("status") or "")
                    if status in ("pending", "scanned"):
                        self.auth_state["phase"] = "scanned" if status == "scanned" else "waiting"
                        continue
                    if status == "approved":
                        app_token = str((res or {}).get("token") or "").strip()
                        if not app_token:
                            self.auth_state["phase"] = "failed"
                            self.auth_state["error"] = "授权已确认但未返回 token"
                            return
                        self.auth_state["phase"] = "verifying"
                        await self._call("/user/app-token-login", method="POST", json_body={"token": app_token})
                        self._has_session = True
                        refresh_token = ""
                        with contextlib.suppress(GodApiError):
                            rt_data = await self._call("/user/app-refresh-token", method="POST", json_body={})
                            if isinstance(rt_data, dict):
                                refresh_token = str(rt_data.get("refresh_token") or "").strip()
                        with contextlib.suppress(GodApiError):
                            await self._call(
                                "/user/logins/describe",
                                method="POST",
                                json_body={
                                    "client": "God Agent",
                                    "device_name": self.device_name,
                                    "platform": "windows",
                                    "app_version": "1.0.0",
                                },
                            )
                        user_info = await self.fetch_account_info()
                        self.auth_state["refresh_token"] = refresh_token
                        self.auth_state["user"] = user_info
                        self.auth_state["phase"] = "succeeded"
                        self.auth_state["error"] = ""
                        if on_complete is not None:
                            await on_complete(self.account_id, refresh_token, user_info)
                        return
                    if status in ("rejected", "expired"):
                        self.auth_state["phase"] = "cancelled" if status == "rejected" else "failed"
                        self.auth_state["error"] = "用户拒绝授权" if status == "rejected" else "授权码已过期"
                        return
                self.auth_state["phase"] = "failed"
                self.auth_state["error"] = "授权码已过期，请重新生成"
            except asyncio.CancelledError:
                self.auth_state["phase"] = "cancelled"
                raise
            except Exception as exc:
                self.auth_state["phase"] = "failed"
                self.auth_state["error"] = str(exc)

        self._poll_task = asyncio.create_task(_poll())
        return dict(self.auth_state)

    async def cancel_qr_login(self) -> None:
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        self._poll_task = None
        if self.auth_state.get("phase") in ("waiting", "scanned", "verifying"):
            self.auth_state["phase"] = "cancelled"

    async def login_with_password(
        self,
        email: str,
        password: str,
        *,
        auto_login: bool = True,
    ) -> dict[str, Any]:
        """Authenticate web session via POST /user/login (MD5-hashed password, no CAPTCHA)."""
        clean_email = email.strip()
        if not clean_email or not password:
            raise GodApiError("邮箱与密码不能为空", code=-1, http_status=400)
        data = await self._call(
            "/user/login",
            method="POST",
            json_body={
                "email": clean_email,
                "password": hash_gptgod_password(password),
                "auto_login": bool(auto_login),
            },
        )
        self._has_session = True
        return data if isinstance(data, dict) else {}

    async def auto_oauth(
        self,
        email: str = "",
        password: str = "",
        *,
        refresh_token: str = "",
    ) -> dict[str, Any]:
        """Automatically establish OAuth refresh_token without manual browser QR clicking.

        1. Authenticates session via POST /user/login (if email+password given) or refresh_token.
        2. Exchanges session for persistent refresh_token via:
           - POST /user/app-auth-token -> /user/app-token-login -> /user/app-refresh-token
           - fallback: self-approved QR (/user/qr-auth/create -> /approve -> /poll -> /app-token-login -> /app-refresh-token)
           - fallback: direct POST /user/app-refresh-token
        3. Registers virtual device via /user/logins/describe and fetches account info & credits.
        """
        if email.strip() and password:
            await self.login_with_password(email, password, auto_login=True)
        elif refresh_token.strip():
            refresh_token = await self.login_with_refresh_token(refresh_token)

        obtained_rt = ""

        # Path A: official /user/app-auth-token -> /user/app-token-login -> /user/app-refresh-token
        with contextlib.suppress(GodApiError):
            auth_data = await self._call("/user/app-auth-token", method="POST", json_body={})
            app_token = str((auth_data or {}).get("token") or "").strip() if isinstance(auth_data, dict) else ""
            if app_token:
                await self._call("/user/app-token-login", method="POST", json_body={"token": app_token})
                rt_data = await self._call("/user/app-refresh-token", method="POST", json_body={})
                if isinstance(rt_data, dict):
                    obtained_rt = str(rt_data.get("refresh_token") or "").strip()

        # Path B: self-approved QR OAuth flow using the authenticated web session
        if not obtained_rt:
            with contextlib.suppress(GodApiError):
                qr_data = await self._call(
                    "/user/qr-auth/create",
                    method="POST",
                    json_body={
                        "client": "God Agent",
                        "platform": "windows",
                        "device_name": self.device_name,
                    },
                )
                code = str((qr_data or {}).get("code") or "").strip() if isinstance(qr_data, dict) else ""
                secret = str((qr_data or {}).get("secret") or "").strip() if isinstance(qr_data, dict) else ""
                if code and secret:
                    await self._call("/user/qr-auth/approve", method="POST", json_body={"code": code})
                    poll_res = await self._call(
                        "/user/qr-auth/poll",
                        method="POST",
                        json_body={"code": code, "secret": secret},
                    )
                    app_token = (
                        str((poll_res or {}).get("token") or "").strip() if isinstance(poll_res, dict) else ""
                    )
                    if app_token:
                        await self._call(
                            "/user/app-token-login", method="POST", json_body={"token": app_token}
                        )
                        rt_data = await self._call("/user/app-refresh-token", method="POST", json_body={})
                        if isinstance(rt_data, dict):
                            obtained_rt = str(rt_data.get("refresh_token") or "").strip()

        # Path C: direct /user/app-refresh-token on current authenticated session
        if not obtained_rt:
            with contextlib.suppress(GodApiError):
                rt_data = await self._call("/user/app-refresh-token", method="POST", json_body={})
                if isinstance(rt_data, dict):
                    obtained_rt = str(rt_data.get("refresh_token") or "").strip()

        final_rt = obtained_rt or refresh_token.strip()
        if not final_rt:
            raise GodApiError("自动 OAuth 未能获取到 refresh_token，请检查账号凭据或上游接口状态", http_status=502)

        with contextlib.suppress(GodApiError):
            await self._call(
                "/user/logins/describe",
                method="POST",
                json_body={
                    "client": "God Agent",
                    "device_name": self.device_name,
                    "platform": "windows",
                    "app_version": "1.0.0",
                },
            )

        info = await self.fetch_account_info(final_rt)
        final_rt = info.get("rotated_refresh_token") or final_rt
        return {
            "refresh_token": final_rt,
            "uid": info.get("uid") or "",
            "email": info.get("email") or email.strip(),
            "credits": info.get("credits"),
            "checkin_credits": info.get("checkin_credits", DAILY_CHECKIN_EXPECTED_CREDITS),
            "user": info,
        }

    async def _persist_rotated_token(self, new_rt: str) -> None:
        if new_rt and self._on_token_rotated is not None:
            res = self._on_token_rotated(self.account_id, new_rt)
            if asyncio.iscoroutine(res):
                await res

    async def login_with_refresh_token(self, refresh_token: str) -> str:
        """Restore session cookies via /user/app-refresh-login; persists rotated single-use refresh_token immediately."""
        cleaned = refresh_token.strip()
        if not cleaned:
            raise GodApiError("账号尚未完成 OAuth 登录授权", code=-4, http_status=401)
        async with self._auth_lock:
            data = await self._call(
                "/user/app-refresh-login",
                method="POST",
                json_body={"refresh_token": cleaned},
            )
            self._has_session = True
            new_rt = str((data or {}).get("refresh_token") or "").strip() if isinstance(data, dict) else ""
            final_rt = new_rt or cleaned
            if new_rt and new_rt != cleaned:
                await self._persist_rotated_token(new_rt)
            return final_rt

    async def _ensure_authenticated(self, refresh_token: str, *, force: bool = False) -> str:
        """Reuse live session cookies when possible to avoid burning single-use refresh tokens."""
        cleaned = refresh_token.strip()
        if not force and self._has_session and self._client is not None and not self._client.is_closed:
            return cleaned
        if cleaned:
            return await self.login_with_refresh_token(cleaned)
        return cleaned

    async def fetch_account_info(self, refresh_token: str = "") -> dict[str, Any]:
        """Fetch account profile and credit balance (`user.tokens`) via /god-agent/info or /user/info."""
        rotated_rt = await self._ensure_authenticated(refresh_token)
        no_cache = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
        try:
            data = await self._call(
                "/god-agent/info", method="GET", params={"models": "0"}, headers=no_cache
            )
        except GodApiError as exc:
            if exc.http_status == 404:
                data = await self._call("/user/info", method="GET", params={"models": "0"}, headers=no_cache)
            elif exc.code == -4 and rotated_rt:
                rotated_rt = await self.login_with_refresh_token(rotated_rt)
                try:
                    data = await self._call(
                        "/god-agent/info", method="GET", params={"models": "0"}, headers=no_cache
                    )
                except GodApiError as exc2:
                    if exc2.http_status == 404:
                        data = await self._call(
                            "/user/info", method="GET", params={"models": "0"}, headers=no_cache
                        )
                    else:
                        raise
            else:
                raise

        user = data if isinstance(data, dict) else {}
        credits = _extract_credits(user)
        checkin_credits = DAILY_CHECKIN_EXPECTED_CREDITS
        cc = user.get("checkin_credits")
        if isinstance(cc, dict) and isinstance(cc.get("god_agent"), (int, float)) and cc["god_agent"] > 0:
            checkin_credits = int(cc["god_agent"])
        return {
            "uid": str(user.get("uid") or user.get("id") or ""),
            "email": str(user.get("email") or user.get("username") or user.get("name") or ""),
            "credits": credits,
            "checked_in": bool(user.get("checkin")),
            "checkin_credits": checkin_credits,
            "rotated_refresh_token": rotated_rt,
            "raw": user,
        }

    async def issue_device_token(
        self,
        refresh_token: str = "",
        *,
        group_code: str = "",
        force: bool = False,
    ) -> tuple[str, str]:
        """Issue or reuse per-device runtime token via POST /user/device/token."""
        rotated_rt = refresh_token
        clean_group = group_code.strip()
        cached = self._device_tokens.get(clean_group)
        if not force and cached and cached[0] and time.monotonic() < cached[1]:
            return cached[0], rotated_rt
        rotated_rt = await self._ensure_authenticated(rotated_rt)
        payload = {
            "device_id": self.device_id or "unknown-device",
            "group_code": clean_group,
            "platform": "windows",
        }
        try:
            data = await self._call("/user/device/token", method="POST", json_body=payload)
        except GodApiError as exc:
            if exc.code == -4 and rotated_rt:
                rotated_rt = await self.login_with_refresh_token(rotated_rt)
                data = await self._call("/user/device/token", method="POST", json_body=payload)
            else:
                raise
        token = str((data or {}).get("token") or "").strip() if isinstance(data, dict) else ""
        expires_in = float((data or {}).get("expires_in") or 3600) if isinstance(data, dict) else 3600.0
        if token:
            self._device_tokens[clean_group] = (token, time.monotonic() + max(60.0, expires_in - 300.0))
        return token, rotated_rt

    async def agent_chat_once(
        self,
        refresh_token: str,
        *,
        model: str = AGENT_WARMUP_MODEL_ID,
        prompt: str = "hi",
        group_code: str = "default",
        max_tokens: int = 16,
    ) -> dict[str, Any]:
        """Send one minimal God Agent client chat completion using the account's device_token.

        Mirrors God Agent desktop client (deviceToken-u-tSzh_r.js):
        1. POST /user/device/token with device_id + group_code="default" + platform="windows"
        2. POST https://api.gptgod.online/v1/chat/completions with Authorization: Bearer <device_token>
           and X-Include-Credits: 1
        """
        clean_model = model.strip() or AGENT_WARMUP_MODEL_ID
        clean_prompt = prompt.strip() or "hi"
        clean_group = group_code.strip() or "default"

        rotated_rt = await self._ensure_authenticated(refresh_token)
        device_token, rotated_rt = await self.issue_device_token(rotated_rt, group_code=clean_group)
        if not device_token:
            raise GodApiError("未能获取 God Agent 设备令牌 (device_token)", http_status=502)

        cli = self._ensure_client()
        url = f"{GPTGOD_OPENAI_BASE}/chat/completions"
        payload = {
            "model": clean_model,
            "messages": [{"role": "user", "content": clean_prompt}],
            "max_tokens": max(1, min(int(max_tokens), 256)),
            "stream": False,
        }

        async def _post(tok: str) -> httpx.Response:
            headers = {
                "Authorization": f"Bearer {tok}",
                "X-Include-Credits": "1",
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            try:
                return await cli.post(url, json=payload, headers=headers, timeout=60.0)
            except httpx.HTTPError as exc:
                raise GodApiError(f"God Agent 对话连接失败: {_fmt_http_error(exc)}", http_status=502) from exc

        started = time.monotonic()
        resp = await _post(device_token)
        if resp.status_code == 401:
            device_token, rotated_rt = await self.issue_device_token(
                rotated_rt, group_code=clean_group, force=True
            )
            if not device_token:
                raise GodApiError("刷新 God Agent 设备令牌失败", http_status=401)
            resp = await _post(device_token)
        duration_ms = round((time.monotonic() - started) * 1000)

        raw_text = resp.text or ""
        if resp.status_code != 200:
            detail = ""
            with contextlib.suppress(ValueError):
                parsed_err = resp.json()
                if isinstance(parsed_err, dict):
                    err_obj = parsed_err.get("error")
                    if isinstance(err_obj, dict):
                        detail = str(err_obj.get("message") or err_obj.get("code") or "")
                    elif isinstance(err_obj, str):
                        detail = err_obj
                    if not detail and isinstance(parsed_err.get("msg"), str):
                        detail = parsed_err["msg"]
            detail = (detail or raw_text.strip()[:200] or f"HTTP {resp.status_code}").strip()
            raise GodApiError(f"God Agent 对话失败 ({resp.status_code}): {detail}", http_status=resp.status_code)

        reply_text = ""
        ctype = resp.headers.get("content-type", "").lower()
        stripped = raw_text.lstrip()
        if "text/event-stream" in ctype or stripped.startswith("data:"):
            chunks: list[str] = []
            for line in raw_text.splitlines():
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    ev = json.loads(data_str)
                except ValueError:
                    continue
                if isinstance(ev, dict):
                    if ev.get("error"):
                        err = ev["error"]
                        emsg = err.get("message") if isinstance(err, dict) else str(err)
                        raise GodApiError(f"God Agent 对话错误: {emsg or 'upstream error'}", http_status=502)
                    choices = ev.get("choices")
                    if isinstance(choices, list) and choices:
                        delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                            chunks.append(delta["content"])
            reply_text = "".join(chunks).strip()
        else:
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise GodApiError(
                    f"God Agent 对话返回了非 JSON 响应: {raw_text.strip()[:160]}",
                    http_status=502,
                ) from exc
            if isinstance(parsed, dict):
                if parsed.get("error"):
                    err = parsed["error"]
                    emsg = err.get("message") if isinstance(err, dict) else str(err)
                    raise GodApiError(f"God Agent 对话错误: {emsg or 'upstream error'}", http_status=502)
                if "code" in parsed and parsed.get("code") not in (0, None, 200):
                    raise GodApiError(
                        f"God Agent 对话失败: {parsed.get('msg') or parsed.get('message') or parsed.get('code')}",
                        code=int(parsed["code"]) if isinstance(parsed["code"], int) else -1,
                        http_status=502,
                    )
                choices = parsed.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    msg_obj = choices[0].get("message")
                    if isinstance(msg_obj, dict) and isinstance(msg_obj.get("content"), str):
                        reply_text = msg_obj["content"].strip()
                    elif isinstance(choices[0].get("text"), str):
                        reply_text = choices[0]["text"].strip()

        latest_credits: float | None = None
        uid = ""
        email = ""
        with contextlib.suppress(GodApiError):
            info = await self.fetch_account_info(rotated_rt)
            latest_credits = info.get("credits")
            uid = info.get("uid") or ""
            email = info.get("email") or ""
            rotated_rt = info.get("rotated_refresh_token") or rotated_rt

        return {
            "model": clean_model,
            "reply": reply_text[:200],
            "duration_ms": duration_ms,
            "credits": latest_credits,
            "uid": uid,
            "email": email,
            "rotated_refresh_token": rotated_rt,
            "message": f"已完成 God Agent 首聊 ({clean_model})",
        }

    async def risk_native_session(self, device_token: str = "") -> dict[str, Any]:
        """Fetch per-session risk parameters (sid/field/key/perm) from GET /user/risk/native-session."""
        headers = {"Authorization": f"Bearer {device_token}"} if device_token else {}
        data = await self._call("/user/risk/native-session", method="GET", headers=headers)
        return data if isinstance(data, dict) else {}

    def _risk_slots(self) -> list[Any]:
        """Build the 33-slot browser/device fingerprint array expected by the risk engine."""
        now_ms = int(time.time() * 1000)
        return [
            "", "", "1080x2400", -480, "zh-CN", "android",
            8, 0, 1, "", "", 0, 0, 1, 1, 0, 1,
            0, 0, 0, 0, 0, 0, 0, 0, 0,
            "app", self.device_id or "", "Android 15",
            0, GPTGOD_INSTALL_TS, GPTGOD_APP_VERSION, now_ms,
        ]

    @staticmethod
    def encode_risk_payload(session: dict[str, Any], slots: list[Any]) -> str:
        """perm-reorder slots -> JSON -> XOR with 16-byte key (i & 15) -> base64."""
        key = list(session.get("key") or [])
        perm = list(session.get("perm") or [])
        if len(key) < 16 or len(perm) != 33:
            raise GodApiError("风控会话参数不完整（key/perm）", http_status=502)
        if len(slots) != 33:
            raise GodApiError(f"风控载荷槽位应为 33，实际 {len(slots)}", http_status=502)
        ordered = [slots[i] for i in perm]
        raw = json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        buf = bytearray(raw)
        for i in range(len(buf)):
            buf[i] ^= key[i & 15]
        return base64.b64encode(bytes(buf)).decode("ascii")

    async def build_risk_body(self, device_token: str = "") -> dict[str, Any]:
        """Return the {_k: sid, <field>: encoded} body required by /user/checkin (empty when disabled)."""
        session = await self.risk_native_session(device_token)
        if not session.get("enabled") or not session.get("sid") or not session.get("field"):
            return {}
        encoded = self.encode_risk_payload(session, self._risk_slots())
        return {"_k": session["sid"], session["field"]: encoded}

    async def daily_checkin(self, refresh_token: str) -> dict[str, Any]:
        """Execute daily God Agent check-in (POST /user/checkin) and measure real balance delta."""
        rotated_rt = await self._ensure_authenticated(refresh_token)
        before_credits: float | None = None
        with contextlib.suppress(GodApiError):
            before_info = await self.fetch_account_info(rotated_rt)
            before_credits = before_info.get("credits")
            rotated_rt = before_info.get("rotated_refresh_token") or rotated_rt

        device_token = ""
        with contextlib.suppress(GodApiError):
            device_token, rotated_rt = await self.issue_device_token(rotated_rt)
        headers = {"Authorization": f"Bearer {device_token}"} if device_token else {}
        risk_body: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            risk_body = await self.build_risk_body(device_token)
        already_checked_in = False
        reported_earned = 0
        message = "签到成功"
        try:
            res = await self._call("/user/checkin", method="POST", json_body=risk_body, headers=headers)
            if isinstance(res, dict) and isinstance(res.get("credits"), (int, float)) and res["credits"] > 0:
                reported_earned = int(res["credits"])
        except GodApiError as exc:
            lower = str(exc).lower()
            if exc.code == -11 or any(k in str(exc) for k in ("已签到", "已经签到", "重复签到")) or "already" in lower or "重复" in str(exc):
                already_checked_in = True
                message = str(exc) or "今日已签到"
            else:
                raise

        info = await self.fetch_account_info(rotated_rt)
        after_credits = info.get("credits")
        if already_checked_in:
            earned = 0
        elif before_credits is not None and after_credits is not None:
            actual_delta = round(after_credits - before_credits)
            earned = max(0, actual_delta)
            if earned == 0:
                message = "今日已签（余额未增加）"
        else:
            earned = reported_earned

        return {
            "already_checked_in": already_checked_in,
            "credits_earned": earned,
            "message": message,
            "risk_session": bool(risk_body),
            "credits": after_credits,
            "uid": info["uid"],
            "email": info["email"],
            "rotated_refresh_token": info["rotated_refresh_token"] or rotated_rt,
        }

    async def list_api_keys(self, refresh_token: str = "") -> tuple[list[dict[str, Any]], str]:
        """List official API keys created on the GPT-GOD web dashboard (POST /user/api/list)."""
        rotated_rt = await self._ensure_authenticated(refresh_token)
        try:
            data = await self._call(
                "/user/api/list",
                method="POST",
                json_body={"current": 0, "pageSize": 100, "state": ""},
            )
        except GodApiError as exc:
            if exc.code == -4 and rotated_rt:
                rotated_rt = await self.login_with_refresh_token(rotated_rt)
                data = await self._call(
                    "/user/api/list",
                    method="POST",
                    json_body={"current": 0, "pageSize": 100, "state": ""},
                )
            else:
                raise
        items: list[dict[str, Any]] = []
        if isinstance(data, dict):
            raw_list = data.get("rows") if isinstance(data.get("rows"), list) else data.get("list") or []
        elif isinstance(data, list):
            raw_list = data
        else:
            raw_list = []
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            key_val = str(
                entry.get("secret") or entry.get("key") or entry.get("api_key") or entry.get("token") or ""
            ).strip()
            items.append(
                {
                    "id": str(entry.get("id") or ""),
                    "name": str(entry.get("title") or entry.get("name") or entry.get("remark") or "API Key"),
                    "key": key_val,
                    "secret_hint": str(entry.get("secret_hint") or ""),
                    "group_code": str(entry.get("group_code") or "default"),
                    "status": entry.get("status"),
                }
            )
        return items, rotated_rt

    async def create_api_key(
        self,
        refresh_token: str = "",
        *,
        title: str = "gptgodpool",
        group_code: str = "default",
        models: str = "",
        tokens: int | None = None,
        expire_time: str = "",
        is_admin: int = 0,
        ip_whitelist: str = "",
    ) -> tuple[dict[str, Any], str]:
        """Create a new official GPT-GOD API key via POST /user/api/create and return its full secret."""
        rotated_rt = await self._ensure_authenticated(refresh_token)
        payload = {
            "title": title.strip() or "gptgodpool",
            "group_code": group_code.strip() or "default",
            "models": models.strip(),
            "tokens": tokens,
            "expire_time": expire_time.strip(),
            "is_admin": 1 if is_admin else 0,
            "ip_whitelist": ip_whitelist.strip(),
        }
        try:
            data = await self._call("/user/api/create", method="POST", json_body=payload)
        except GodApiError as exc:
            if exc.code == -4 and rotated_rt:
                rotated_rt = await self.login_with_refresh_token(rotated_rt)
                data = await self._call("/user/api/create", method="POST", json_body=payload)
            else:
                raise
        if not isinstance(data, dict):
            raise GodApiError("创建官方 API Key 成功但上游未返回有效数据", http_status=502)
        secret = str(
            data.get("secret") or data.get("key") or data.get("api_key") or data.get("token") or ""
        ).strip()
        if not secret:
            raise GodApiError("创建官方 API Key 后上游未返回完整密钥 (secret)", http_status=502)
        return (
            {
                "id": str(data.get("id") or ""),
                "name": payload["title"],
                "key": secret,
                "group_code": payload["group_code"],
                "warning": str(data.get("warning") or ""),
            },
            rotated_rt,
        )

    async def rotate_api_key(
        self,
        key_id: str,
        refresh_token: str = "",
    ) -> tuple[dict[str, Any], str]:
        """Rotate an existing GPT-GOD official API key via POST /user/api/rotate to obtain a fresh secret."""
        clean_id = str(key_id).strip()
        if not clean_id:
            raise GodApiError("key_id 不能为空", code=-1, http_status=400)
        rotated_rt = await self._ensure_authenticated(refresh_token)
        payload_id: int | str = int(clean_id) if clean_id.isdigit() else clean_id
        try:
            data = await self._call("/user/api/rotate", method="POST", json_body={"id": payload_id})
        except GodApiError as exc:
            if exc.code == -4 and rotated_rt:
                rotated_rt = await self.login_with_refresh_token(rotated_rt)
                data = await self._call("/user/api/rotate", method="POST", json_body={"id": payload_id})
            else:
                raise
        if not isinstance(data, dict):
            raise GodApiError("轮换官方 API Key 失败：上游响应格式无效", http_status=502)
        secret = str(
            data.get("secret") or data.get("key") or data.get("api_key") or data.get("token") or ""
        ).strip()
        if not secret:
            raise GodApiError("轮换官方 API Key 后上游未返回完整密钥 (secret)", http_status=502)
        return {"id": clean_id, "key": secret}, rotated_rt

    async def fetch_default_pricing(self) -> dict[str, dict[str, Any]]:
        """Fetch live default-group pricing map from public GET /god-agent/groups."""
        try:
            groups = await self._call("/god-agent/groups", method="GET")
        except GodApiError:
            return {}
        if not isinstance(groups, list):
            return {}
        default_group = next(
            (g for g in groups if isinstance(g, dict) and (g.get("code") == "default" or g.get("is_default") == 1)),
            None,
        )
        if not isinstance(default_group, dict) or not isinstance(default_group.get("pricing"), dict):
            return {}
        return default_group["pricing"]

    async def fetch_models(self, api_key: str = "") -> list[dict[str, Any]]:
        """Fetch live model list from official GET /v1/models and merge default-group pricing."""
        cli = self._ensure_client()
        headers = {"Authorization": f"Bearer {api_key.strip()}"} if api_key.strip() else {}
        try:
            resp = await cli.get(
                f"{GPTGOD_OPENAI_BASE}/models",
                headers=headers,
                timeout=20.0,
            )
        except httpx.HTTPError as exc:
            raise GodApiError(f"拉取官方模型列表失败: {_fmt_http_error(exc)}", http_status=502) from exc
        if resp.status_code != 200:
            raise GodApiError(f"拉取官方模型列表失败 (HTTP {resp.status_code})", http_status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise GodApiError("官方 /v1/models 返回了无效 JSON", http_status=502) from exc
        raw_models = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_models, list) or not raw_models:
            raise GodApiError("官方 /v1/models 返回了空列表", http_status=502)

        pricing_map = await self.fetch_default_pricing()
        merged: list[dict[str, Any]] = []
        for m in raw_models:
            if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not m["id"].strip():
                continue
            mid = m["id"].strip()
            item = dict(m)
            pinfo = format_pricing_entry(pricing_map.get(mid))
            if pinfo:
                item.update(pinfo)
            merged.append(item)
        return merged

    async def close(self) -> None:
        await self.cancel_qr_login()
        self._has_session = False
        self._device_tokens.clear()
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None


class GodClientManager:
    """Keeps per-account GodAccountClient instances isolated by account_id + device_id + proxy."""

    def __init__(self, transport_factory=None, on_token_rotated=None):
        self._clients: dict[str, GodAccountClient] = {}
        self._lock = asyncio.Lock()
        self._transport_factory = transport_factory
        self._on_token_rotated = on_token_rotated

    def get_existing(self, account_id: str) -> GodAccountClient | None:
        return self._clients.get(account_id)

    async def get_or_create(
        self,
        account_id: str,
        *,
        device_id: str = "",
        device_name: str = "",
        proxy: str = "",
    ) -> GodAccountClient:
        old: GodAccountClient | None = None
        async with self._lock:
            existing = self._clients.get(account_id)
            norm_proxy = proxy.strip()
            norm_dev = device_id.strip()
            if existing is not None and (existing.device_id != norm_dev or existing.proxy != norm_proxy):
                if existing.auth_state.get("phase") not in ("waiting", "scanned", "verifying"):
                    old = self._clients.pop(account_id)
                    existing = None
            if existing is None:
                transport = self._transport_factory(account_id) if self._transport_factory else None
                existing = GodAccountClient(
                    account_id,
                    device_id=norm_dev,
                    device_name=device_name,
                    proxy=norm_proxy,
                    transport=transport,
                    on_token_rotated=self._on_token_rotated,
                )
                self._clients[account_id] = existing
            client = existing
        if old is not None:
            await old.close()
        return client

    async def evict(self, account_id: str) -> None:
        async with self._lock:
            old = self._clients.pop(account_id, None)
        if old is not None:
            await old.close()

    async def close(self) -> None:
        async with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for cli in clients:
            await cli.close()
