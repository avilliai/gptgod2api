from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__
from .batch_assist import BatchAssistConfig, BatchBrowserAssistCoordinator
from .browser_assist import BrowserAssistError, BrowserRegisterSession
from .email_pool import (
    CloudflareTempMailService,
    EmailInbox,
    EmailPoolError,
    OutlookPoolService,
    SecretsLedger,
)
from .god_client import GPTGOD_SITE_ORIGIN, GodApiError, GodClientManager
from .models import (
    AccountBundleImport,
    AccountCreate,
    AccountPatch,
    AgentChatRequest,
    ApiKeyCreate,
    ApiKeyPatch,
    AutoOAuthRequest,
    AutoOnboardRequest,
    BatchAutoOnboardRequest,
    BatchBrowserAssistStartRequest,
    BrowserAssistStartRequest,
    ChatRequest,
    ConfigPatch,
    EmailPoolBlacklistRequest,
    EmailPoolNextRequest,
    EmailPoolPollRequest,
    ProxyPoolAssignRequest,
    ProxyPoolSaveRequest,
    UpstreamApiKeyCreate,
    UpstreamApiKeyRotate,
)
from .pool import Pool, PoolUnavailable
from .proxy_pool import ProxyPool, mask_proxy_url
from .store import CST, Store, today_cst_date
from .tool_calling import (
    normalise_message_for_upstream,
    select_tools,
    validate_tools_declaration,
)
from .upstream import Upstream, UpstreamError


