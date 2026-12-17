"""GPT-GOD email-pool registration assistant + unattended batch Auto-OAuth & Official API Key onboarding CLI.

Note on anti-bot gates:
gptgod.online gates /api/user/registerCode with an image/SVG CAPTCHA (/user/bot/code)
and gates /api/user/register with a dynamic JS anti-bot check (_e/_k/_n from /user/register-config).
This CLI does NOT solve or bypass CAPTCHAs or anti-bot challenges; in --assist mode it picks pending
mailboxes from the Outlook / Cloudflare pool, persists strong passwords, polls incoming 4-char email
verification codes while the operator submits registration in a real browser, and then automatically
executes Password Login -> Auto OAuth -> Create Official API Key -> SQLite persistence.
For already-registered email----password accounts, --oauth-file / --from-secrets runs fully unattended.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import webbrowser
from pathlib import Path
from typing import Any

from gptgodpool.batch_assist import BatchAssistConfig, BatchBrowserAssistCoordinator
from gptgodpool.browser_assist import BrowserAssistError, BrowserRegisterSession
from gptgodpool.email_pool import (
    CloudflareTempMailService,
    EmailInbox,
    EmailPoolError,
    OutlookPoolService,
    SecretsLedger,
    run_lock,
    save_json_atomic,
)
from gptgodpool.god_client import GPTGOD_SITE_ORIGIN, GodAccountClient, GodApiError
from gptgodpool.models import AccountCreate
from gptgodpool.proxy_pool import ProxyPool
from gptgodpool.store import Store, today_cst_date


def parse_credential_lines(text: str) -> list[tuple[str, str]]:
    """Parse lines in `email----password` or `email:password` format (ignoring comments/blanks)."""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "----" in line:
            email, password = (part.strip() for part in line.split("----", 1))
        elif ":" in line:
            email, password = (part.strip() for part in line.split(":", 1))
        else:
            continue
        if "@" not in email or not password:
            continue
        key = email.casefold()
        if key in seen:
            continue
        seen.add(key)
        pairs.append((email, password))
    return pairs


async def onboard_single_account(
    store: Store,
    *,
    email: str,
    password: str,
    proxy: str = "",
    api_key_title: str = "gptgodpool",
    create_apikey: bool = True,
    force_create_apikey: bool = False,
    auto_checkin: bool = False,
    auto_agent_chat: bool = True,
    transport=None,
) -> dict[str, Any]:
    """Run Password Login -> Auto OAuth -> Create Official API Key -> Optional Check-in -> Persist."""
    clean_email = email.strip()
    existing = store.find_account_by_email(clean_email)
    created_account = False
    if existing is None:
        display_name = clean_email.split("@", 1)[0][:80] or "GPT-GOD 账号"
        existing = store.create_account(
            AccountCreate(name=display_name, api_key="", proxy=proxy.strip())
        )
        store.patch_account(existing["id"], {"email": clean_email})
        created_account = True
    elif proxy.strip() and proxy.strip() != existing["proxy"]:
        existing = store.patch_account(existing["id"], {"proxy": proxy.strip()}) or existing

    account_id = existing["id"]
    ensured = store.ensure_account_device(account_id) or existing
    client = GodAccountClient(
        account_id,
        device_id=ensured["device_id"],
        device_name=ensured["device_name"],
        proxy=ensured["proxy"],
        transport=transport,
        on_token_rotated=lambda aid, new_rt: store.patch_account(aid, {"refresh_token": new_rt}),
    )
    try:
        oauth_res = await client.auto_oauth(clean_email, password)
        patch: dict[str, Any] = {
            "oauth_authorized": True,
            "refresh_token": oauth_res["refresh_token"],
            "password": password,
            "uid": oauth_res.get("uid") or "",
            "email": oauth_res.get("email") or clean_email,
            "last_error": "",
        }
        if oauth_res.get("credits") is not None:
            patch["credits"] = oauth_res["credits"]
            patch["credits_updated_at"] = time.time()
        if not ensured["has_api_key"]:
            patch["state"] = "oauth_only"
        store.patch_account(account_id, patch)

        api_key_created = False
        created_key = ""
        updated = store.account(account_id)
        assert updated is not None
        if create_apikey and (force_create_apikey or not updated["has_api_key"]):
            key_item, rotated_rt = await client.create_api_key(refresh_token="", title=api_key_title)
            created_key = key_item["key"]
            key_patch: dict[str, Any] = {"api_key": created_key}
            if rotated_rt:
                key_patch["refresh_token"] = rotated_rt
            updated = store.patch_account(account_id, key_patch) or updated
            api_key_created = True

        checkin_result: dict[str, Any] | None = None
        if auto_checkin:
            rt = store.account_refresh_token(account_id)
            checkin_result = await client.daily_checkin(rt)
            ck_patch: dict[str, Any] = {
                "last_checkin_date": today_cst_date(),
                "last_checkin_at": time.time(),
                "last_checkin_msg": checkin_result.get("message") or "签到成功",
                "last_checkin_credits": int(checkin_result.get("credits_earned", 0)),
            }
            if checkin_result.get("credits") is not None:
                ck_patch["credits"] = checkin_result["credits"]
                ck_patch["credits_updated_at"] = time.time()
            if checkin_result.get("rotated_refresh_token"):
                ck_patch["refresh_token"] = checkin_result["rotated_refresh_token"]
            updated = store.patch_account(account_id, ck_patch) or updated

        agent_chat_result: dict[str, Any] | None = None
        if auto_agent_chat and not updated.get("agent_chat_done"):
            try:
                rt = store.account_refresh_token(account_id)
                agent_chat_result = await client.agent_chat_once(rt, model=store.agent_chat_model())
                ac_patch: dict[str, Any] = {
                    "agent_chat_done": True,
                    "agent_chat_at": time.time(),
                    "agent_chat_model": agent_chat_result["model"],
                    "agent_chat_msg": agent_chat_result.get("message") or "已完成 God Agent 首聊",
                }
                if agent_chat_result.get("credits") is not None:
                    ac_patch["credits"] = agent_chat_result["credits"]
                    ac_patch["credits_updated_at"] = time.time()
                if agent_chat_result.get("rotated_refresh_token"):
                    ac_patch["refresh_token"] = agent_chat_result["rotated_refresh_token"]
                updated = store.patch_account(account_id, ac_patch) or updated
            except GodApiError as exc:
                store.patch_account(account_id, {"agent_chat_msg": str(exc)[:200]})
                agent_chat_result = {"ok": False, "error": str(exc)}

        persisted = store.account(account_id)
        if not persisted or not persisted["oauth_authorized"] or (create_apikey and not persisted["has_api_key"]):
            raise RuntimeError("Account persistence verification failed")
        return {
            "account": persisted,
            "created_account": created_account,
            "api_key_created": api_key_created,
            "api_key_preview": persisted["api_key_preview"],
            "checkin": checkin_result,
            "agent_chat": agent_chat_result,
        }
    except Exception:
        if created_account:
            store.delete_account(account_id)
        raise
    finally:
        await client.close()


async def run_batch_oauth(
    args: argparse.Namespace,
    pairs: list[tuple[str, str]],
    store: Store,
    ledger: SecretsLedger,
) -> int:
    state_dir: Path = args.state_dir.resolve()
    state_file = state_dir / "registration-state.json"
    state: dict[str, Any] = (
        json.loads(state_file.read_text(encoding="utf-8"))
        if state_file.is_file()
        else {"success": 0, "failed": 0, "attempted": 0, "results": []}
    )
    selected = pairs[: args.count] if args.count else pairs
    state.update(
        status="running",
        running=True,
        pid=os.getpid(),
        mode="batch_oauth",
        remaining=len(selected),
    )
    save_json_atomic(state_file, state)
    print(f"RUN_STARTED mode=batch_oauth pending={len(selected)}", flush=True)

    try:
        for index, (email, password) in enumerate(selected, 1):
            state.update(current_index=index, current_email=email)
            save_json_atomic(state_file, state)
            print(f"ITEM {index}/{len(selected)} START email={email}", flush=True)
            try:
                res = await onboard_single_account(
                    store,
                    email=email,
                    password=password,
                    proxy=args.proxy,
                    api_key_title=args.key_title,
                    create_apikey=not args.no_create_apikey,
                    force_create_apikey=args.force_create_apikey,
                    auto_checkin=args.auto_checkin,
                )
                ledger.get_or_create(email, password=password)
                state["success"] += 1
                state["remaining"] = max(0, state["remaining"] - 1)
                outcome = {
                    "email": email,
                    "status": "success",
                    "account_id": res["account"]["id"],
                    "api_key_created": res["api_key_created"],
                    "credits": res["account"].get("credits"),
                }
                print(
                    f"ITEM {index} SUCCESS oauth=true api_key={res['api_key_preview']} credits={res['account'].get('credits')}",
                    flush=True,
                )
            except (GodApiError, Exception) as exc:
                safe_err = str(exc).replace(password, "[password]")
                state["failed"] += 1
                state["remaining"] = max(0, state["remaining"] - 1)
                outcome = {
                    "email": email,
                    "status": "failed",
                    "type": type(exc).__name__,
                    "error": safe_err[:600],
                }
                print(f"ITEM {index} FAILED {type(exc).__name__}: {safe_err[:400]}", flush=True)
            state["attempted"] += 1
            state["results"].append({**outcome, "time": time.strftime("%Y-%m-%d %H:%M:%S")})
            save_json_atomic(state_file, state)
            if index < len(selected) and args.interval > 0:
                await asyncio.sleep(args.interval)

        state["status"] = (
            "completed"
            if state["failed"] == 0
            else ("completed_with_failures" if state["success"] > 0 else "failed")
        )
        return 0 if state["failed"] == 0 else 1
    finally:
        state.update(running=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        save_json_atomic(state_file, state)
        print(
            f"RUN_FINISHED status={state['status']} success={state['success']} failed={state['failed']}",
            flush=True,
        )


async def run_assisted_register(
    args: argparse.Namespace,
    store: Store,
    outlook_pool: OutlookPoolService,
    cf_mail: CloudflareTempMailService,
    ledger: SecretsLedger,
) -> int:
    """Human-in-the-loop registration assistant + automated code polling, Auto-OAuth, and API key creation."""
    register_url = f"{GPTGOD_SITE_ORIGIN}/register"
    target_count = args.count if args.count > 0 else 1

    if not args.no_autofill:
        async def _cli_onboard(
            *,
            email: str,
            password: str,
            proxy: str = "",
            auto_create_apikey: bool = True,
            auto_checkin: bool = False,
        ) -> dict[str, Any]:
            return await onboard_single_account(
                store,
                email=email,
                password=password,
                proxy=proxy,
                api_key_title=args.key_title,
                create_apikey=auto_create_apikey,
                force_create_apikey=args.force_create_apikey,
                auto_checkin=auto_checkin,
            )

        coordinator = BatchBrowserAssistCoordinator(
            outlook_pool=outlook_pool,
            cf_mail=cf_mail,
            secrets_ledger=ledger,
            get_registered_emails=lambda: [a["email"] for a in store.accounts() if a.get("email")],
            onboard_callback=_cli_onboard,
            proxy_pool=ProxyPool(store),
        )
        cfg = BatchAssistConfig(
            target_count=target_count,
            concurrency=args.concurrency,
            provider=args.provider,
            invite_code=args.invite_code,
            proxy=args.proxy,
            use_proxy_pool=not args.no_proxy_pool,
            browser_path=args.browser_path,
            auto_submit=not args.no_auto_submit,
            auto_create_apikey=not args.no_create_apikey,
            auto_checkin=args.auto_checkin,
            mail_timeout=args.mail_timeout,
            mail_interval=args.mail_interval,
            register_timeout=args.register_timeout,
        )
        await coordinator.start(cfg)
        last_seen: dict[int, str] = {}
        try:
            while coordinator.is_running:
                snap = coordinator.snapshot()
                for s in snap["slots"]:
                    line = f"[窗口#{s['slot_id']} | {s['phase']}] {s['email']} - {s['message']}"
                    if last_seen.get(s["slot_id"]) != line:
                        last_seen[s["slot_id"]] = line
                        print(line, flush=True)
                await asyncio.sleep(1.0)
        except KeyboardInterrupt:
            await coordinator.stop()
        final = coordinator.snapshot()
        print(
            f"\nASSIST_FINISHED phase={final['phase']} success={final['succeeded']}/{final['target_count']} "
            f"failed={final['failed']} skipped={final['skipped']}",
            flush=True,
        )
        return 0 if final["succeeded"] >= target_count else 1

    succeeded = 0
    failed = 0

    for idx in range(1, target_count + 1):
        inbox: EmailInbox | None = None
        outlook_acc = None
        if args.provider == "cloudflare":
            inbox = await cf_mail.create_email()
            email = inbox.address
        else:
            reg_emails = [a["email"] for a in store.accounts() if a.get("email")]
            pending = outlook_pool.pending(reg_emails)
            if not pending:
                print("没有剩余待使用的 Outlook 邮箱。", flush=True)
                break
            outlook_acc = pending[0]
            email = outlook_acc.address

        password = ledger.get_or_create(email)
        started_ts = time.time()
        print("\n" + "=" * 64, flush=True)
        print(f"[{idx}/{target_count}] 准备注册邮箱: {email}", flush=True)
        print(f"    生成密码 (已存入 registration-secrets.json): {password}", flush=True)
        print(f"    浏览器注册地址: {register_url}", flush=True)

        session: BrowserRegisterSession | None = None
        if not args.no_autofill:
            session = BrowserRegisterSession(
                email=email,
                password=password,
                invite_code=args.invite_code,
                proxy=args.proxy,
                browser_path=args.browser_path,
            )
            try:
                fill_res = await session.start()
                print(
                    f"    [已启动可见浏览器并自动填充] 字段={fill_res.get('filled', [])}",
                    flush=True,
                )
                print(
                    "    请在弹出的浏览器中点击「发送验证码」并完成图形验证码；收到 4 位邮箱验证码后会自动填入输入框。",
                    flush=True,
                )
            except BrowserAssistError as exc:
                print(f"    [自动填表启动失败，回退手动模式] {exc}", flush=True)
                await session.close()
                session = None
                if args.open_browser:
                    webbrowser.open(register_url)
        else:
            print("    请在浏览器中填入邮箱并手动完成图形验证码发送邮件；本工具正在后台自动监听 4 位邮箱验证码...", flush=True)
            if args.open_browser:
                webbrowser.open(register_url)

        async def _poll_code(
            cur_email=email,
            cur_inbox=inbox,
            cur_outlook=outlook_acc,
            cur_started=started_ts,
            cur_session=session,
        ):
            try:
                if args.provider == "cloudflare":
                    assert cur_inbox is not None
                    code = await cf_mail.poll_verification_code(
                        cur_inbox, timeout=args.mail_timeout, interval=args.mail_interval
                    )
                else:
                    assert cur_outlook is not None
                    code = await outlook_pool.poll_verification_code(
                        cur_outlook,
                        timeout=args.mail_timeout,
                        interval=args.mail_interval,
                        min_timestamp=cur_started,
                    )
                print(f"\n>>> [收到 GPT-GOD 邮箱验证码] {cur_email} -> {code} <<<\n", flush=True)
                if cur_session is not None and cur_session.is_running:
                    try:
                        await cur_session.fill_verification_code(code)
                        print(">>> [已自动将 4 位验证码填入浏览器 #code 输入框，请直接点击注册按钮] <<<\n", flush=True)
                    except BrowserAssistError as fill_exc:
                        print(f">>> [自动填入验证码失败，请手动输入 {code}] {fill_exc} <<<\n", flush=True)
                return code
            except EmailPoolError as exc:
                print(f"\n>>> [邮箱拉取验证码失败] {exc} <<<\n", flush=True)
                return None

        poll_task = asyncio.create_task(_poll_code())
        loop = asyncio.get_running_loop()
        action = ""
        if session is not None:
            print("    正在监听浏览器注册完成跳转（注册成功后自动关闭临时窗口并执行 OAuth + 建 Key）...", flush=True)
            completed = await session.wait_until_registered(timeout=args.register_timeout, poll_interval=1.0)
            await session.close()
            if not completed:
                action = await loop.run_in_executor(
                    None,
                    lambda: input("浏览器未检测到注册完成（已关闭或超时）。按回车仍尝试自动 OAuth，输入 s 跳过，b 拉黑邮箱，q 退出: ").strip().lower(),
                )
        else:
            action = await loop.run_in_executor(
                None,
                lambda: input("浏览器提交注册完成后按回车继续自动 OAuth + 创建官方 API Key（输入 s 跳过，b 拉黑邮箱，q 退出）: ").strip().lower(),
            )
        if not poll_task.done():
            poll_task.cancel()
            try:
                await poll_task
            except asyncio.CancelledError:
                pass

        if action == "q":
            break
        if action == "b" and outlook_acc is not None:
            outlook_pool.blacklist(email, "manual_cli_blacklist")
            print(f"已拉黑邮箱: {email}", flush=True)
            continue
        if action == "s":
            continue

        try:
            res = await onboard_single_account(
                store,
                email=email,
                password=password,
                proxy=args.proxy,
                api_key_title=args.key_title,
                create_apikey=not args.no_create_apikey,
                force_create_apikey=args.force_create_apikey,
                auto_checkin=args.auto_checkin,
            )
            succeeded += 1
            print(
                f"[{idx}] 接入成功！UID={res['account']['uid']} | OAuth=已授权 | API Key={res['api_key_preview']} | 积分={res['account'].get('credits')}",
                flush=True,
            )
        except Exception as exc:
            failed += 1
            print(f"[{idx}] 自动 OAuth / 建 Key 失败: {exc}", flush=True)

    print(f"\nASSIST_FINISHED success={succeeded} failed={failed}", flush=True)
    return 0 if failed == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="GPTGodPool 邮箱池辅助注册 + 批量自动 OAuth & 官方 API Key 创建工具"
    )
    parser.add_argument("--check", action="store_true", help="只读检查邮箱池、黑名单与已入库账号状态")
    parser.add_argument("--assist", action="store_true", help="交互式邮箱池辅助注册（人工浏览器过验证码 + 自动取码 + 自动 OAuth 与建 Key）")
    parser.add_argument("--oauth-file", type=Path, help="已注册账号文件路径（每行 email----password），批量无人值守自动 OAuth + 建 Key")
    parser.add_argument("--from-secrets", action="store_true", help="从 data/auto-register/registration-secrets.json 读取已保存凭据并批量补齐自动 OAuth + 建 Key")
    parser.add_argument("-n", "--count", type=int, default=0, help="目标数量（0 表示全部；--assist 默认 1）")
    parser.add_argument("-c", "--concurrency", type=int, default=1, help="--assist 并发可见浏览器窗口数 (1-6)")
    parser.add_argument("--no-auto-submit", action="store_true", help="收到 4 位邮箱验证码填入后不自动点击注册按钮")
    parser.add_argument("--provider", choices=("outlook", "cloudflare"), default="outlook", help="邮箱池来源")
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("GPTGODPOOL_DATA_DIR", "data")))
    parser.add_argument("--state-dir", type=Path, default=None)
    parser.add_argument("--proxy", type=str, default=os.getenv("GPTGODPOOL_PROXY", ""))
    parser.add_argument("--no-proxy-pool", action="store_true", help="不使用已配置的代理池进行一端口一账号自动分配")
    parser.add_argument("--key-title", type=str, default="gptgodpool", help="新建官方 API Key 名称")
    parser.add_argument("--no-create-apikey", action="store_true", help="仅执行自动 OAuth，不自动创建官方 API Key")
    parser.add_argument("--force-create-apikey", action="store_true", help="即使账号已有 API Key 也强制创建新 Key")
    parser.add_argument("--auto-checkin", action="store_true", help="接入完成后立即执行一次每日签到")
    parser.add_argument("--open-browser", action="store_true", help="在 --no-autofill 回退模式下打开系统浏览器")
    parser.add_argument("--no-autofill", action="store_true", help="禁用可见 Chrome/Edge 自动填表，退回纯复制粘贴模式")
    parser.add_argument("--browser-path", type=str, default=os.getenv("GPTGODPOOL_BROWSER_PATH", ""), help="可选指定 Chrome/Edge 可执行文件路径")
    parser.add_argument("--invite-code", type=str, default="", help="可选注册邀请码")
    parser.add_argument("--register-timeout", type=int, default=300, help="等待人工完成验证码并提交注册的超时秒数")
    parser.add_argument("--mail-timeout", type=int, default=180, help="轮询邮箱验证码超时秒数")
    parser.add_argument("--mail-interval", type=int, default=3, help="轮询邮箱间隔秒数")
    parser.add_argument("--interval", type=float, default=3.0, help="批量 OAuth 每账号间隔秒数")
    args = parser.parse_args(argv)

    if args.count < 0 or args.interval < 0:
        parser.error("count / interval 不可为负")
    if args.state_dir is None:
        args.state_dir = args.data_dir / "auto-register"

    store = Store(args.data_dir)
    outlook_pool = OutlookPoolService(blacklist_file=store.directory / "outlook_email_blacklist.json")
    cf_mail = CloudflareTempMailService()
    ledger = SecretsLedger(args.state_dir.resolve() / "registration-secrets.json")

    try:
        reg_emails = [a["email"] for a in store.accounts() if a.get("email")]
        stats = outlook_pool.stats(reg_emails)
        summary = {
            "outlook": stats,
            "cloudflare_configured": cf_mail.configured,
            "db_accounts": len(store.accounts()),
            "saved_secrets": len(ledger.load()),
            "register_url": f"{GPTGOD_SITE_ORIGIN}/register",
            "captcha_bypass": False,
        }
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if args.check:
            return 0

        if not (args.assist or args.oauth_file or args.from_secrets):
            parser.print_help()
            return 0

        with run_lock(store.directory / "auto-register.lock"):
            if args.oauth_file:
                if not args.oauth_file.is_file():
                    print(f"ERROR: 凭据文件不存在: {args.oauth_file}", flush=True)
                    return 2
                pairs = parse_credential_lines(args.oauth_file.read_text(encoding="utf-8-sig"))
                return asyncio.run(run_batch_oauth(args, pairs, store, ledger))

            if args.from_secrets:
                saved = ledger.load()
                pairs = list(saved.items())
                return asyncio.run(run_batch_oauth(args, pairs, store, ledger))

            return asyncio.run(run_assisted_register(args, store, outlook_pool, cf_mail, ledger))
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
