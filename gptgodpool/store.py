from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .device import (
    compute_device_hash,
    generate_device_name,
    generate_unique_device,
    is_valid_device_id,
    normalize_device_id,
)
from .models import AGENT_WARMUP_MODEL_ID, DEFAULT_MODEL_ID, AccountCreate, ExportedAccountItem

CST = timezone(timedelta(hours=8))

_FALLBACK_MODELS: list[dict[str, Any]] = [
    {"id": "gemini-3.8-flash", "name": "gemini-3.8-flash", "owned_by": "gptgod"},
    {"id": "gpt-4.1-mini", "name": "gpt-4.1-mini", "owned_by": "gptgod"},
]


def _load_bundled_models() -> list[dict[str, Any]]:
    path = Path(__file__).with_name("bundled_models.json")
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list) and data:
                return data
        except (OSError, ValueError):
            pass
    return list(_FALLBACK_MODELS)


BUNDLED_MODELS: list[dict[str, Any]] = _load_bundled_models()


def today_cst_date() -> str:
    return datetime.now(CST).strftime("%Y-%m-%d")


def _hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _mask_key(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return ""
    if len(raw) <= 12:
        return raw[:4] + "••••"
    return raw[:10] + "••••" + raw[-4:]


class Store:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.cipher = Fernet(self._key_file("encryption.key", lambda: Fernet.generate_key().decode()).encode())
        self.admin_key = os.getenv("GPTGODPOOL_ADMIN_KEY") or self._key_file(
            "admin.key", lambda: secrets.token_urlsafe(36)
        )
        self.api_key = os.getenv("GPTGODPOOL_API_KEY") or self._key_file(
            "api.key", lambda: "sk-gptgod-" + secrets.token_urlsafe(32)
        )
        self.db = sqlite3.connect(self.directory / "gptgodpool.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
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
                last_checkin_msg TEXT NOT NULL DEFAULT '',
                password_enc BLOB,
                agent_chat_done INTEGER NOT NULL DEFAULT 0,
                agent_chat_at REAL NOT NULL DEFAULT 0,
                agent_chat_model TEXT NOT NULL DEFAULT '',
                agent_chat_msg TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                key_hash TEXT UNIQUE NOT NULL,
                key_preview TEXT NOT NULL,
                secret BLOB NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                request_count INTEGER NOT NULL DEFAULT 0,
                last_used_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                account_id TEXT,
                api_key_id TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL,
                status INTEGER NOT NULL,
                duration_ms INTEGER NOT NULL,
                output_chars INTEGER NOT NULL,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS requests_created ON requests(created_at);
            """
        )
        self._ensure_schema_migrations()
        self._ensure_default_api_key()
        self.db.commit()

    def _ensure_schema_migrations(self) -> None:
        cols = {row["name"] for row in self.db.execute("PRAGMA table_info(accounts)").fetchall()}
        if "password_enc" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN password_enc BLOB")
        if "agent_chat_done" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN agent_chat_done INTEGER NOT NULL DEFAULT 0")
        if "agent_chat_at" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN agent_chat_at REAL NOT NULL DEFAULT 0")
        if "agent_chat_model" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN agent_chat_model TEXT NOT NULL DEFAULT ''")
        if "agent_chat_msg" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN agent_chat_msg TEXT NOT NULL DEFAULT ''")

    def _key_file(self, name: str, factory) -> str:
        path = self.directory / name
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(factory())
            try:
                path.chmod(0o600)
            except OSError:
                pass
        except FileExistsError:
            pass
        value = path.read_text(encoding="utf-8").strip()
        if not value:
            raise RuntimeError(f"密钥文件为空: {path}")
        return value

    def _encrypt(self, raw: str) -> bytes | None:
        cleaned = raw.strip()
        if not cleaned:
            return None
        return self.cipher.encrypt(cleaned.encode("utf-8"))

    def _decrypt(self, blob: bytes | None) -> str:
        if not blob:
            return ""
        try:
            return self.cipher.decrypt(blob).decode("utf-8")
        except InvalidToken:
            return ""

    def _ensure_default_api_key(self):
        count = self.db.execute("SELECT COUNT(*) FROM api_keys").fetchone()[0]
        if count == 0:
            self.create_api_key("默认客户端密钥", raw_key=self.api_key)

    def _used_device_ids(self, exclude_account_id: str = "") -> set[str]:
        rows = self.db.execute("SELECT id, device_id FROM accounts").fetchall()
        return {
            r["device_id"].strip().lower()
            for r in rows
            if r["id"] != exclude_account_id and isinstance(r["device_id"], str) and r["device_id"].strip()
        }

    @staticmethod
    def public(row) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        has_api_key = bool(result.pop("api_key_enc", None))
        has_refresh = bool(result.pop("refresh_token_enc", None))
        has_password = bool(result.pop("password_enc", None))
        result["has_api_key"] = has_api_key
        result["has_refresh_token"] = has_refresh
        result["has_password"] = has_password
        result["oauth_authorized"] = bool(result["oauth_authorized"]) or has_refresh
        result["proxy_bound"] = bool(result.get("proxy"))
        result["enabled"] = bool(result["enabled"])
        result["auto_checkin"] = bool(result["auto_checkin"])
        result["agent_chat_done"] = bool(result.get("agent_chat_done"))
        result["checked_in_today"] = result.get("last_checkin_date") == today_cst_date()
        raw_credits = result.get("credits")
        result["credits_depleted"] = raw_credits is not None and float(raw_credits) <= 0
        if result["state"] == "cooldown" and result["cooldown_until"] <= time.time():
            result["state"] = "ready" if has_api_key else "oauth_only"
        return result

    def accounts(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM accounts ORDER BY created_at DESC").fetchall()
            return [self.public(row) for row in rows if row is not None]

    def account(self, account_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM accounts WHERE id=?", (account_id,)).fetchone()
            return self.public(row)

    def find_account_by_email(self, email: str) -> dict[str, Any] | None:
        target = email.strip().casefold()
        if not target:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM accounts WHERE LOWER(email)=? ORDER BY created_at DESC LIMIT 1",
                (target,),
            ).fetchone()
            return self.public(row)

    def account_api_key(self, account_id: str) -> str:
        with self.lock:
            row = self.db.execute("SELECT api_key_enc FROM accounts WHERE id=?", (account_id,)).fetchone()
            return self._decrypt(row["api_key_enc"]) if row else ""

    def account_refresh_token(self, account_id: str) -> str:
        with self.lock:
            row = self.db.execute("SELECT refresh_token_enc FROM accounts WHERE id=?", (account_id,)).fetchone()
            return self._decrypt(row["refresh_token_enc"]) if row else ""

    def account_password(self, account_id: str) -> str:
        with self.lock:
            row = self.db.execute("SELECT password_enc FROM accounts WHERE id=?", (account_id,)).fetchone()
            return self._decrypt(row["password_enc"]) if row else ""

    def create_account(self, account: AccountCreate) -> dict[str, Any]:
        account_id = str(uuid.uuid4())
        api_key = account.api_key.strip()
        state = "ready" if api_key else "unconfigured"
        with self.lock, self.db:
            dev = generate_unique_device(self._used_device_ids())
            self.db.execute(
                """
                INSERT INTO accounts(
                    id, name, api_key_enc, api_key_preview, proxy, weight, max_concurrency,
                    state, created_at, device_id, device_hash, device_name
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    account.name.strip(),
                    self._encrypt(api_key),
                    _mask_key(api_key),
                    account.proxy.strip(),
                    account.weight,
                    account.max_concurrency,
                    state,
                    time.time(),
                    dev["device_id"],
                    dev["device_hash"],
                    dev["device_name"],
                ),
            )
            created = self.account(account_id)
            assert created is not None
            return created

    def patch_account(self, account_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
        if not values:
            return self.account(account_id)
        allowed = {
            "name",
            "uid",
            "email",
            "oauth_authorized",
            "proxy",
            "enabled",
            "auto_checkin",
            "weight",
            "max_concurrency",
            "state",
            "cooldown_until",
            "successes",
            "failures",
            "last_error",
            "last_used",
            "device_id",
            "device_hash",
            "device_name",
            "credits",
            "credits_updated_at",
            "last_checkin_date",
            "last_checkin_credits",
            "last_checkin_at",
            "last_checkin_msg",
            "agent_chat_done",
            "agent_chat_at",
            "agent_chat_model",
            "agent_chat_msg",
        }
        clean: dict[str, Any] = {}
        if "api_key" in values and values["api_key"] is not None:
            raw_key = str(values["api_key"]).strip()
            clean["api_key_enc"] = self._encrypt(raw_key)
            clean["api_key_preview"] = _mask_key(raw_key)
            if "state" not in values:
                existing = self.account(account_id)
                if raw_key and existing and existing["state"] in ("unconfigured", "oauth_only", "expired"):
                    clean["state"] = "ready"
                    clean["last_error"] = ""
                    clean["cooldown_until"] = 0
                elif not raw_key and existing:
                    clean["state"] = "oauth_only" if existing["oauth_authorized"] else "unconfigured"
        if "refresh_token" in values and values["refresh_token"] is not None:
            raw_rt = str(values["refresh_token"]).strip()
            clean["refresh_token_enc"] = self._encrypt(raw_rt)
            if raw_rt:
                clean["oauth_authorized"] = 1
        if "password" in values and values["password"] is not None:
            raw_pwd = str(values["password"]).strip()
            clean["password_enc"] = self._encrypt(raw_pwd)
        for k, v in values.items():
            if k in allowed:
                clean[k] = int(v) if isinstance(v, bool) else v
        if not clean:
            return self.account(account_id)
        cols = ", ".join(f"{k}=?" for k in clean)
        with self.lock, self.db:
            self.db.execute(f"UPDATE accounts SET {cols} WHERE id=?", [*clean.values(), account_id])
            return self.account(account_id)

    def ensure_account_device(self, account_id: str, *, regenerate: bool = False) -> dict[str, Any] | None:
        with self.lock, self.db:
            row = self.db.execute("SELECT id, device_id, device_name FROM accounts WHERE id=?", (account_id,)).fetchone()
            if not row:
                return None
            used = self._used_device_ids(exclude_account_id=account_id)
            existing = (row["device_id"] or "").strip().lower()
            if not regenerate and is_valid_device_id(existing) and existing not in used:
                dev_id = normalize_device_id(existing)
                dev_hash = compute_device_hash(dev_id)
                dev_name = row["device_name"] or generate_device_name(dev_id)
            else:
                dev = generate_unique_device(used | ({existing} if existing else set()))
                dev_id, dev_hash, dev_name = dev["device_id"], dev["device_hash"], dev["device_name"]
            self.db.execute(
                "UPDATE accounts SET device_id=?, device_hash=?, device_name=? WHERE id=?",
                (dev_id, dev_hash, dev_name, account_id),
            )
            return self.account(account_id)

    def delete_account(self, account_id: str):
        with self.lock, self.db:
            self.db.execute("DELETE FROM accounts WHERE id=?", (account_id,))

    def export_accounts(self, account_ids: list[str] | None = None) -> list[dict[str, Any]]:
        selected = set(account_ids or [])
        exported: list[dict[str, Any]] = []
        with self.lock:
            for acc in self.accounts():
                if selected and acc["id"] not in selected:
                    continue
                api_key = self.account_api_key(acc["id"])
                refresh_token = self.account_refresh_token(acc["id"])
                if not api_key and not refresh_token:
                    continue
                exported.append(
                    {
                        "name": acc["name"],
                        "uid": acc["uid"],
                        "email": acc["email"],
                        "api_key": api_key,
                        "refresh_token": refresh_token,
                        "proxy": acc["proxy"],
                        "weight": acc["weight"],
                        "max_concurrency": acc["max_concurrency"],
                        "enabled": acc["enabled"],
                        "auto_checkin": acc["auto_checkin"],
                        "device_id": acc["device_id"],
                        "device_hash": acc["device_hash"],
                        "device_name": acc["device_name"],
                        "credits": acc["credits"],
                        "last_checkin_date": acc["last_checkin_date"],
                        "last_checkin_credits": acc["last_checkin_credits"],
                        "agent_chat_done": acc["agent_chat_done"],
                        "agent_chat_at": acc["agent_chat_at"],
                        "agent_chat_model": acc["agent_chat_model"],
                        "agent_chat_msg": acc["agent_chat_msg"],
                    }
                )
        return exported

    def import_account_bundle(self, items: list[ExportedAccountItem]) -> dict[str, Any]:
        imported_ids: list[str] = []
        with self.lock, self.db:
            used_devices = self._used_device_ids()
            for item in items:
                account_id = str(uuid.uuid4())
                cand = normalize_device_id(item.device_id) if is_valid_device_id(item.device_id) else ""
                if cand and cand not in used_devices:
                    dev_id = cand
                    dev_hash = compute_device_hash(dev_id)
                    dev_name = item.device_name.strip() or generate_device_name(dev_id)
                else:
                    dev = generate_unique_device(used_devices)
                    dev_id, dev_hash, dev_name = dev["device_id"], dev["device_hash"], dev["device_name"]
                used_devices.add(dev_id)
                api_key = item.api_key.strip()
                rt = item.refresh_token.strip()
                state = "ready" if api_key else ("oauth_only" if rt else "unconfigured")
                self.db.execute(
                    """
                    INSERT INTO accounts(
                        id, name, uid, email, api_key_enc, api_key_preview, refresh_token_enc,
                        oauth_authorized, proxy, enabled, auto_checkin, weight, max_concurrency,
                        state, created_at, device_id, device_hash, device_name, credits,
                        last_checkin_date, last_checkin_credits,
                        agent_chat_done, agent_chat_at, agent_chat_model, agent_chat_msg
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id,
                        item.name.strip() or "导入账号",
                        item.uid.strip(),
                        item.email.strip(),
                        self._encrypt(api_key),
                        _mask_key(api_key),
                        self._encrypt(rt),
                        1 if rt else 0,
                        item.proxy.strip(),
                        1 if item.enabled else 0,
                        1 if item.auto_checkin else 0,
                        item.weight,
                        item.max_concurrency,
                        state,
                        time.time(),
                        dev_id,
                        dev_hash,
                        dev_name,
                        item.credits,
                        item.last_checkin_date.strip(),
                        item.last_checkin_credits,
                        1 if item.agent_chat_done else 0,
                        float(item.agent_chat_at or 0.0),
                        item.agent_chat_model.strip(),
                        item.agent_chat_msg.strip(),
                    ),
                )
                imported_ids.append(account_id)
        return {"imported": len(imported_ids), "account_ids": imported_ids}

    # --- Multi Client API Keys ---

    def api_keys(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT id, name, key_preview, enabled, request_count, last_used_at, created_at "
                "FROM api_keys ORDER BY created_at ASC"
            ).fetchall()
            return [{**dict(r), "enabled": bool(r["enabled"])} for r in rows]

    def api_key_item(self, key_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(
                "SELECT id, name, key_preview, enabled, request_count, last_used_at, created_at "
                "FROM api_keys WHERE id=?",
                (key_id,),
            ).fetchone()
            return {**dict(row), "enabled": bool(row["enabled"])} if row else None

    def create_api_key(self, name: str, raw_key: str | None = None) -> dict[str, Any]:
        key_id = str(uuid.uuid4())
        secret_key = raw_key or ("sk-gptgod-" + secrets.token_urlsafe(32))
        now = time.time()
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO api_keys(id, name, key_hash, key_preview, secret, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    key_id,
                    name.strip(),
                    _hash_key(secret_key),
                    _mask_key(secret_key),
                    self.cipher.encrypt(secret_key.encode("utf-8")),
                    now,
                ),
            )
            item = self.api_key_item(key_id)
            assert item is not None
            return {**item, "key": secret_key}

    def api_key_secret(self, key_id: str) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT secret FROM api_keys WHERE id=?", (key_id,)).fetchone()
            if not row:
                return None
            return self.cipher.decrypt(row["secret"]).decode("utf-8")

    def patch_api_key(self, key_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
        clean = {k: int(v) if isinstance(v, bool) else v for k, v in values.items() if k in {"name", "enabled"}}
        if not clean:
            return self.api_key_item(key_id)
        cols = ", ".join(f"{k}=?" for k in clean)
        with self.lock, self.db:
            self.db.execute(f"UPDATE api_keys SET {cols} WHERE id=?", [*clean.values(), key_id])
            return self.api_key_item(key_id)

    def delete_api_key(self, key_id: str):
        with self.lock, self.db:
            self.db.execute("DELETE FROM api_keys WHERE id=?", (key_id,))

    def verify_api_key(self, token: str) -> dict[str, Any] | None:
        if not token:
            return None
        digest = _hash_key(token)
        with self.lock:
            row = self.db.execute(
                "SELECT id, name, key_hash, enabled FROM api_keys WHERE key_hash=?", (digest,)
            ).fetchone()
            if not row or not row["enabled"]:
                return None
            if not hmac.compare_digest(row["key_hash"].encode(), digest.encode()):
                return None
            return {"id": row["id"], "name": row["name"]}

    def record_key_usage(self, key_id: str):
        with self.lock, self.db:
            self.db.execute(
                "UPDATE api_keys SET request_count=request_count+1, last_used_at=? WHERE id=?",
                (time.time(), key_id),
            )

    # --- Logs, Stats & Catalog ---

    def log(
        self,
        request_id: str,
        account_id: str | None,
        model: str,
        status: int,
        duration_ms: int,
        output_chars: int,
        error: str = "",
        api_key_id: str = "",
    ):
        with self.lock, self.db:
            self.db.execute(
                """
                INSERT INTO requests(id, created_at, account_id, api_key_id, model, status, duration_ms, output_chars, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (request_id, time.time(), account_id, api_key_id, model, status, duration_ms, output_chars, error[:240]),
            )
            self.db.execute(
                "DELETE FROM requests WHERE id IN (SELECT id FROM requests ORDER BY created_at DESC LIMIT -1 OFFSET 10000)"
            )

    def logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute(
                "SELECT r.*, a.name AS account_name, k.name AS key_name "
                "FROM requests r LEFT JOIN accounts a ON a.id=r.account_id "
                "LEFT JOIN api_keys k ON k.id=r.api_key_id "
                "ORDER BY r.created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict[str, Any]:
        with self.lock:
            row = self.db.execute(
                "SELECT COUNT(*) total, COALESCE(SUM(status=200),0) success, "
                "COALESCE(AVG(CASE WHEN status=200 THEN duration_ms END),0) avg_ms "
                "FROM requests WHERE created_at>=?",
                (time.time() - 86400,),
            ).fetchone()
            return dict(row)

    def _catalog_file(self) -> Path:
        return self.directory / "model_catalog.json"

    def save_catalog(self, models: list[dict[str, Any]], *, source: str = "upstream") -> list[dict[str, Any]]:
        bundled_by_id = {str(m.get("id") or ""): m for m in BUNDLED_MODELS if isinstance(m, dict)}
        clean: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in models:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or m.get("model") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            fallback = bundled_by_id.get(mid, {})
            entry: dict[str, Any] = {
                "id": mid,
                "name": str(m.get("name") or mid),
                "owned_by": str(m.get("owned_by") or fallback.get("owned_by") or "gptgod"),
            }
            for field in ("billing_type", "credits_per_call", "input_price", "output_price", "price_label"):
                val = m.get(field)
                if val is None:
                    val = fallback.get(field)
                if val is not None:
                    entry[field] = val
            clean.append(entry)
        if not clean:
            raise ValueError("模型目录不能为空")
        clean.sort(key=lambda item: (0 if item["id"] == self.default_model() else 1, item["id"]))
        payload = {"models": clean, "updated_at": time.time(), "source": source}
        with self.lock:
            self._catalog_file().write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return clean

    def catalog(self) -> list[dict[str, Any]]:
        bundled_by_id = {str(m.get("id") or ""): m for m in BUNDLED_MODELS if isinstance(m, dict)}
        path = self._catalog_file()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("models"), list) and data["models"]:
                    enriched: list[dict[str, Any]] = []
                    for item in data["models"]:
                        if not isinstance(item, dict):
                            continue
                        row = dict(item)
                        fallback = bundled_by_id.get(str(row.get("id") or ""), {})
                        for field in ("billing_type", "credits_per_call", "input_price", "output_price", "price_label"):
                            if row.get(field) is None and fallback.get(field) is not None:
                                row[field] = fallback[field]
                        enriched.append(row)
                    if enriched:
                        return enriched
            except (OSError, ValueError):
                pass
        return list(BUNDLED_MODELS)

    def default_model(self) -> str:
        env_default = os.getenv("GPTGODPOOL_DEFAULT_MODEL", "").strip()
        saved = self.get_setting("default_model", "").strip()
        return saved or env_default or DEFAULT_MODEL_ID

    def agent_chat_model(self) -> str:
        env_model = os.getenv("GPTGODPOOL_AGENT_CHAT_MODEL", "").strip()
        saved = self.get_setting("agent_chat_model", "").strip()
        return saved or env_model or AGENT_WARMUP_MODEL_ID

    def get_setting(self, key: str, default: str = "") -> str:
        with self.lock:
            row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if not row or row["value"] is None:
            return default
        return str(row["value"])

    def get_int_setting(self, key: str, default: int) -> int:
        raw = self.get_setting(key, "")
        try:
            return int(raw) if raw != "" else default
        except (TypeError, ValueError):
            return default

    def get_bool_setting(self, key: str, default: bool) -> bool:
        raw = self.get_setting(key, "").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        return default

    def set_setting(self, key: str, value: str):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def close(self):
        self.db.close()