def create_app(
    data_dir: Path | None = None,
    *,
    god_transport_factory=None,
    upstream_transport_factory=None,
    outlook_pool: OutlookPoolService | None = None,
    cf_mail_service: CloudflareTempMailService | None = None,
    browser_session_factory=None,
    enable_schedulers: bool = True,
):
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(data_dir or Path(os.getenv("GPTGODPOOL_DATA_DIR", "data")))
        god_clients = GodClientManager(
            transport_factory=god_transport_factory,
            on_token_rotated=lambda aid, new_rt: store.patch_account(aid, {"refresh_token": new_rt}),
        )
        pool = Pool(store)
        upstream = Upstream(store, transport_factory=upstream_transport_factory)
        active_outlook = outlook_pool or OutlookPoolService(
            blacklist_file=store.directory / "outlook_email_blacklist.json"
        )
        active_cf = cf_mail_service or CloudflareTempMailService()
        secrets_ledger = SecretsLedger(store.directory / "auto-register" / "registration-secrets.json")

        app.state.store = store
        app.state.god_clients = god_clients
        app.state.pool = pool
        app.state.upstream = upstream
        app.state.outlook_pool = active_outlook
        app.state.cf_mail = active_cf
        app.state.secrets_ledger = secrets_ledger
        app.state.proxy_pool = ProxyPool(store)
        app.state.balance_sync_tasks = {}
        app.state.agent_chat_locks = {}
        app.state.browser_session_factory = browser_session_factory or BrowserRegisterSession
        app.state.browser_assist_state = {
            "phase": "idle",
            "email": "",
            "code": "",
            "filled_fields": [],
            "message": "",
            "error": "",
            "account": None,
        }
        app.state.browser_assist_task = None
        app.state.browser_assist_session = None

        async def _batch_onboard_cb(
            *,
            email: str,
            password: str,
            proxy: str = "",
            auto_create_apikey: bool = True,
            auto_checkin: bool = False,
        ) -> dict[str, Any]:
            return await auto_onboard_account(
                AutoOnboardRequest(
                    email=email,
                    password=password,
                    proxy=proxy,
                    auto_create_apikey=auto_create_apikey,
                    auto_checkin=auto_checkin,
                )
            )

        app.state.batch_assist = BatchBrowserAssistCoordinator(
            outlook_pool=active_outlook,
            cf_mail=active_cf,
            secrets_ledger=secrets_ledger,
            get_registered_emails=lambda: [a["email"] for a in store.accounts() if a.get("email")],
            onboard_callback=_batch_onboard_cb,
            proxy_pool=app.state.proxy_pool,
            browser_session_factory=app.state.browser_session_factory,
        )
        app.state.auto_checkin_enabled = store.get_bool_setting("auto_checkin_enabled", True)
        app.state.auto_agent_chat_enabled = store.get_bool_setting("auto_agent_chat_enabled", True)
        app.state.checkin_hour_cst = store.get_int_setting("checkin_hour_cst", 0)
        app.state.balance_refresh_minutes = store.get_int_setting("balance_refresh_minutes", 60)
        app.state.tool_calling_mode = store.get_setting("tool_calling_mode", "prompt") or "prompt"

        print(
            f"GPTGodPool {__version__} | Default model: {store.default_model()} | Admin key: {store.directory / 'admin.key'}",
            flush=True,
        )

        async def _scheduler_loop():
            last_balance_sync = 0.0
            agent_chat_retry_after: dict[str, float] = {}
            first_pass = True
            while True:
                await asyncio.sleep(10.0 if first_pass else 60.0)
                first_pass = False
                now_cst = datetime.now(CST)
                today_str = now_cst.strftime("%Y-%m-%d")

                # 0. One-time God Agent first chat backfill for already-authorized accounts
                if app.state.auto_agent_chat_enabled:
                    now_mono = time.monotonic()
                    for acct in store.accounts():
                        if (
                            not acct["enabled"]
                            or not acct["oauth_authorized"]
                            or acct.get("agent_chat_done")
                        ):
                            continue
                        if agent_chat_retry_after.get(acct["id"], 0.0) > now_mono:
                            continue
                        try:
                            await _run_account_agent_chat(acct)
                            agent_chat_retry_after.pop(acct["id"], None)
                        except Exception as exc:
                            agent_chat_retry_after[acct["id"]] = time.monotonic() + 900.0
                            with contextlib.suppress(Exception):
                                store.patch_account(acct["id"], {"agent_chat_msg": str(exc)[:200]})
                        await asyncio.sleep(2.0)

                # 1. Daily auto check-in for OAuth-authorized accounts
                if app.state.auto_checkin_enabled and now_cst.hour >= app.state.checkin_hour_cst:
                    for acct in store.accounts():
                        if (
                            not acct["enabled"]
                            or not acct["auto_checkin"]
                            or not acct["oauth_authorized"]
                            or acct["last_checkin_date"] == today_str
                        ):
                            continue
                        with contextlib.suppress(Exception):
                            await _run_account_checkin(acct)
                        await asyncio.sleep(2.0)

                # 2. Periodic balance sync
                interval_min = int(getattr(app.state, "balance_refresh_minutes", 0) or 0)
                now_mono = time.monotonic()
                if interval_min > 0 and (not last_balance_sync or (now_mono - last_balance_sync) >= interval_min * 60):
                    last_balance_sync = now_mono
                    for acct in store.accounts():
                        if not acct["enabled"] or not acct["oauth_authorized"]:
                            continue
                        with contextlib.suppress(Exception):
                            await _refresh_account_balance(acct)
                        await asyncio.sleep(1.0)

        sched_task = asyncio.create_task(_scheduler_loop()) if enable_schedulers else None
        try:
            yield
        finally:
            for btask in list(getattr(app.state, "balance_sync_tasks", {}).values()):
                if not btask.done():
                    btask.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await btask
            if getattr(app.state, "batch_assist", None) is not None:
                with contextlib.suppress(Exception):
                    await app.state.batch_assist.stop()
            if app.state.browser_assist_task is not None and not app.state.browser_assist_task.done():
                app.state.browser_assist_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await app.state.browser_assist_task
            if app.state.browser_assist_session is not None:
                with contextlib.suppress(Exception):
                    await app.state.browser_assist_session.close()
            if sched_task is not None:
                sched_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await sched_task
            await god_clients.close()
            store.close()

    app = FastAPI(
        title="GPTGodPool · GPT-GOD 多号签到与负载均衡网关",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.middleware("http")
    async def limits_and_headers(request: Request, call_next):
        limit = 32 * 1024 * 1024
        total = 0
        chunks = []
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                return JSONResponse(
                    {"error": {"message": "请求体超过 32 MiB", "type": "invalid_request_error"}}, 413
                )
            chunks.append(chunk)
        request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse(
            {"error": {"message": "请求参数无效", "type": "invalid_request_error", "details": errors}}, 422
        )

    @app.exception_handler(Exception)
    async def unhandled_error(request, exc):
        return JSONResponse(
            {
                "detail": f"服务器内部错误 ({type(exc).__name__}): {str(exc)[:200]}",
                "error": {"message": f"服务器内部错误 ({type(exc).__name__}): {str(exc)[:200]}", "type": "internal_error"},
            },
            500,
        )

    def admin(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), request.app.state.store.admin_key.encode()):
            raise HTTPException(401, "管理密钥无效")

    def api_access(request: Request) -> dict[str, Any]:
        raw = request.headers.get("authorization", "")
        token = raw[7:].strip() if raw.lower().startswith("bearer ") else request.headers.get("x-api-key", "").strip()
        key_item = request.app.state.store.verify_api_key(token)
        if not key_item:
            raise HTTPException(401, "API 密钥无效或已停用")
        request.state.api_key_item = key_item
        return key_item

    def get_account(account_id: str) -> dict[str, Any]:
        account = app.state.store.account(account_id)
        if not account:
            raise HTTPException(404, "账号不存在")
        return account

    async def _get_god_client(account: dict[str, Any]):
        return await app.state.god_clients.get_or_create(
            account["id"],
            device_id=account.get("device_id", ""),
            device_name=account.get("device_name", ""),
            proxy=account.get("proxy", ""),
        )

    async def _on_oauth_complete(
        account_id: str,
        refresh_token: str,
        user_info: dict[str, Any],
        *,
        run_agent_chat: bool = True,
    ):
        existing = app.state.store.account(account_id)
        patch: dict[str, Any] = {
            "oauth_authorized": True,
            "uid": user_info.get("uid") or "",
            "email": user_info.get("email") or "",
            "last_error": "",
        }
        if refresh_token:
            patch["refresh_token"] = refresh_token
        if user_info.get("credits") is not None:
            patch["credits"] = user_info["credits"]
            patch["credits_updated_at"] = time.time()
        if existing and not existing["has_api_key"] and existing["state"] in ("unconfigured", "authorizing"):
            patch["state"] = "oauth_only"
        elif existing and existing["has_api_key"]:
            patch["state"] = "ready"
        updated = app.state.store.patch_account(account_id, patch)
        if run_agent_chat and app.state.auto_agent_chat_enabled and updated and not updated.get("agent_chat_done"):
            with contextlib.suppress(Exception):
                await _run_account_agent_chat(updated)

    def _resolve_saved_password(account: dict[str, Any], email_override: str = "") -> str:
        db_pwd = app.state.store.account_password(account["id"])
        if db_pwd:
            return db_pwd
        lookup_email = (email_override or account.get("email") or "").strip()
        if lookup_email:
            return app.state.secrets_ledger.get(lookup_email)
        return ""

    async def _try_reauth_from_ledger(account: dict[str, Any], cli) -> str:
        email = (account.get("email") or "").strip()
        if not email:
            return ""
        saved_pwd = _resolve_saved_password(account, email)
        if not saved_pwd:
            return ""
        oauth_res = await cli.auto_oauth(email, saved_pwd)
        new_rt = oauth_res.get("refresh_token") or ""
        if new_rt:
            app.state.store.patch_account(
                account["id"],
                {"refresh_token": new_rt, "oauth_authorized": True, "password": saved_pwd},
            )
        return new_rt

    async def _refresh_account_balance(account: dict[str, Any]) -> dict[str, Any]:
        rt = app.state.store.account_refresh_token(account["id"])
        if not rt:
            raise GodApiError("账号尚未完成 OAuth 登录，无法查询积分余额", code=-4, http_status=401)
        cli = await _get_god_client(account)
        try:
            info = await cli.fetch_account_info(rt)
        except GodApiError as exc:
            err_lower = str(exc).lower()
            if exc.code == -4 or exc.http_status == 401 or "refresh token" in err_lower:
                healed_rt = await _try_reauth_from_ledger(account, cli)
                if healed_rt:
                    info = await cli.fetch_account_info(healed_rt)
                else:
                    raise
            else:
                raise
        patch: dict[str, Any] = {
            "uid": info.get("uid") or account.get("uid") or "",
            "email": info.get("email") or account.get("email") or "",
            "oauth_authorized": True,
        }
        if info.get("rotated_refresh_token"):
            patch["refresh_token"] = info["rotated_refresh_token"]
        if info.get("credits") is not None:
            new_credits = float(info["credits"])
            patch["credits"] = new_credits
            patch["credits_updated_at"] = time.time()
            prev_credits = account.get("credits")
            last_err_low = str(account.get("last_error") or "").lower()
            credit_related = (
                (prev_credits is not None and float(prev_credits) <= 0)
                or "积分" in last_err_low
                or "insufficient" in last_err_low
                or "quota" in last_err_low
                or "balance" in last_err_low
                or "402" in last_err_low
            )
            if new_credits > 0 and account.get("has_api_key") and account.get("state") == "cooldown" and credit_related:
                patch["state"] = "ready"
                patch["cooldown_until"] = 0
                patch["last_error"] = ""
        if info.get("checked_in") and account.get("last_checkin_date") != today_cst_date():
            patch["last_checkin_date"] = today_cst_date()
        return app.state.store.patch_account(account["id"], patch) or get_account(account["id"])

    def _schedule_balance_refresh(account_id: str, *, delay: float = 1.0) -> None:
        tasks: dict[str, asyncio.Task] = app.state.balance_sync_tasks
        existing = tasks.get(account_id)
        if existing is not None and not existing.done():
            return

        async def _delayed():
            try:
                if delay > 0:
                    await asyncio.sleep(delay)
                acct = app.state.store.account(account_id)
                if acct and acct.get("oauth_authorized"):
                    await _refresh_account_balance(acct)
            except Exception:
                pass
            finally:
                if tasks.get(account_id) is asyncio.current_task():
                    tasks.pop(account_id, None)

        tasks[account_id] = asyncio.create_task(_delayed())

    async def _run_account_checkin(account: dict[str, Any]) -> dict[str, Any]:
        rt = app.state.store.account_refresh_token(account["id"])
        if not rt:
            raise GodApiError("账号尚未完成 OAuth 登录，无法执行每日签到", code=-4, http_status=401)
        cli = await _get_god_client(account)
        try:
            result = await cli.daily_checkin(rt)
        except GodApiError as exc:
            err_lower = str(exc).lower()
            if exc.code == -4 or exc.http_status == 401 or "refresh token" in err_lower:
                healed_rt = await _try_reauth_from_ledger(account, cli)
                if healed_rt:
                    result = await cli.daily_checkin(healed_rt)
                else:
                    raise
            else:
                raise
        patch: dict[str, Any] = {
            "uid": result.get("uid") or account.get("uid") or "",
            "email": result.get("email") or account.get("email") or "",
            "oauth_authorized": True,
            "last_checkin_date": today_cst_date(),
            "last_checkin_at": time.time(),
            "last_checkin_msg": result.get("message") or "签到成功",
            "last_checkin_credits": int(result.get("credits_earned", 0)),
        }
        if result.get("credits") is not None:
            new_credits = float(result["credits"])
            patch["credits"] = new_credits
            patch["credits_updated_at"] = time.time()
            if new_credits > 0 and account.get("has_api_key") and account.get("state") == "cooldown":
                patch["state"] = "ready"
                patch["cooldown_until"] = 0
                patch["last_error"] = ""
        if result.get("rotated_refresh_token"):
            patch["refresh_token"] = result["rotated_refresh_token"]
        updated = app.state.store.patch_account(account["id"], patch) or get_account(account["id"])
        return {"account": updated, "result": result}

    async def _run_account_agent_chat(
        account: dict[str, Any],
        *,
        model: str | None = None,
        prompt: str = "hi",
        force: bool = False,
    ) -> dict[str, Any]:
        account_id = account["id"]
        lock = app.state.agent_chat_locks.setdefault(account_id, asyncio.Lock())
        async with lock:
            latest = app.state.store.account(account_id)
            if not latest:
                raise GodApiError("账号不存在", code=-1, http_status=404)
            if not force and latest.get("agent_chat_done"):
                return {
                    "account": latest,
                    "skipped": True,
                    "result": None,
                    "message": "该账号已完成过 God Agent 首聊",
                }
            rt = app.state.store.account_refresh_token(account_id)
            if not rt:
                raise GodApiError("账号尚未完成 OAuth 登录，无法发起 God Agent 首聊", code=-4, http_status=401)
            target_model = (model or "").strip() or app.state.store.agent_chat_model()
            cli = await _get_god_client(latest)
            req_id = "agentchat-" + uuid.uuid4().hex
            started = time.monotonic()
            try:
                try:
                    result = await cli.agent_chat_once(rt, model=target_model, prompt=prompt)
                except GodApiError as exc:
                    err_lower = str(exc).lower()
                    if exc.code == -4 or exc.http_status == 401 or "refresh token" in err_lower:
                        healed_rt = await _try_reauth_from_ledger(latest, cli)
                        if healed_rt:
                            result = await cli.agent_chat_once(healed_rt, model=target_model, prompt=prompt)
                        else:
                            raise
                    else:
                        raise
            except GodApiError as exc:
                dur = round((time.monotonic() - started) * 1000)
                app.state.store.patch_account(account_id, {"agent_chat_msg": str(exc)[:200]})
                app.state.store.log(
                    req_id, account_id, target_model, exc.http_status or 502, dur, 0, str(exc)[:200]
                )
                raise

            patch: dict[str, Any] = {
                "oauth_authorized": True,
                "agent_chat_done": True,
                "agent_chat_at": time.time(),
                "agent_chat_model": result["model"],
                "agent_chat_msg": result.get("message") or f"已完成 God Agent 首聊 ({result['model']})",
            }
            if result.get("uid"):
                patch["uid"] = result["uid"]
            if result.get("email"):
                patch["email"] = result["email"]
            if result.get("credits") is not None:
                patch["credits"] = result["credits"]
                patch["credits_updated_at"] = time.time()
            if result.get("rotated_refresh_token"):
                patch["refresh_token"] = result["rotated_refresh_token"]
            updated = app.state.store.patch_account(account_id, patch) or get_account(account_id)
            app.state.store.log(
                req_id,
                account_id,
                result["model"],
                200,
                int(result.get("duration_ms") or round((time.monotonic() - started) * 1000)),
                len(result.get("reply") or ""),
                "God Agent 首聊完成",
            )
            return {
                "account": updated,
                "skipped": False,
                "result": result,
                "message": patch["agent_chat_msg"],
            }

    # --- Health & Overview ---

    @app.get("/healthz")
    async def health():
        return {"status": "ok", "version": __version__, "default_model": app.state.store.default_model()}

    @app.get("/api/overview", dependencies=[Depends(admin)])
    async def overview():
        accounts = app.state.store.accounts()
        for account in accounts:
            account["inflight"] = app.state.pool.inflight[account["id"]]
        pp = app.state.proxy_pool.summary()
        return {
            "accounts": accounts,
            "keys": app.state.store.api_keys(),
            "stats": app.state.store.stats(),
            "version": __version__,
            "today_cst": today_cst_date(),
            "default_model": app.state.store.default_model(),
            "auto_checkin_enabled": app.state.auto_checkin_enabled,
            "auto_agent_chat_enabled": app.state.auto_agent_chat_enabled,
            "agent_chat_model": app.state.store.agent_chat_model(),
            "checkin_hour_cst": app.state.checkin_hour_cst,
            "balance_refresh_minutes": app.state.balance_refresh_minutes,
            "tool_calling_mode": app.state.tool_calling_mode,
            "proxy_pool": {
                "count": pp["count"],
                "bound_count": pp["bound_count"],
                "free_count": pp["free_count"],
                "exclusive": pp["exclusive"],
            },
        }

    @app.get("/api/config", dependencies=[Depends(admin)])
    async def get_config():
        return {
            "api_key": app.state.store.api_key,
            "keys": app.state.store.api_keys(),
            "default_model": app.state.store.default_model(),
            "models": app.state.store.catalog(),
            "version": __version__,
            "strategy": "credits-first-weighted-least-connections",
            "auto_checkin_enabled": app.state.auto_checkin_enabled,
            "auto_agent_chat_enabled": app.state.auto_agent_chat_enabled,
            "agent_chat_model": app.state.store.agent_chat_model(),
            "checkin_hour_cst": app.state.checkin_hour_cst,
            "balance_refresh_minutes": app.state.balance_refresh_minutes,
            "tool_calling_mode": app.state.tool_calling_mode,
        }

    @app.patch("/api/config", dependencies=[Depends(admin)])
    async def patch_config(patch: ConfigPatch):
        if patch.default_model is not None:
            app.state.store.set_setting("default_model", patch.default_model.strip())
        if patch.auto_checkin_enabled is not None:
            app.state.auto_checkin_enabled = patch.auto_checkin_enabled
            app.state.store.set_setting("auto_checkin_enabled", "1" if patch.auto_checkin_enabled else "0")
        if patch.auto_agent_chat_enabled is not None:
            app.state.auto_agent_chat_enabled = patch.auto_agent_chat_enabled
            app.state.store.set_setting("auto_agent_chat_enabled", "1" if patch.auto_agent_chat_enabled else "0")
        if patch.agent_chat_model is not None:
            app.state.store.set_setting("agent_chat_model", patch.agent_chat_model.strip())
        if patch.checkin_hour_cst is not None:
            app.state.checkin_hour_cst = patch.checkin_hour_cst
            app.state.store.set_setting("checkin_hour_cst", str(patch.checkin_hour_cst))
        if patch.balance_refresh_minutes is not None:
            app.state.balance_refresh_minutes = patch.balance_refresh_minutes
            app.state.store.set_setting("balance_refresh_minutes", str(patch.balance_refresh_minutes))
        if patch.tool_calling_mode is not None:
            app.state.tool_calling_mode = patch.tool_calling_mode
            app.state.store.set_setting("tool_calling_mode", patch.tool_calling_mode)
        return {
            "default_model": app.state.store.default_model(),
            "auto_checkin_enabled": app.state.auto_checkin_enabled,
            "auto_agent_chat_enabled": app.state.auto_agent_chat_enabled,
            "agent_chat_model": app.state.store.agent_chat_model(),
            "checkin_hour_cst": app.state.checkin_hour_cst,
            "balance_refresh_minutes": app.state.balance_refresh_minutes,
            "tool_calling_mode": app.state.tool_calling_mode,
        }

    # --- Accounts, OAuth Login, Daily Check-In & Balance ---

    @app.post("/api/accounts", dependencies=[Depends(admin)], status_code=201)
    async def add_account(account: AccountCreate):
        if len(app.state.store.accounts()) >= 1000:
            raise HTTPException(409, "账号数已达到 1000 个")
        proxy_value = account.proxy.strip()
        if account.auto_assign_proxy and not proxy_value:
            picked = app.state.proxy_pool.allocate_next()
            if picked is None:
                pp = app.state.proxy_pool.summary()
                if pp["count"] == 0:
                    raise HTTPException(400, "代理池为空，请先点击「代理池」配置代理节点或取消自动分配")
                raise HTTPException(409, "代理池已无空闲代理（严格一节点一账号模式），请扩容代理池或手动填写代理")
            proxy_value = picked.url
        effective = account.model_copy(update={"proxy": proxy_value})
        return app.state.store.create_account(effective)

    @app.patch("/api/accounts/{account_id}", dependencies=[Depends(admin)])
    async def patch_account(account_id: str, patch: AccountPatch):
        get_account(account_id)
        values = patch.model_dump(exclude_none=True)
        updated = app.state.store.patch_account(account_id, values)
        if "proxy" in values:
            await app.state.god_clients.evict(account_id)
        return updated

    @app.delete("/api/accounts/{account_id}", dependencies=[Depends(admin)], status_code=204)
    async def remove_account(account_id: str):
        get_account(account_id)
        if app.state.pool.inflight[account_id]:
            raise HTTPException(409, "账号仍有运行中的请求")
        await app.state.god_clients.evict(account_id)
        app.state.agent_chat_locks.pop(account_id, None)
        app.state.store.delete_account(account_id)

    @app.post("/api/accounts/{account_id}/login", dependencies=[Depends(admin)])
    async def start_oauth_login(account_id: str):
        account = app.state.store.ensure_account_device(account_id) or get_account(account_id)
        cli = await _get_god_client(account)
        try:
            auth_state = await cli.start_qr_login(on_complete=_on_oauth_complete)
        except GodApiError as exc:
            raise HTTPException(502, str(exc)) from exc
        if not account["has_api_key"]:
            app.state.store.patch_account(account_id, {"state": "authorizing", "last_error": ""})
        saved_pwd = _resolve_saved_password(account)
        return {
            "phase": auth_state["phase"],
            "code": auth_state["code"],
            "display_code": auth_state["display_code"],
            "login_url": auth_state["login_url"],
            "expires_at": auth_state["expires_at"],
            "device_id": account["device_id"],
            "device_name": account["device_name"],
            "email": account.get("email") or "",
            "saved_password": saved_pwd,
            "has_saved_password": bool(saved_pwd),
        }

    @app.get("/api/accounts/{account_id}/login/status", dependencies=[Depends(admin)])
    async def oauth_login_status(account_id: str):
        account = get_account(account_id)
        cli = app.state.god_clients.get_existing(account_id)
        if not cli:
            return {"phase": "idle", "error": "", "account": account}
        state = dict(cli.auth_state)
        return {
            "phase": state.get("phase", "idle"),
            "error": state.get("error", ""),
            "display_code": state.get("display_code", ""),
            "login_url": state.get("login_url"),
            "account": app.state.store.account(account_id),
        }

    @app.post("/api/accounts/{account_id}/login/cancel", dependencies=[Depends(admin)])
    async def cancel_oauth_login(account_id: str):
        account = get_account(account_id)
        cli = app.state.god_clients.get_existing(account_id)
        if cli:
            await cli.cancel_qr_login()
        if account["state"] == "authorizing":
            next_state = "ready" if account["has_api_key"] else ("oauth_only" if account["oauth_authorized"] else "unconfigured")
            app.state.store.patch_account(account_id, {"state": next_state})
        return {"ok": True}

    @app.post("/api/accounts/{account_id}/checkin", dependencies=[Depends(admin)])
    async def checkin_account(account_id: str):
        account = get_account(account_id)
        try:
            return await _run_account_checkin(account)
        except GodApiError as exc:
            app.state.store.patch_account(account_id, {"last_checkin_msg": str(exc)[:200]})
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc

    @app.post("/api/accounts/checkin", dependencies=[Depends(admin)])
    async def checkin_all_accounts(force: bool = False):
        today_str = today_cst_date()
        checked = 0
        skipped = 0
        errors: list[dict[str, str]] = []
        for acct in app.state.store.accounts():
            if not acct["enabled"] or not acct["oauth_authorized"]:
                continue
            if not force and acct["last_checkin_date"] == today_str:
                skipped += 1
                continue
            try:
                await _run_account_checkin(acct)
                checked += 1
            except GodApiError as exc:
                errors.append({"id": acct["id"], "name": acct["name"], "error": str(exc)})
        return {"checked": checked, "skipped": skipped, "errors": errors}

    @app.post("/api/accounts/{account_id}/agent-chat", dependencies=[Depends(admin)])
    async def agent_chat_account(
        account_id: str,
        body: AgentChatRequest | None = None,
        force: bool = False,
    ):
        account = get_account(account_id)
        eff_force = force or (body.force if body else False)
        eff_model = body.model if body else None
        eff_prompt = body.prompt if body else "hi"
        try:
            return await _run_account_agent_chat(
                account, model=eff_model, prompt=eff_prompt, force=eff_force
            )
        except GodApiError as exc:
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc

    @app.post("/api/accounts/agent-chat", dependencies=[Depends(admin)])
    async def agent_chat_all_accounts(
        body: AgentChatRequest | None = None,
        force: bool = False,
    ):
        eff_force = force or (body.force if body else False)
        eff_model = body.model if body else None
        eff_prompt = body.prompt if body else "hi"
        completed = 0
        skipped = 0
        errors: list[dict[str, str]] = []
        results: list[dict[str, Any]] = []
        for acct in app.state.store.accounts():
            if not acct["enabled"] or not acct["oauth_authorized"]:
                continue
            if not eff_force and acct.get("agent_chat_done"):
                skipped += 1
                continue
            try:
                res = await _run_account_agent_chat(
                    acct, model=eff_model, prompt=eff_prompt, force=eff_force
                )
                if res.get("skipped"):
                    skipped += 1
                else:
                    completed += 1
                    results.append(
                        {
                            "id": acct["id"],
                            "name": acct["name"],
                            "model": (res.get("result") or {}).get("model") or app.state.store.agent_chat_model(),
                            "credits": res["account"].get("credits"),
                        }
                    )
            except GodApiError as exc:
                errors.append({"id": acct["id"], "name": acct["name"], "error": str(exc)})
        return {"completed": completed, "skipped": skipped, "errors": errors, "results": results}

    @app.post("/api/accounts/{account_id}/refresh", dependencies=[Depends(admin)])
    async def refresh_account(account_id: str):
        account = get_account(account_id)
        try:
            updated = await _refresh_account_balance(account)
            return {"account": updated}
        except GodApiError as exc:
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc

    @app.post("/api/accounts/refresh", dependencies=[Depends(admin)])
    async def refresh_all_accounts():
        refreshed = 0
        errors: list[dict[str, str]] = []
        for acct in app.state.store.accounts():
            if not acct["oauth_authorized"]:
                continue
            try:
                await _refresh_account_balance(acct)
                refreshed += 1
            except GodApiError as exc:
                errors.append({"id": acct["id"], "name": acct["name"], "error": str(exc)})
        return {"refreshed": refreshed, "errors": errors}

    @app.get("/api/accounts/{account_id}/apikeys", dependencies=[Depends(admin)])
    async def list_account_upstream_apikeys(account_id: str):
        account = get_account(account_id)
        rt = app.state.store.account_refresh_token(account_id)
        if not rt:
            raise HTTPException(409, "请先完成 OAuth 登录，才能自动拉取该账号的官方 API Key 列表")
        cli = await _get_god_client(account)
        try:
            items, rotated_rt = await cli.list_api_keys(rt)
        except GodApiError as exc:
            raise HTTPException(502, str(exc)) from exc
        if rotated_rt and rotated_rt != rt:
            app.state.store.patch_account(account_id, {"refresh_token": rotated_rt})
        return {"keys": items}

    @app.post("/api/accounts/{account_id}/apikeys", dependencies=[Depends(admin)], status_code=201)
    async def create_account_upstream_apikey(account_id: str, body: UpstreamApiKeyCreate):
        account = get_account(account_id)
        rt = app.state.store.account_refresh_token(account_id)
        if not rt:
            raise HTTPException(409, "请先完成 OAuth 登录，才能在该账号下创建官方 API Key")
        cli = await _get_god_client(account)
        try:
            created, rotated_rt = await cli.create_api_key(
                rt,
                title=body.title,
                group_code=body.group_code,
                models=body.models,
                tokens=body.tokens,
                expire_time=body.expire_time,
                ip_whitelist=body.ip_whitelist,
            )
        except GodApiError as exc:
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc
        patch: dict[str, Any] = {}
        if rotated_rt and rotated_rt != rt:
            patch["refresh_token"] = rotated_rt
        if body.bind:
            patch["api_key"] = created["key"]
        updated = app.state.store.patch_account(account_id, patch) if patch else get_account(account_id)
        return {"key_item": created, "bound": body.bind, "account": updated}

    @app.post("/api/accounts/{account_id}/apikeys/{upstream_key_id}/rotate", dependencies=[Depends(admin)])
    async def rotate_account_upstream_apikey(
        account_id: str,
        upstream_key_id: str,
        body: UpstreamApiKeyRotate,
    ):
        account = get_account(account_id)
        rt = app.state.store.account_refresh_token(account_id)
        if not rt:
            raise HTTPException(409, "请先完成 OAuth 登录，才能轮换该账号的官方 API Key")
        cli = await _get_god_client(account)
        try:
            rotated, rotated_rt = await cli.rotate_api_key(upstream_key_id, rt)
        except GodApiError as exc:
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc
        patch: dict[str, Any] = {}
        if rotated_rt and rotated_rt != rt:
            patch["refresh_token"] = rotated_rt
        if body.bind:
            patch["api_key"] = rotated["key"]
        updated = app.state.store.patch_account(account_id, patch) if patch else get_account(account_id)
        return {"key_item": rotated, "bound": body.bind, "account": updated}

    async def _run_auto_oauth_for_account(
        account: dict[str, Any],
        *,
        email: str,
        password: str,
        auto_create_apikey: bool = True,
        force_create_apikey: bool = False,
        api_key_title: str = "gptgodpool",
        auto_checkin: bool = False,
        auto_agent_chat: bool = True,
    ) -> dict[str, Any]:
        account_id = account["id"]
        ensured = app.state.store.ensure_account_device(account_id) or account
        cli = await _get_god_client(ensured)
        oauth_res = await cli.auto_oauth(email, password)
        user_info = dict(oauth_res.get("user") or {})
        if not user_info.get("email"):
            user_info["email"] = email.strip()
        await _on_oauth_complete(account_id, oauth_res["refresh_token"], user_info, run_agent_chat=False)
        app.state.store.patch_account(account_id, {"password": password})
        app.state.secrets_ledger.get_or_create(email.strip(), password=password)
        updated = get_account(account_id)

        api_key_created = False
        created_key_item: dict[str, Any] | None = None
        if auto_create_apikey and (force_create_apikey or not updated["has_api_key"]):
            created_key_item, rotated_rt = await cli.create_api_key(
                refresh_token="",
                title=api_key_title,
            )
            patch: dict[str, Any] = {"api_key": created_key_item["key"]}
            if rotated_rt:
                patch["refresh_token"] = rotated_rt
            updated = app.state.store.patch_account(account_id, patch) or get_account(account_id)
            api_key_created = True

        checkin_res: dict[str, Any] | None = None
        if auto_checkin:
            ck = await _run_account_checkin(updated)
            updated = ck["account"]
            checkin_res = ck["result"]

        agent_chat_res: dict[str, Any] | None = None
        if auto_agent_chat and app.state.auto_agent_chat_enabled and not updated.get("agent_chat_done"):
            try:
                ac = await _run_account_agent_chat(updated)
                updated = ac["account"]
                agent_chat_res = ac.get("result")
            except GodApiError as exc:
                agent_chat_res = {"ok": False, "error": str(exc)}

        return {
            "account": updated,
            "api_key_created": api_key_created,
            "key_item": created_key_item,
            "checkin": checkin_res,
            "agent_chat": agent_chat_res,
        }

    @app.post("/api/accounts/{account_id}/auto-oauth", dependencies=[Depends(admin)])
    async def auto_oauth_account(account_id: str, body: AutoOAuthRequest):
        account = get_account(account_id)
        effective_email = (body.email or account.get("email") or "").strip()
        if not effective_email:
            raise HTTPException(400, "该账号未记录邮箱，请填写 GPT-GOD 邮箱")
        effective_password = body.password.strip() or _resolve_saved_password(account, effective_email)
        if not effective_password:
            raise HTTPException(400, "本地数据库与凭据账本中未找到该账号密码，请手动填写密码")
        try:
            return await _run_auto_oauth_for_account(
                account,
                email=effective_email,
                password=effective_password,
                auto_create_apikey=body.auto_create_apikey,
                force_create_apikey=body.force_create_apikey,
                api_key_title=body.api_key_title,
                auto_checkin=body.auto_checkin,
                auto_agent_chat=body.auto_agent_chat,
            )
        except GodApiError as exc:
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc

    @app.post("/api/accounts/auto-onboard", dependencies=[Depends(admin)])
    async def auto_onboard_account(body: AutoOnboardRequest):
        clean_email = body.email.strip()
        existing = app.state.store.find_account_by_email(clean_email)
        created_account = False
        if existing is None:
            if len(app.state.store.accounts()) >= 1000:
                raise HTTPException(409, "账号数已达到 1000 个")
            display_name = body.name.strip() or clean_email.split("@", 1)[0][:80] or "GPT-GOD 账号"
            existing = app.state.store.create_account(
                AccountCreate(
                    name=display_name,
                    api_key="",
                    proxy=body.proxy,
                    weight=body.weight,
                    max_concurrency=body.max_concurrency,
                )
            )
            app.state.store.patch_account(existing["id"], {"email": clean_email})
            created_account = True
        elif body.proxy.strip() and body.proxy.strip() != existing["proxy"]:
            existing = app.state.store.patch_account(existing["id"], {"proxy": body.proxy.strip()}) or existing
            await app.state.god_clients.evict(existing["id"])

        try:
            result = await _run_auto_oauth_for_account(
                existing,
                email=clean_email,
                password=body.password,
                auto_create_apikey=body.auto_create_apikey,
                force_create_apikey=body.force_create_apikey,
                api_key_title=body.api_key_title,
                auto_checkin=body.auto_checkin,
                auto_agent_chat=body.auto_agent_chat,
            )
        except GodApiError as exc:
            if created_account:
                await app.state.god_clients.evict(existing["id"])
                app.state.store.delete_account(existing["id"])
            raise HTTPException(exc.http_status if 400 <= exc.http_status < 500 else 502, str(exc)) from exc

        app.state.secrets_ledger.get_or_create(clean_email, password=body.password)
        return {**result, "created_account": created_account}

    @app.post("/api/accounts/auto-onboard/batch", dependencies=[Depends(admin)])
    async def batch_auto_onboard(body: BatchAutoOnboardRequest):
        succeeded = 0
        failed = 0
        results: list[dict[str, Any]] = []
        for item in body.items:
            try:
                res = await auto_onboard_account(item)
                succeeded += 1
                results.append(
                    {
                        "email": item.email.strip(),
                        "status": "success",
                        "account_id": res["account"]["id"],
                        "api_key_created": res["api_key_created"],
                        "credits": res["account"].get("credits"),
                    }
                )
            except HTTPException as exc:
                failed += 1
                results.append(
                    {
                        "email": item.email.strip(),
                        "status": "failed",
                        "error": str(exc.detail),
                    }
                )
        return {"succeeded": succeeded, "failed": failed, "results": results}

    # --- Email Pool (Outlook IMAP + Optional Cloudflare Temp Mail) ---

    @app.get("/api/email-pool/status", dependencies=[Depends(admin)])
    async def email_pool_status():
        reg_emails = [a["email"] for a in app.state.store.accounts() if a.get("email")]
        outlook_stats = app.state.outlook_pool.stats(reg_emails)
        return {
            "outlook": outlook_stats,
            "cloudflare_configured": app.state.cf_mail.configured,
            "saved_secrets": len(app.state.secrets_ledger.load()),
            "register_url": f"{GPTGOD_SITE_ORIGIN}/register",
            "captcha_note": "gptgod.online 注册有图形验证码 (/user/bot/code) 与动态反爬校验保护。",
        }

    @app.post("/api/email-pool/next", dependencies=[Depends(admin)])
    async def email_pool_next(body: EmailPoolNextRequest):
        if body.provider == "cloudflare":
            try:
                inbox = await app.state.cf_mail.create_email()
            except EmailPoolError as exc:
                raise HTTPException(400, str(exc)) from exc
            password = (
                app.state.secrets_ledger.get_or_create(inbox.address) if body.generate_password else ""
            )
            return {
                "provider": "cloudflare",
                "email": inbox.address,
                "token": inbox.token,
                "password": password,
                "register_url": f"{GPTGOD_SITE_ORIGIN}/register",
                "requested_at": time.time(),
            }

        reg_emails = [a["email"] for a in app.state.store.accounts() if a.get("email")]
        pending = app.state.outlook_pool.pending(reg_emails)
        if not pending:
            raise HTTPException(
                404,
                f"Outlook 邮箱池无待使用邮箱（文件: {app.state.outlook_pool.account_path}）",
            )
        picked = pending[0]
        password = (
            app.state.secrets_ledger.get_or_create(picked.address) if body.generate_password else ""
        )
        return {
            "provider": "outlook",
            "email": picked.address,
            "token": "",
            "password": password,
            "remaining": max(0, len(pending) - 1),
            "register_url": f"{GPTGOD_SITE_ORIGIN}/register",
            "requested_at": time.time(),
        }

    @app.post("/api/email-pool/poll-code", dependencies=[Depends(admin)])
    async def email_pool_poll_code(body: EmailPoolPollRequest):
        clean_email = body.email.strip()
        try:
            if body.provider == "cloudflare":
                if not body.token.strip():
                    raise HTTPException(400, "Cloudflare 临时邮箱需要传入 token")
                inbox = EmailInbox(
                    address=clean_email,
                    token=body.token.strip(),
                    service_type="cloudflare",
                    created_at=body.min_timestamp or time.time(),
                )
                code = await app.state.cf_mail.poll_verification_code(
                    inbox,
                    timeout=body.timeout,
                    interval=body.interval,
                )
                return {"email": clean_email, "code": code, "provider": "cloudflare"}

            app.state.outlook_pool.reload()
            acc = app.state.outlook_pool.find_account(clean_email)
            if acc is None:
                raise HTTPException(404, f"邮箱不在 Outlook 邮箱池中: {clean_email}")
            code = await app.state.outlook_pool.poll_verification_code(
                acc,
                timeout=body.timeout,
                interval=body.interval,
                min_timestamp=body.min_timestamp,
            )
            return {"email": clean_email, "code": code, "provider": "outlook"}
        except EmailPoolError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/api/email-pool/blacklist", dependencies=[Depends(admin)])
    async def email_pool_blacklist(body: EmailPoolBlacklistRequest):
        app.state.outlook_pool.blacklist(body.email, body.reason)
        return {"ok": True, "email": body.email.strip().lower()}

    async def _stop_browser_assist() -> None:
        task = app.state.browser_assist_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        app.state.browser_assist_task = None
        sess = app.state.browser_assist_session
        app.state.browser_assist_session = None
        if sess is not None:
            with contextlib.suppress(Exception):
                await sess.close()

    @app.post("/api/email-pool/browser-assist/start", dependencies=[Depends(admin)])
    async def start_browser_assist(body: BrowserAssistStartRequest):
        await _stop_browser_assist()
        clean_email = body.email.strip()
        app.state.secrets_ledger.get_or_create(clean_email, password=body.password)

        assigned_proxy = body.proxy.strip()
        assigned_label = ""
        if not assigned_proxy and body.use_proxy_pool and app.state.proxy_pool.entries():
            picked = app.state.proxy_pool.allocate_next()
            if picked is None:
                raise HTTPException(
                    409,
                    "代理池中已无空闲独占代理节点，请在「代理池」中补充节点、取消勾选代理池或关闭独占模式",
                )
            assigned_proxy = picked.url
            assigned_label = picked.label

        outlook_acc = None
        if body.provider == "outlook":
            app.state.outlook_pool.reload()
            outlook_acc = app.state.outlook_pool.find_account(clean_email)

        proxy_hint = f" ({mask_proxy_url(assigned_proxy)}{' · ' + assigned_label if assigned_label else ''})" if assigned_proxy else ""
        state = {
            "phase": "launching",
            "email": clean_email,
            "proxy": mask_proxy_url(assigned_proxy) if assigned_proxy else "",
            "proxy_label": assigned_label,
            "code": "",
            "filled_fields": [],
            "message": f"正在启动可见 Chrome/Edge 浏览器{proxy_hint}并加载 gptgod.online/register…",
            "error": "",
            "account": None,
        }
        app.state.browser_assist_state = state

        async def _runner():
            session = app.state.browser_session_factory(
                email=clean_email,
                password=body.password,
                invite_code=body.invite_code,
                proxy=assigned_proxy,
            )
            app.state.browser_assist_session = session
            started_ts = time.time()
            poll_task: asyncio.Task | None = None
            try:
                fill_res = await session.start()
                state["filled_fields"] = list(fill_res.get("filled") or ["email", "password", "password_confirm"])
                state["phase"] = "waiting_user"
                state["message"] = (
                    "已自动填好邮箱与密码！请在弹出的浏览器中点击发送验证码并手动完成图形验证码；"
                    "后台正在自动监听邮箱，收到 4 位验证码后将自动填入，提交注册后自动执行 OAuth 与建 Key。"
                )

                async def _poll_and_fill_code():
                    try:
                        if body.provider == "cloudflare" and body.token.strip():
                            inbox = EmailInbox(
                                address=clean_email,
                                token=body.token.strip(),
                                service_type="cloudflare",
                                created_at=started_ts,
                            )
                            code = await app.state.cf_mail.poll_verification_code(
                                inbox, timeout=body.mail_timeout, interval=3
                            )
                        elif outlook_acc is not None:
                            code = await app.state.outlook_pool.poll_verification_code(
                                outlook_acc,
                                timeout=body.mail_timeout,
                                interval=3,
                                min_timestamp=started_ts,
                            )
                        else:
                            return
                        state["code"] = code
                        with contextlib.suppress(BrowserAssistError):
                            await session.fill_verification_code(code)
                            if "code" not in state["filled_fields"]:
                                state["filled_fields"].append("code")
                            if body.auto_submit:
                                await asyncio.sleep(0.35)
                                submit_res = await session.submit_registration()
                                if submit_res.get("clicked") and state["phase"] == "waiting_user":
                                    state["phase"] = "code_filled"
                                    state["message"] = (
                                        f"已收到 4 位验证码 ({code}) 并自动填入且点击创建账号，等待注册跳转…"
                                    )
                                    return
                        if state["phase"] == "waiting_user":
                            state["phase"] = "code_filled"
                            state["message"] = (
                                f"已收到 4 位验证码 ({code}) 并自动填入浏览器，请直接点击「注册」提交！"
                            )
                    except EmailPoolError as exc:
                        if state["phase"] == "waiting_user":
                            state["message"] = f"邮箱自动拉码未命中（{exc}），你仍可在浏览器中手动输入验证码。"

                if (body.provider == "cloudflare" and body.token.strip()) or outlook_acc is not None:
                    poll_task = asyncio.create_task(_poll_and_fill_code())

                completed = await session.wait_until_registered(
                    timeout=float(body.register_timeout), poll_interval=1.0
                )
                if poll_task is not None and not poll_task.done():
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poll_task

                if not completed:
                    state["phase"] = "cancelled"
                    state["message"] = "浏览器已关闭或等待注册提交超时"
                    return

                await session.close()
                app.state.browser_assist_session = None

                state["phase"] = "onboarding"
                state["message"] = "检测到浏览器已完成注册，正在自动执行 OAuth 授权与创建官方 API Key…"
                onboard_res = await auto_onboard_account(
                    AutoOnboardRequest(
                        email=clean_email,
                        password=body.password,
                        proxy=assigned_proxy,
                        auto_create_apikey=body.auto_create_apikey,
                        auto_checkin=body.auto_checkin,
                    )
                )
                state["account"] = onboard_res["account"]
                state["phase"] = "succeeded"
                state["message"] = (
                    f"注册接入完成！已自动 OAuth 授权"
                    f"{'并创建绑定官方 API Key' if onboard_res.get('api_key_created') else ''}。"
                )
            except asyncio.CancelledError:
                state["phase"] = "cancelled"
                state["message"] = "已取消浏览器辅助注册"
                raise
            except (BrowserAssistError, HTTPException, GodApiError, Exception) as exc:
                detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                state["phase"] = "failed"
                state["error"] = str(detail)
                state["message"] = f"浏览器辅助注册失败：{detail}"
            finally:
                if poll_task is not None and not poll_task.done():
                    poll_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await poll_task
                if app.state.browser_assist_session is session:
                    app.state.browser_assist_session = None
                with contextlib.suppress(Exception):
                    await session.close()

        app.state.browser_assist_task = asyncio.create_task(_runner())
        return dict(state)

    @app.get("/api/email-pool/browser-assist/status", dependencies=[Depends(admin)])
    async def browser_assist_status():
        return dict(app.state.browser_assist_state)

    @app.post("/api/email-pool/browser-assist/cancel", dependencies=[Depends(admin)])
    async def cancel_browser_assist():
        await _stop_browser_assist()
        app.state.browser_assist_state["phase"] = "cancelled"
        app.state.browser_assist_state["message"] = "已取消浏览器辅助注册"
        return {"ok": True}

    @app.post("/api/email-pool/batch-assist/start", dependencies=[Depends(admin)])
    async def start_batch_browser_assist(body: BatchBrowserAssistStartRequest):
        await _stop_browser_assist()
        if body.provider == "outlook":
            reg_emails = [a["email"] for a in app.state.store.accounts() if a.get("email")]
            if not app.state.outlook_pool.pending(reg_emails):
                raise HTTPException(
                    404,
                    f"Outlook 邮箱池无待使用邮箱（文件: {app.state.outlook_pool.account_path}）",
                )
        elif not app.state.cf_mail.configured:
            raise HTTPException(
                400,
                "Cloudflare 临时邮箱未配置：请设置 GPTGODPOOL_CF_WORKER_DOMAIN / GPTGODPOOL_CF_EMAIL_DOMAIN / GPTGODPOOL_CF_ADMIN_PASSWORD",
            )
        if not body.proxy.strip() and body.use_proxy_pool and app.state.proxy_pool.entries():
            pp = app.state.proxy_pool.summary()
            if pp["exclusive"] and pp["free_count"] == 0:
                raise HTTPException(
                    409,
                    "代理池中已无空闲独占代理节点，请先在「代理池」中补充节点或关闭独占模式",
                )
        cfg = BatchAssistConfig(
            target_count=body.target_count,
            concurrency=body.concurrency,
            provider=body.provider,
            invite_code=body.invite_code,
            proxy=body.proxy,
            use_proxy_pool=body.use_proxy_pool,
            auto_submit=body.auto_submit,
            auto_create_apikey=body.auto_create_apikey,
            auto_checkin=body.auto_checkin,
            mail_timeout=body.mail_timeout,
            register_timeout=body.register_timeout,
        )
        return await app.state.batch_assist.start(cfg)

    # --- Proxy Pool (1-to-1 Account Binding / Clash Verge Multi-Port Support) ---

    @app.get("/api/proxy-pool", dependencies=[Depends(admin)])
    async def get_proxy_pool():
        return app.state.proxy_pool.summary()

    @app.put("/api/proxy-pool", dependencies=[Depends(admin)])
    async def save_proxy_pool(body: ProxyPoolSaveRequest):
        app.state.proxy_pool.save(
            raw_text=body.raw_text,
            default_scheme=body.default_scheme,
            default_host=body.default_host,
            exclusive=body.exclusive,
        )
        return app.state.proxy_pool.summary()

    @app.post("/api/proxy-pool/allocate", dependencies=[Depends(admin)])
    async def allocate_proxy_from_pool():
        picked = app.state.proxy_pool.allocate_next()
        if picked is None:
            raise HTTPException(409, "代理池为空或已无空闲独占代理节点")
        return {"url": picked.url, "masked_url": mask_proxy_url(picked.url), "label": picked.label}

    @app.post("/api/proxy-pool/assign", dependencies=[Depends(admin)])
    async def assign_proxy_pool_to_accounts(body: ProxyPoolAssignRequest):
        res = app.state.proxy_pool.assign_to_accounts(
            force_reassign=body.force_reassign,
            exclusive=body.exclusive,
        )
        for aid in res.get("updated_ids", []):
            await app.state.god_clients.evict(aid)
        return {**res, "summary": app.state.proxy_pool.summary()}

    @app.get("/api/email-pool/batch-assist/status", dependencies=[Depends(admin)])
    async def batch_browser_assist_status():
        return app.state.batch_assist.snapshot()

    @app.post("/api/email-pool/batch-assist/stop", dependencies=[Depends(admin)])
    async def stop_batch_browser_assist():
        return await app.state.batch_assist.stop()

    @app.post("/api/email-pool/batch-assist/slots/{slot_id}/skip", dependencies=[Depends(admin)])
    async def skip_batch_browser_slot(slot_id: int):
        return await app.state.batch_assist.skip_slot(slot_id, blacklist=False)

    @app.post("/api/email-pool/batch-assist/slots/{slot_id}/blacklist", dependencies=[Depends(admin)])
    async def blacklist_batch_browser_slot(slot_id: int):
        return await app.state.batch_assist.skip_slot(slot_id, blacklist=True)

    @app.post("/api/accounts/{account_id}/device/regenerate", dependencies=[Depends(admin)])
    async def regenerate_account_device(account_id: str):
        get_account(account_id)
        if app.state.pool.inflight[account_id]:
            raise HTTPException(409, "账号仍有运行中的请求")
        await app.state.god_clients.evict(account_id)
        return app.state.store.ensure_account_device(account_id, regenerate=True)

    @app.post("/api/accounts/{account_id}/test", dependencies=[Depends(admin)])
    async def test_account(account_id: str):
        account = get_account(account_id)
        if not account["has_api_key"]:
            raise HTTPException(409, "该账号尚未填写官方 API Key")
        async with app.state.pool.lock:
            if app.state.pool.inflight[account_id] >= account["max_concurrency"]:
                raise HTTPException(409, "请等待当前并发请求结束")
            app.state.pool.inflight[account_id] += 1
        start = time.monotonic()
        status, message, chars, retry_after, insuff = 200, "", 0, 60.0, False
        model = app.state.store.default_model()
        request_id = "test-" + uuid.uuid4().hex
        try:
            async for delta in app.state.upstream.stream_raw(
                account, model, [{"role": "user", "content": "仅回复 OK", "images": []}]
            ):
                chars += len(delta)
            return {"ok": True, "model": model, "duration_ms": round((time.monotonic() - start) * 1000), "output_chars": chars}
        except UpstreamError as exc:
            status, message, retry_after, insuff = exc.status, str(exc), exc.retry_after, exc.insufficient_credits
            raise HTTPException(502, message) from exc
        except asyncio.CancelledError:
            status = 499
            raise
        finally:
            await app.state.pool.release(account_id, status, retry_after, message, insufficient_credits=insuff)
            app.state.store.log(
                request_id, account_id, model, status, round((time.monotonic() - start) * 1000), chars, message
            )
            if status == 200 and account.get("oauth_authorized"):
                _schedule_balance_refresh(account_id, delay=0.5)

    @app.get("/api/accounts/export", dependencies=[Depends(admin)])
    async def export_accounts(ids: str = ""):
        selected = [x.strip() for x in ids.split(",") if x.strip()] if ids else None
        exported = app.state.store.export_accounts(selected)
        return {"format": "gptgodpool-accounts-v1", "exported_at": time.time(), "accounts": exported}

    @app.post("/api/accounts/import", dependencies=[Depends(admin)])
    async def import_accounts(bundle: AccountBundleImport):
        assert bundle.accounts is not None
        return app.state.store.import_account_bundle(bundle.accounts)

    @app.post("/api/models/refresh", dependencies=[Depends(admin)])
    async def refresh_models():
        candidates = [a for a in app.state.store.accounts() if a["enabled"] and a["has_api_key"]]
        last_err = ""
        for acct in candidates[:3]:
            cli = await _get_god_client(acct)
            try:
                raw_models = await cli.fetch_models(app.state.store.account_api_key(acct["id"]))
                saved = app.state.store.save_catalog(raw_models, source="upstream")
                return {"count": len(saved), "default_model": app.state.store.default_model(), "models": saved}
            except GodApiError as exc:
                last_err = str(exc)
        # Fallback: official https://api.gptgod.online/v1/models is public and requires no API key
        pub_cli = await app.state.god_clients.get_or_create("__public_catalog__")
        try:
            raw_models = await pub_cli.fetch_models("")
            saved = app.state.store.save_catalog(raw_models, source="upstream-public")
            return {"count": len(saved), "default_model": app.state.store.default_model(), "models": saved}
        except GodApiError as exc:
            raise HTTPException(502, last_err or str(exc)) from exc

    # --- Multi-Key Management ---

    @app.get("/api/keys", dependencies=[Depends(admin)])
    async def list_keys():
        return {"keys": app.state.store.api_keys()}

    @app.post("/api/keys", dependencies=[Depends(admin)], status_code=201)
    async def create_key(body: ApiKeyCreate):
        return app.state.store.create_api_key(body.name)

    @app.get("/api/keys/{key_id}/secret", dependencies=[Depends(admin)])
    async def reveal_key(key_id: str):
        secret = app.state.store.api_key_secret(key_id)
        if not secret:
            raise HTTPException(404, "密钥不存在")
        return {"id": key_id, "key": secret}

    @app.patch("/api/keys/{key_id}", dependencies=[Depends(admin)])
    async def patch_key(key_id: str, body: ApiKeyPatch):
        if not app.state.store.api_key_item(key_id):
            raise HTTPException(404, "密钥不存在")
        return app.state.store.patch_api_key(key_id, body.model_dump(exclude_none=True))

    @app.delete("/api/keys/{key_id}", dependencies=[Depends(admin)], status_code=204)
    async def delete_key(key_id: str):
        if not app.state.store.api_key_item(key_id):
            raise HTTPException(404, "密钥不存在")
        if len(app.state.store.api_keys()) <= 1:
            raise HTTPException(409, "至少保留一个客户端 API Key")
        app.state.store.delete_api_key(key_id)

    @app.get("/api/logs", dependencies=[Depends(admin)])
    async def logs():
        return {"requests": app.state.store.logs()}

    # --- OpenAI Compatible API ---

    @app.get("/v1/models", dependencies=[Depends(api_access)])
    async def list_models():
        catalog = app.state.store.catalog()
        return {
            "object": "list",
            "data": [
                {
                    "id": m["id"],
                    "object": "model",
                    "created": 0,
                    "owned_by": m.get("owned_by", "gptgod"),
                    "billing_type": m.get("billing_type"),
                    "credits_per_call": m.get("credits_per_call"),
                    "price_label": m.get("price_label"),
                }
                for m in catalog
            ],
        }

    @app.post("/v1/chat/completions", dependencies=[Depends(api_access)])
    async def completions(value: ChatRequest, request: Request):
        key_item = request.state.api_key_item
        if value.model_extra and value.model_extra.get("functions"):
            if value.tools:
                raise HTTPException(400, "不能同时传 tools 与 legacy functions")
            value.tools = [{"type": "function", "function": f} for f in value.model_extra["functions"]]
            fc = value.model_extra.get("function_call")
            value.tool_choice = {"type": "function", "function": fc} if isinstance(fc, dict) else fc
        try:
            validate_tools_declaration(value.tools, value.tool_choice)
        except Exception as exc:
            raise HTTPException(400, str(exc)) from exc

        target_model = value.model.strip() or app.state.store.default_model()
        tools, _, _ = select_tools(value.tools, value.tool_choice)
        request_id = "chatcmpl-" + uuid.uuid4().hex
        started = time.monotonic()
        created = int(time.time())
        key_id = key_item["id"]
        app.state.store.record_key_usage(key_id)

        # Prompt-injected Function Calling path (always enabled when tools are passed)
        max_attempts = max(3, min(len(app.state.store.accounts()), 50))
        if tools:
            tried: set[str] = set()
            last_error: UpstreamError | None = None
            for _ in range(max_attempts):
                try:
                    account = await app.state.pool.acquire(tried)
                except PoolUnavailable:
                    break
                tried.add(account["id"])
                status, err_msg, retry_after, insuff = 200, "", 60.0, False
                chars = 0
                try:
                    message, finish = await app.state.upstream.complete_with_tools(account, value, target_model)
                    chars = len(message.get("content") or "") + len(json.dumps(message.get("tool_calls") or []))
                    await app.state.pool.release(account["id"], 200)
                    app.state.store.log(
                        request_id,
                        account["id"],
                        target_model,
                        200,
                        round((time.monotonic() - started) * 1000),
                        chars,
                        "",
                        api_key_id=key_id,
                    )
                    if account.get("oauth_authorized"):
                        _schedule_balance_refresh(account["id"], delay=1.5)
                    if value.stream:
                        async def tool_sse(msg=message, fin=finish):
                            def enc(ev):
                                return "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"

                            def pkt(delta, finish_reason=None):
                                return enc(
                                    {
                                        "id": request_id,
                                        "object": "chat.completion.chunk",
                                        "created": created,
                                        "model": target_model,
                                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
                                    }
                                )

                            yield pkt({"role": "assistant", "content": ""})
                            if msg.get("content"):
                                yield pkt({"content": msg["content"]})
                            if msg.get("tool_calls"):
                                yield pkt(
                                    {"tool_calls": [{"index": i, **c} for i, c in enumerate(msg["tool_calls"])]}
                                )
                            yield pkt({}, fin)
                            yield "data: [DONE]\n\n"

                        return StreamingResponse(
                            tool_sse(),
                            media_type="text/event-stream",
                            headers={"X-Accel-Buffering": "no", "X-Request-ID": request_id},
                        )
                    return {
                        "id": request_id,
                        "object": "chat.completion",
                        "created": created,
                        "model": target_model,
                        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    }
                except UpstreamError as exc:
                    status, err_msg, retry_after, insuff = exc.status, str(exc), exc.retry_after, exc.insufficient_credits
                    last_error = exc
                    await app.state.pool.release(
                        account["id"], status, retry_after, err_msg, insufficient_credits=insuff
                    )
                    if (insuff or status == 402) and account.get("oauth_authorized"):
                        _schedule_balance_refresh(account["id"], delay=0.2)
                    app.state.store.log(
                        uuid.uuid4().hex,
                        account["id"],
                        target_model,
                        status,
                        round((time.monotonic() - started) * 1000),
                        0,
                        err_msg,
                        api_key_id=key_id,
                    )
                    if status not in (401, 402, 403, 429, 502, 503, 504) and status < 500:
                        break
                except BaseException:
                    await app.state.pool.release(account["id"], 499)
                    raise
            err_text = str(last_error) if last_error else "没有可用账号：请先为账号填写官方 API Key"
            return JSONResponse(
                {"error": {"message": err_text, "type": "upstream_unavailable", "code": "no_available_account"}},
                503,
                headers={"Retry-After": "10"},
            )

        # Standard streaming / non-streaming chat path
        normalized = [normalise_message_for_upstream(m) for m in value.messages]
        tried = set()
        last_error = None
        account = None
        iterator = None
        first = ""
        for _ in range(max_attempts):
            try:
                account = await app.state.pool.acquire(tried)
            except PoolUnavailable:
                break
            tried.add(account["id"])
            iterator = app.state.upstream.stream_raw(
                account,
                target_model,
                normalized,
                temperature=value.temperature,
                top_p=value.top_p,
                max_tokens=value.max_tokens,
            )
            try:
                first = await anext(iterator)
                break
            except UpstreamError as exc:
                last_error = exc
                await iterator.aclose()
                await app.state.pool.release(
                    account["id"],
                    exc.status,
                    exc.retry_after,
                    str(exc),
                    insufficient_credits=exc.insufficient_credits,
                )
                if (exc.insufficient_credits or exc.status == 402) and account.get("oauth_authorized"):
                    _schedule_balance_refresh(account["id"], delay=0.2)
                app.state.store.log(
                    uuid.uuid4().hex,
                    account["id"],
                    target_model,
                    exc.status,
                    round((time.monotonic() - started) * 1000),
                    0,
                    str(exc),
                    api_key_id=key_id,
                )
                if exc.status not in (401, 402, 403, 429, 502, 503, 504) and exc.status < 500:
                    break
            except BaseException:
                await iterator.aclose()
                await app.state.pool.release(account["id"], 499)
                raise

        if not first or account is None or iterator is None:
            message = str(last_error) if last_error else "没有可用账号：请先为账号填写官方 API Key"
            return JSONResponse(
                {"error": {"message": message, "type": "upstream_unavailable", "code": "no_available_account"}},
                503,
                headers={"Retry-After": "10"},
            )

        async def output():
            status, error, chars, retry_after, insuff = 200, "", 0, 60.0, False
            try:
                chars += len(first)
                yield first
                async for delta in iterator:
                    chars += len(delta)
                    yield delta
            except UpstreamError as exc:
                status, error, retry_after, insuff = exc.status, str(exc), exc.retry_after, exc.insufficient_credits
                raise
            except (asyncio.CancelledError, GeneratorExit):
                status = 499
                raise
            finally:
                await iterator.aclose()
                await app.state.pool.release(
                    account["id"], status, retry_after, error, insufficient_credits=insuff
                )
                app.state.store.log(
                    request_id,
                    account["id"],
                    target_model,
                    status,
                    round((time.monotonic() - started) * 1000),
                    chars,
                    error,
                    api_key_id=key_id,
                )
                if status == 200 and account.get("oauth_authorized"):
                    _schedule_balance_refresh(account["id"], delay=1.5)

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": request_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": target_model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        if value.stream:
            async def sse():
                def encode(event: dict[str, Any]) -> str:
                    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"

                generator = output()
                try:
                    initial = await anext(generator)
                    yield encode(chunk({"role": "assistant"}))
                    yield encode(chunk({"content": initial}))
                    async for text in generator:
                        yield encode(chunk({"content": text}))
                    yield encode(chunk({}, "stop"))
                    yield "data: [DONE]\n\n"
                except UpstreamError as exc:
                    yield encode({"error": {"message": str(exc), "type": "upstream_error", "code": exc.status}})
                finally:
                    await generator.aclose()

            return StreamingResponse(
                sse(),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "X-Request-ID": request_id},
            )

        try:
            text = "".join([delta async for delta in output()])
        except UpstreamError as exc:
            return JSONResponse({"error": {"message": str(exc), "type": "upstream_error"}}, 502)
        return {
            "id": request_id,
            "object": "chat.completion",
            "created": created,
            "model": target_model,
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
            ],
        }

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app
