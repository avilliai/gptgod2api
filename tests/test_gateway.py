import asyncio
import base64
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from gptgodpool.device import compute_device_hash, is_valid_device_id
from gptgodpool.main import create_app
from gptgodpool.models import AccountCreate
from gptgodpool.pool import Pool, PoolUnavailable
from gptgodpool.store import Store, today_cst_date
from gptgodpool.tool_calling import parse_tool_output


class MockGodState:
    def __init__(self):
        self.qr_polls: dict[str, int] = {}
        self.checked_in: set[str] = set()
        self.credits: dict[str, float] = {}
        self.chat_calls: list[tuple[str, str, dict]] = []
        self.tool_attempts: dict[str, int] = {}
        self.fail_keys: dict[str, int] = {}
        self.risk_sessions: list[str] = []
        self.risk_disabled = False
        self.checkin_bodies: list[dict] = []
        self.device_token_requests: list[tuple[str, dict]] = []
        self.agent_chat_calls: list[tuple[str, dict[str, str], dict]] = []
        self.charge_agent_chat = False
        self.fail_agent_chat_once: set[str] = set()
        self.fail_agent_chat_accounts: set[str] = set()

    def make_god_transport(self, account_id: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/user/qr-auth/create"):
                return httpx.Response(
                    200,
                    json={"code": 0, "msg": "ok", "data": {"code": "ABCD1234", "secret": "SEC_1", "expires_in": 180}},
                )
            if path.endswith("/user/qr-auth/poll"):
                n = self.qr_polls.get(account_id, 0) + 1
                self.qr_polls[account_id] = n
                return httpx.Response(
                    200,
                    json={"code": 0, "msg": "ok", "data": {"status": "approved", "token": f"APP_TOK_{account_id[:6]}"}},
                )
            if path.endswith("/user/app-token-login"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"email": f"{account_id[:6]}@test.local"}})
            if path.endswith("/user/app-refresh-token"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"refresh_token": f"RT_{account_id[:8]}"}})
            if path.endswith("/user/app-refresh-login"):
                return httpx.Response(
                    200, json={"code": 0, "msg": "ok", "data": {"refresh_token": f"RT_NEW_{account_id[:8]}"}}
                )
            if path.endswith("/user/logins/describe"):
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {}})
            if path.endswith("/user/device/token"):
                body = json.loads(request.content.decode("utf-8"))
                assert body.get("device_id")
                self.device_token_requests.append((account_id, body))
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "token": f"DEV_TOK_{body.get('group_code') or 'none'}_{body['device_id'][:8]}",
                            "expires_in": 3600,
                        },
                    },
                )
            if path.endswith("/user/risk/native-session"):
                if self.risk_disabled:
                    return httpx.Response(404, json={"code": -1, "msg": "not found"})
                assert request.method == "GET", "risk session must be fetched with GET"
                assert request.headers.get("authorization", "").startswith("Bearer DEV_TOK_")
                self.risk_sessions.append(account_id)
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "enabled": True,
                            "sid": f"SID_{account_id[:6]}",
                            "field": "_aq",
                            "key": list(range(16)),
                            "perm": list(range(32, -1, -1)),
                            "slots": 33,
                        },
                    },
                )
            if path.endswith("/user/checkin"):
                assert request.headers.get("authorization", "").startswith("Bearer DEV_TOK_")
                self.checkin_bodies.append(json.loads(request.content.decode("utf-8")))
                if account_id in self.checked_in:
                    return httpx.Response(200, json={"code": -11, "msg": "今日已签到"})
                self.checked_in.add(account_id)
                self.credits[account_id] = self.credits.get(account_id, 1000.0) + 5000.0
                return httpx.Response(200, json={"code": 0, "msg": "ok", "data": {"credits": 5000}})
            if path.endswith("/god-agent/info"):
                bal = self.credits.get(account_id, 1000.0)
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {
                            "uid": f"uid_{account_id[:6]}",
                            "email": f"{account_id[:6]}@gptgod.local",
                            "tokens": bal,
                            "checkin_credits": {"god_agent": 5000},
                        },
                    },
                )
            if path.endswith("/user/api/list"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": {"list": [{"id": "1", "name": "Default", "key": f"sk-official-{account_id[:6]}"}]},
                    },
                )
            if path.endswith("/god-agent/groups"):
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "msg": "ok",
                        "data": [
                            {
                                "code": "default",
                                "is_default": 1,
                                "pricing": {
                                    "gemini-3.8-flash": {"billing_type": "times", "input_price": 185, "output_price": 0},
                                    "gpt-4.1-mini": {"billing_type": "times", "input_price": 120, "output_price": 0},
                                },
                            }
                        ],
                    },
                )
            if path.endswith("/v1/chat/completions"):
                auth = request.headers.get("authorization", "")
                assert auth.startswith("Bearer DEV_TOK_")
                if account_id in self.fail_agent_chat_once:
                    self.fail_agent_chat_once.discard(account_id)
                    return httpx.Response(401, json={"error": {"message": "device token expired"}})
                if account_id in self.fail_agent_chat_accounts:
                    return httpx.Response(502, json={"error": {"message": "agent chat upstream down"}})
                body = json.loads(request.content.decode("utf-8"))
                self.agent_chat_calls.append((account_id, dict(request.headers), body))
                if self.charge_agent_chat:
                    self.credits[account_id] = self.credits.get(account_id, 1000.0) - 10.0
                return httpx.Response(
                    200,
                    json={
                        "id": "chatcmpl-agent-once",
                        "object": "chat.completion",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Hi!"}}],
                    },
                )
            if path.endswith("/v1/models"):
                return httpx.Response(
                    200,
                    json={
                        "object": "list",
                        "data": [
                            {"id": "gemini-3.8-flash", "owned_by": "gptgod"},
                            {"id": "gpt-4.1-mini", "owned_by": "gptgod"},
                        ],
                    },
                )
            return httpx.Response(404, json={"code": -3, "msg": "not found"})

        return httpx.MockTransport(handler)

    def make_upstream_transport(self, account_id: str) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            api_key = auth.removeprefix("Bearer ").strip()
            body = json.loads(request.content.decode("utf-8"))
            self.chat_calls.append((account_id, api_key, body))

            if api_key in self.fail_keys:
                code = self.fail_keys[api_key]
                return httpx.Response(code, json={"error": {"message": f"forced {code}"}})

            msgs = body.get("messages") or []
            sys_text = "\n".join(str(m.get("content") or "") for m in msgs if m.get("role") == "system")
            if "@@TOOL_CALL_BEGIN@@" in sys_text:
                attempt = self.tool_attempts.get(account_id, 0)
                self.tool_attempts[account_id] = attempt + 1
                if attempt == 0 and "repair_me" in json.dumps(msgs, ensure_ascii=False):
                    # Missing required 'city' argument on first attempt -> triggers schema repair retry!
                    payload = '@@TOOL_CALL_BEGIN@@\n{"name":"get_weather","arguments":{}}\n@@TOOL_CALL_END@@'
                else:
                    payload = '@@TOOL_CALL_BEGIN@@\n{"name":"get_weather","arguments":{"city":"Shanghai"}}\n@@TOOL_CALL_END@@'
                sse = f'data: {json.dumps({"choices": [{"delta": {"content": payload}}]})}\n\ndata: [DONE]\n\n'
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

            sse = (
                'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
                f'data: {json.dumps({"choices": [{"delta": {"content": f"from {api_key}"}}]})}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

        return httpx.MockTransport(handler)


@pytest.fixture
def gateway(tmp_path):
    mock_state = MockGodState()
    app = create_app(
        tmp_path,
        god_transport_factory=mock_state.make_god_transport,
        upstream_transport_factory=mock_state.make_upstream_transport,
        enable_schedulers=False,
    )
    with TestClient(app) as client:
        store = app.state.store
        admin = {"Authorization": "Bearer " + store.admin_key}
        key = {"Authorization": "Bearer " + store.api_key}
        yield client, app, admin, key, mock_state


def test_oauth_qr_login_daily_checkin_balance_and_apikey_discovery(gateway):
    client, _app, admin, _key, _mock = gateway
    assert client.get("/healthz").json()["default_model"] == "gemini-3.8-flash"

    # Create two accounts -> unique device_ids auto-assigned
    a1 = client.post("/api/accounts", headers=admin, json={"name": "号1"}).json()
    a2 = client.post("/api/accounts", headers=admin, json={"name": "号2"}).json()
    assert is_valid_device_id(a1["device_id"]) and is_valid_device_id(a2["device_id"])
    assert a1["device_id"] != a2["device_id"]
    assert a1["device_hash"] == compute_device_hash(a1["device_id"])

    # Start OAuth QR login on a1 and wait for background poll to complete
    login = client.post(f"/api/accounts/{a1['id']}/login", headers=admin)
    assert login.status_code == 200
    assert login.json()["login_url"] == "https://gptgod.online/qr?c=ABCD1234"
    assert login.json()["display_code"] == "ABCD-1234"

    # Wait up to 4s for mock poll loop (2s interval) to mark succeeded
    import time

    for _ in range(20):
        st = client.get(f"/api/accounts/{a1['id']}/login/status", headers=admin).json()
        if st["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st["phase"] == "succeeded"
    assert st["account"]["oauth_authorized"] is True
    assert st["account"]["credits"] == 1000.0

    # Daily check-in grants +5000 credits and updates balance to 6000
    ck = client.post(f"/api/accounts/{a1['id']}/checkin", headers=admin)
    assert ck.status_code == 200
    assert ck.json()["result"]["credits_earned"] == 5000
    assert ck.json()["account"]["credits"] == 6000.0
    assert ck.json()["account"]["last_checkin_date"] == today_cst_date()
    assert ck.json()["account"]["checked_in_today"] is True

    # Batch check-in skips already checked-in account
    batch = client.post("/api/accounts/checkin", headers=admin)
    assert batch.status_code == 200
    assert batch.json()["checked"] == 0 and batch.json()["skipped"] == 1

    # Balance query endpoint works
    ref = client.post(f"/api/accounts/{a1['id']}/refresh", headers=admin)
    assert ref.status_code == 200 and ref.json()["account"]["credits"] == 6000.0

    # Auto-discover official API keys from GPT-GOD account
    keys_res = client.get(f"/api/accounts/{a1['id']}/apikeys", headers=admin)
    assert keys_res.status_code == 200
    discovered_key = keys_res.json()["keys"][0]["key"]
    assert discovered_key.startswith("sk-official-")

    # Save official API key & sync /v1/models
    patched = client.patch(f"/api/accounts/{a1['id']}", headers=admin, json={"api_key": discovered_key})
    assert patched.status_code == 200 and patched.json()["state"] == "ready"
    mref = client.post("/api/models/refresh", headers=admin)
    assert mref.status_code == 200 and mref.json()["count"] == 2

    # Regenerate device_id
    regen = client.post(f"/api/accounts/{a1['id']}/device/regenerate", headers=admin)
    assert regen.status_code == 200
    assert regen.json()["device_id"] != a1["device_id"]
    assert regen.json()["device_id"] != a2["device_id"]


def test_risk_payload_encoding_matches_client_protocol():
    """33-slot payload: perm reorder -> compact JSON -> XOR key[i & 15] -> base64."""
    from gptgodpool.god_client import GodAccountClient

    slots = [f"v{i}" for i in range(33)]
    session = {"key": list(range(16)), "perm": list(range(32, -1, -1))}
    encoded = GodAccountClient.encode_risk_payload(session, slots)

    raw = base64.b64decode(encoded)
    expected = json.dumps([slots[i] for i in session["perm"]], separators=(",", ":"), ensure_ascii=False).encode()
    unmasked = bytes(b ^ session["key"][i & 15] for i, b in enumerate(raw))
    assert unmasked == expected
    # 槽位/perm 不合法时必须抛错，不能静默发出畸形载荷
    with pytest.raises(Exception):
        GodAccountClient.encode_risk_payload({"key": [1, 2], "perm": []}, slots)
    with pytest.raises(Exception):
        GodAccountClient.encode_risk_payload(session, slots[:32])


def test_checkin_sends_risk_payload_and_tolerates_missing_session(gateway):
    """签到必须带上 {_k, <field>}；风控接口不可用时降级为裸提交而不是整体失败。"""
    client, _app, admin, _key, mock = gateway
    a1 = client.post("/api/accounts", headers=admin, json={"name": "号1"}).json()

    # 走 OAuth 登录拿到 refresh_token
    client.post(f"/api/accounts/{a1['id']}/login", headers=admin)
    import time

    for _ in range(20):
        st = client.get(f"/api/accounts/{a1['id']}/login/status", headers=admin).json()
        if st["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st["phase"] == "succeeded"

    ck = client.post(f"/api/accounts/{a1['id']}/checkin", headers=admin)
    assert ck.status_code == 200
    assert ck.json()["result"]["risk_session"] is True
    body = mock.checkin_bodies[-1]
    assert body.get("_k") == "SID_" + a1["id"][:6]
    assert "_aq" in body and isinstance(body["_aq"], str) and body["_aq"]
    assert mock.risk_sessions, "risk session endpoint should be called before checkin"

    # 风控接口 404 时：仍提交空 body，签到本身不受影响
    a2 = client.post("/api/accounts", headers=admin, json={"name": "号2"}).json()
    client.post(f"/api/accounts/{a2['id']}/login", headers=admin)
    for _ in range(20):
        st2 = client.get(f"/api/accounts/{a2['id']}/login/status", headers=admin).json()
        if st2["phase"] == "succeeded":
            break
        time.sleep(0.2)
    mock.risk_disabled = True
    ck2 = client.post(f"/api/accounts/{a2['id']}/checkin", headers=admin)
    assert ck2.status_code == 200
    assert ck2.json()["result"]["risk_session"] is False
    assert mock.checkin_bodies[-1] == {}


def test_load_balancing_failover_and_prompt_function_calling(gateway):
    client, _app, admin, key, mock = gateway
    a1 = client.post("/api/accounts", headers=admin, json={"name": "LB1", "api_key": "sk-key-1", "weight": 1}).json()
    a2 = client.post("/api/accounts", headers=admin, json={"name": "LB2", "api_key": "sk-key-2", "weight": 1}).json()

    # Round-robin / least-recently-used load balancing across 2 accounts
    r1 = client.post(
        "/v1/chat/completions",
        headers=key,
        json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi 1"}]},
    )
    r2 = client.post(
        "/v1/chat/completions",
        headers=key,
        json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi 2"}]},
    )
    assert r1.status_code == 200 and r2.status_code == 200
    used_accounts = {mock.chat_calls[0][0], mock.chat_calls[1][0]}
    assert used_accounts == {a1["id"], a2["id"]}

    # Failover when sk-key-1 hits 402 insufficient credits -> seamlessly uses sk-key-2
    mock.fail_keys["sk-key-1"] = 402
    r3 = client.post(
        "/v1/chat/completions",
        headers=key,
        json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi 3"}]},
    )
    assert r3.status_code == 200
    assert "sk-key-2" in r3.json()["choices"][0]["message"]["content"]

    # Prompt-injected Function Calling with JSON Schema validation & automatic repair retry
    tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    rt = client.post(
        "/v1/chat/completions",
        headers=key,
        json={
            "model": "gemini-3.8-flash",
            "messages": [{"role": "user", "content": "repair_me 查上海天气"}],
            "tools": tools,
            "tool_choice": "required",
        },
    )
    assert rt.status_code == 200
    body = rt.json()
    assert body["choices"][0]["finish_reason"] == "tool_calls"
    call = body["choices"][0]["message"]["tool_calls"][0]
    assert call["function"]["name"] == "get_weather"
    assert json.loads(call["function"]["arguments"]) == {"city": "Shanghai"}

    # Streaming tool_calls SSE output
    rts = client.post(
        "/v1/chat/completions",
        headers=key,
        json={
            "model": "gemini-3.8-flash",
            "messages": [{"role": "user", "content": "查上海天气"}],
            "tools": tools,
            "stream": True,
        },
    )
    assert rts.status_code == 200
    assert '"tool_calls"' in rts.text and "Shanghai" in rts.text and "data: [DONE]" in rts.text


def test_multi_key_and_export_import_preserves_unique_devices(gateway):
    client, app, admin, _key, _ = gateway
    created_key = client.post("/api/keys", headers=admin, json={"name": "Client B"}).json()
    client_b = {"Authorization": "Bearer " + created_key["key"]}
    assert client.get("/v1/models", headers=client_b).status_code == 200

    a1 = client.post("/api/accounts", headers=admin, json={"name": "导出号", "api_key": "sk-exp-1"}).json()
    bundle = client.get("/api/accounts/export", headers=admin).json()
    assert len(bundle["accounts"]) == 1
    assert bundle["accounts"][0]["api_key"] == "sk-exp-1"
    assert bundle["accounts"][0]["device_id"] == a1["device_id"]

    # Re-importing into the same gateway assigns a fresh non-colliding device_id
    imp = client.post("/api/accounts/import", headers=admin, json=bundle)
    assert imp.status_code == 200 and imp.json()["imported"] == 1
    all_devs = [a["device_id"] for a in app.state.store.accounts()]
    assert len(all_devs) == 2 and len(set(all_devs)) == 2

    # Disable & delete client key
    client.patch(f"/api/keys/{created_key['id']}", headers=admin, json={"enabled": False})
    assert client.get("/v1/models", headers=client_b).status_code == 401
    assert client.delete(f"/api/keys/{created_key['id']}", headers=admin).status_code == 204


async def test_pool_parallel_acquire_is_atomic(tmp_path):
    store = Store(tmp_path)
    pool = Pool(store)
    store.create_account(AccountCreate(name="only", api_key="sk-only", max_concurrency=1))
    try:
        results = await asyncio.gather(pool.acquire(set()), pool.acquire(set()), return_exceptions=True)
        assert sum(isinstance(r, dict) for r in results) == 1
        assert sum(isinstance(r, PoolUnavailable) for r in results) == 1
    finally:
        store.close()


@pytest.mark.parametrize(
    "begin_tok,end_tok",
    [
        ("@@TOOL_CALL_BEGIN@@", "@@TOOL_CALL_END@@"),
        ("@@TOOL_CALL_BEGIN", "@@TOOL_CALL_END"),
        ("@@TOOLCALLBEGIN@@", "@@TOOLCALLEND@@"),
        ("@@TOOL_CALL_BEGINA", "@@TOOL_CALL_ENDA"),
        ("@@TOOL_CALL_BEGINA@@", "@@TOOL_CALL_ENDA@@"),
        ("@@tool_call_begin@@", "@@tool_call_end@@"),
        ("@@tool_call_begin", "@@tool_call_end"),
        ("@@toolcallbegin", "@@toolcallenda@@"),
        ("@@Tool-Call-Begin@@", "@@Tool-Call-End@@"),
        ("TOOL_CALL_BEGIN", "TOOL_CALL_END"),
    ],
)
def test_tool_call_marker_fault_tolerance(begin_tok, end_tok):
    raw = f'正在查询\n{begin_tok}\n{{"name":"get_weather","arguments":{{"city":"Beijing"}}}}\n{end_tok}'
    parsed = parse_tool_output(raw)
    assert parsed.truncated is False
    assert parsed.clean_text == "正在查询"
    assert len(parsed.calls) == 1
    assert parsed.calls[0]["name"] == "get_weather"
    assert parsed.calls[0]["arguments"] == {"city": "Beijing"}


def test_tool_call_missing_end_recovery_and_truncation():
    # Missing closing END marker after valid complete JSON -> recovered without retry
    complete_no_end = '@@tool_call_begina\n{"name":"ping","arguments":{"host":"1.1.1.1"}}'
    parsed = parse_tool_output(complete_no_end)
    assert parsed.truncated is False
    assert len(parsed.calls) == 1 and parsed.calls[0]["name"] == "ping"

    # Genuinely truncated mid-JSON -> flagged truncated=True for repair retry
    broken = '@@TOOLCALLBEGIN\n{"name":"ping","arguments":{"host":'
    parsed_broken = parse_tool_output(broken)
    assert parsed_broken.truncated is True
    assert parsed_broken.calls == []


def test_full_bundled_catalog_and_public_refresh(gateway):
    client, _app, admin, key, _mock = gateway
    models = client.get("/v1/models", headers=key).json()["data"]
    assert len(models) >= 200
    assert models[0]["id"] == "gemini-3.8-flash"
    assert models[0]["credits_per_call"] == 185
    assert models[0]["price_label"] == "185 积分/次"

    # Refresh works even with 0 accounts configured via public /v1/models + /god-agent/groups pricing merge
    ref = client.post("/api/models/refresh", headers=admin)
    assert ref.status_code == 200 and ref.json()["count"] == 2
    by_id = {m["id"]: m for m in ref.json()["models"]}
    assert by_id["gemini-3.8-flash"]["price_label"] == "185 积分/次"
    assert by_id["gpt-4.1-mini"]["price_label"] == "120 积分/次"


def test_agent_chat_auto_on_oauth_backfill_idempotency_and_export_import(gateway):
    import time

    client, _app, admin, _key, mock = gateway
    mock.charge_agent_chat = True

    # 1. Newly OAuth-authorized account automatically runs one-time God Agent chat with llama-3.1-8b
    a1 = client.post("/api/accounts", headers=admin, json={"name": "新授权号"}).json()
    assert a1["agent_chat_done"] is False
    client.post(f"/api/accounts/{a1['id']}/login", headers=admin)
    for _ in range(20):
        st = client.get(f"/api/accounts/{a1['id']}/login/status", headers=admin).json()
        if st["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st["phase"] == "succeeded"
    assert st["account"]["agent_chat_done"] is True
    assert st["account"]["agent_chat_model"] == "llama-3.1-8b"
    assert st["account"]["credits"] == 990.0

    # Verify exact God Agent desktop client protocol (deviceToken-u-tSzh_r.js)
    dev_reqs = [req for aid, req in mock.device_token_requests if aid == a1["id"]]
    assert dev_reqs and dev_reqs[-1]["group_code"] == "default"
    assert dev_reqs[-1]["platform"] == "windows"
    assert dev_reqs[-1]["device_id"] == a1["device_id"]

    assert len(mock.agent_chat_calls) == 1
    call_aid, call_headers, call_body = mock.agent_chat_calls[0]
    assert call_aid == a1["id"]
    assert call_headers.get("authorization", "").startswith("Bearer DEV_TOK_default_")
    assert call_headers.get("x-include-credits") == "1"
    assert call_headers.get("user-agent", "").startswith("GodAgent/")
    assert call_body["model"] == "llama-3.1-8b"
    assert call_body["stream"] is False
    assert call_body["messages"] == [{"role": "user", "content": "hi"}]

    # 2. Idempotency: calling single endpoint again skips unless force=True
    dup = client.post(f"/api/accounts/{a1['id']}/agent-chat", headers=admin)
    assert dup.status_code == 200
    assert dup.json()["skipped"] is True
    assert len(mock.agent_chat_calls) == 1

    forced = client.post(f"/api/accounts/{a1['id']}/agent-chat", headers=admin, json={"force": True})
    assert forced.status_code == 200
    assert forced.json()["skipped"] is False
    assert forced.json()["account"]["credits"] == 980.0
    assert len(mock.agent_chat_calls) == 2

    # 3. Backfill already-authorized accounts (imported with refresh_token)
    imp = client.post(
        "/api/accounts/import",
        headers=admin,
        json={
            "accounts": [
                {"name": "历史已授权未首聊", "refresh_token": "RT_OLD_1", "agent_chat_done": False},
                {"name": "历史已首聊", "refresh_token": "RT_OLD_2", "agent_chat_done": True, "agent_chat_model": "llama-3.1-8b"},
                {"name": "仅APIKey未OAuth", "api_key": "sk-only-key"},
            ]
        },
    )
    assert imp.status_code == 200 and imp.json()["imported"] == 3
    a_old_pending, _a_old_done, _a_no_oauth = imp.json()["account_ids"]

    batch = client.post("/api/accounts/agent-chat", headers=admin)
    assert batch.status_code == 200
    bdata = batch.json()
    assert bdata["completed"] == 1
    assert bdata["skipped"] == 2
    assert bdata["errors"] == []
    assert bdata["results"][0]["id"] == a_old_pending
    assert bdata["results"][0]["model"] == "llama-3.1-8b"

    # Re-running batch backfill now skips all 3 OAuth accounts
    batch2 = client.post("/api/accounts/agent-chat", headers=admin)
    assert batch2.status_code == 200
    assert batch2.json()["completed"] == 0 and batch2.json()["skipped"] == 3

    # Export preserves agent_chat_done & model; logs captured agentchat entries
    exported = client.get("/api/accounts/export", headers=admin).json()["accounts"]
    exp_by_name = {a["name"]: a for a in exported}
    assert exp_by_name["历史已授权未首聊"]["agent_chat_done"] is True
    assert exp_by_name["历史已授权未首聊"]["agent_chat_model"] == "llama-3.1-8b"
    assert exp_by_name["历史已首聊"]["agent_chat_done"] is True
    assert exp_by_name["仅APIKey未OAuth"]["agent_chat_done"] is False

    logs = client.get("/api/logs", headers=admin).json()["requests"]
    agent_logs = [r for r in logs if r["id"].startswith("agentchat-")]
    assert len(agent_logs) == 3
    assert all(r["model"] == "llama-3.1-8b" and r["status"] == 200 for r in agent_logs)


def test_agent_chat_401_device_token_retry_and_nonfatal_oauth_failure(gateway):
    import time

    client, _app, admin, _key, mock = gateway

    # 1. HTTP 401 on first chat refreshes device_token (force=True) and succeeds
    b1 = client.post("/api/accounts", headers=admin, json={"name": "重试号"}).json()
    mock.fail_agent_chat_once.add(b1["id"])
    client.post(f"/api/accounts/{b1['id']}/login", headers=admin)
    for _ in range(20):
        st = client.get(f"/api/accounts/{b1['id']}/login/status", headers=admin).json()
        if st["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st["phase"] == "succeeded"
    assert st["account"]["agent_chat_done"] is True
    b1_dev_reqs = [req for aid, req in mock.device_token_requests if aid == b1["id"]]
    assert len(b1_dev_reqs) >= 2

    # 2. Upstream failure during OAuth does NOT fail OAuth; leaves account pending for backfill
    b2 = client.post("/api/accounts", headers=admin, json={"name": "降级号"}).json()
    mock.fail_agent_chat_accounts.add(b2["id"])
    client.post(f"/api/accounts/{b2['id']}/login", headers=admin)
    for _ in range(20):
        st2 = client.get(f"/api/accounts/{b2['id']}/login/status", headers=admin).json()
        if st2["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st2["phase"] == "succeeded"
    assert st2["account"]["oauth_authorized"] is True
    assert st2["account"]["agent_chat_done"] is False
    assert "agent chat upstream down" in st2["account"]["agent_chat_msg"]

    # Once upstream recovers, batch backfill completes b2
    mock.fail_agent_chat_accounts.discard(b2["id"])
    backfill = client.post("/api/accounts/agent-chat", headers=admin)
    assert backfill.status_code == 200
    assert backfill.json()["completed"] == 1
    assert backfill.json()["results"][0]["id"] == b2["id"]

    # 3. Disabling auto_agent_chat_enabled via PATCH /api/config suppresses auto-run on OAuth
    cfg = client.patch("/api/config", headers=admin, json={"auto_agent_chat_enabled": False})
    assert cfg.status_code == 200 and cfg.json()["auto_agent_chat_enabled"] is False
    b3 = client.post("/api/accounts", headers=admin, json={"name": "关闭自动首聊号"}).json()
    client.post(f"/api/accounts/{b3['id']}/login", headers=admin)
    for _ in range(20):
        st3 = client.get(f"/api/accounts/{b3['id']}/login/status", headers=admin).json()
        if st3["phase"] == "succeeded":
            break
        time.sleep(0.2)
    assert st3["phase"] == "succeeded"
    assert st3["account"]["agent_chat_done"] is False


def test_store_migrates_legacy_db_with_agent_chat_columns(tmp_path):
    import sqlite3

    db_path = tmp_path / "gptgodpool.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE accounts (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            uid TEXT NOT NULL DEFAULT '',
            email TEXT NOT NULL DEFAULT '',
            api_key_enc BLOB,
            api_key_preview TEXT NOT NULL DEFAULT '',
            refresh_token_enc BLOB,
            oauth_authorized INTEGER NOT NULL DEFAULT 0,
            proxy TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            auto_checkin INTEGER NOT NULL DEFAULT 1,
            weight INTEGER NOT NULL DEFAULT 1,
            max_concurrency INTEGER NOT NULL DEFAULT 2,
            state TEXT NOT NULL DEFAULT 'unconfigured',
            cooldown_until REAL NOT NULL DEFAULT 0,
            successes INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            last_used REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            device_id TEXT NOT NULL DEFAULT '',
            device_hash TEXT NOT NULL DEFAULT '',
            device_name TEXT NOT NULL DEFAULT '',
            credits REAL,
            credits_updated_at REAL NOT NULL DEFAULT 0,
            last_checkin_date TEXT NOT NULL DEFAULT '',
            last_checkin_credits INTEGER NOT NULL DEFAULT 0,
            last_checkin_at REAL NOT NULL DEFAULT 0,
            last_checkin_msg TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "INSERT INTO accounts(id, name, oauth_authorized, created_at) VALUES (?, ?, 1, 1.0)",
        ("legacy-1", "旧库已授权号"),
    )
    conn.commit()
    conn.close()

    store = Store(tmp_path)
    try:
        acct = store.account("legacy-1")
        assert acct is not None
        assert acct["oauth_authorized"] is True
        assert acct["agent_chat_done"] is False
        assert acct["agent_chat_model"] == ""
        updated = store.patch_account("legacy-1", {"agent_chat_done": True, "agent_chat_model": "llama-3.1-8b"})
        assert updated is not None and updated["agent_chat_done"] is True
        assert updated["agent_chat_model"] == "llama-3.1-8b"
    finally:
        store.close()


def test_pool_prioritizes_highest_credits_skips_depleted_and_recovers_after_checkin(gateway):
    client, app, admin, key, mock = gateway
    store = app.state.store

    # Mirror real scenario: 4 depleted accounts with older last_used + 1 mid + 1 rich account with newer last_used
    a_neg1 = client.post("/api/accounts", headers=admin, json={"name": "neg1", "api_key": "sk-neg-1"}).json()
    a_neg2 = client.post("/api/accounts", headers=admin, json={"name": "neg2", "api_key": "sk-neg-2"}).json()
    a_zero = client.post("/api/accounts", headers=admin, json={"name": "zero", "api_key": "sk-zero"}).json()
    a_mid = client.post("/api/accounts", headers=admin, json={"name": "mid", "api_key": "sk-mid", "max_concurrency": 1}).json()
    a_rich = client.post(
        "/api/accounts", headers=admin, json={"name": "rich", "api_key": "sk-rich", "max_concurrency": 1}
    ).json()

    store.patch_account(a_neg1["id"], {"credits": -151.0, "last_used": 1.0})
    store.patch_account(a_neg2["id"], {"credits": -152.0, "last_used": 2.0})
    store.patch_account(a_zero["id"], {"credits": 0.0, "last_used": 3.0})
    store.patch_account(a_mid["id"], {"credits": 500.0, "last_used": 50.0})
    store.patch_account(a_rich["id"], {"credits": 12626.0, "last_used": 9999999999.0})

    # Depleted flag exposed in overview
    ov = client.get("/api/overview", headers=admin).json()
    by_id = {a["id"]: a for a in ov["accounts"]}
    assert by_id[a_neg1["id"]]["credits_depleted"] is True
    assert by_id[a_zero["id"]]["credits_depleted"] is True
    assert by_id[a_rich["id"]]["credits_depleted"] is False

    # Chat request MUST go directly to the highest-credit account despite newer last_used
    resp = client.post(
        "/v1/chat/completions",
        headers=key,
        json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    assert "sk-rich" in resp.json()["choices"][0]["message"]["content"]
    assert [c[0] for c in mock.chat_calls] == [a_rich["id"]]

    # Concurrency overflow falls back to mid (500), and NEVER picks depleted accounts (<= 0)
    async def _check_order():
        first = await app.state.pool.acquire(set())
        second = await app.state.pool.acquire(set())
        assert first["id"] == a_rich["id"]
        assert second["id"] == a_mid["id"]
        with pytest.raises(PoolUnavailable):
            await app.state.pool.acquire(set())
        await app.state.pool.release(first["id"], 200)
        await app.state.pool.release(second["id"], 200)

    asyncio.run(_check_order())

    # Cooldown caused by 402 is immediately cleared once check-in restores credits > 0
    store.patch_account(
        a_neg1["id"],
        {
            "refresh_token": "RT_NEG1",
            "state": "cooldown",
            "cooldown_until": 9999999999.0,
            "last_error": "剩余积分不足",
        },
    )
    mock.credits[a_neg1["id"]] = -151.0
    ck = client.post(f"/api/accounts/{a_neg1['id']}/checkin", headers=admin)
    assert ck.status_code == 200
    recovered = ck.json()["account"]
    assert recovered["credits"] == 4849.0
    assert recovered["credits_depleted"] is False
    assert recovered["state"] == "ready"
    assert recovered["cooldown_until"] == 0


def test_failover_exceeds_three_bad_accounts_to_reach_healthy_account(gateway):
    client, _app, admin, key, mock = gateway
    for idx in range(1, 5):
        client.post("/api/accounts", headers=admin, json={"name": f"bad{idx}", "api_key": f"sk-bad-{idx}"})
        mock.fail_keys[f"sk-bad-{idx}"] = 402
    client.post("/api/accounts", headers=admin, json={"name": "good5", "api_key": "sk-good-5"})

    resp = client.post(
        "/v1/chat/completions",
        headers=key,
        json={"model": "gemini-3.8-flash", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 200
    assert "sk-good-5" in resp.json()["choices"][0]["message"]["content"]
