from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_MODEL_ID = "gemini-3.8-flash"
AGENT_WARMUP_MODEL_ID = "llama-3.1-8b"
DAILY_CHECKIN_EXPECTED_CREDITS = 5000


class AccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    api_key: str = Field(default="", max_length=256)
    proxy: str = Field(default="", max_length=512)
    auto_assign_proxy: bool = False
    weight: int = Field(default=1, ge=1, le=100)
    max_concurrency: int = Field(default=2, ge=1, le=32)


class AccountPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    api_key: str | None = Field(default=None, max_length=256)
    enabled: bool | None = None
    weight: int | None = Field(default=None, ge=1, le=100)
    max_concurrency: int | None = Field(default=None, ge=1, le=32)
    proxy: str | None = Field(default=None, max_length=512)
    auto_checkin: bool | None = None
    refresh_token: str | None = Field(default=None, max_length=4096)


class ConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    default_model: str | None = Field(default=None, min_length=1, max_length=120)
    auto_checkin_enabled: bool | None = None
    auto_agent_chat_enabled: bool | None = None
    agent_chat_model: str | None = Field(default=None, min_length=1, max_length=120)
    checkin_hour_cst: int | None = Field(default=None, ge=0, le=23)
    balance_refresh_minutes: int | None = Field(default=None, ge=0, le=1440)
    tool_calling_mode: Literal["prompt", "native", "auto"] | None = None


class AgentChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str | None = Field(default=None, min_length=1, max_length=120)
    prompt: str = Field(default="hi", min_length=1, max_length=2000)
    force: bool = False


class ExportedAccountItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(min_length=1, max_length=80)
    uid: str = ""
    email: str = ""
    api_key: str = ""
    refresh_token: str = ""
    proxy: str = ""
    weight: int = Field(default=1, ge=1, le=100)
    max_concurrency: int = Field(default=2, ge=1, le=32)
    enabled: bool = True
    auto_checkin: bool = True
    device_id: str = ""
    device_hash: str = ""
    device_name: str = ""
    credits: float | None = None
    last_checkin_date: str = ""
    last_checkin_credits: int = 0
    agent_chat_done: bool = False
    agent_chat_at: float = 0.0
    agent_chat_model: str = ""
    agent_chat_msg: str = ""


class AccountBundleImport(BaseModel):
    model_config = ConfigDict(extra="ignore")
    accounts: list[ExportedAccountItem] | None = None
    # Also support importing a single account object directly.
    name: str = Field(default="", max_length=80)
    api_key: str = Field(default="", max_length=256)
    refresh_token: str = Field(default="", max_length=1024)
    proxy: str = Field(default="", max_length=512)
    device_id: str = ""

    @model_validator(mode="after")
    def validate_payload(self):
        if self.accounts:
            return self
        if self.api_key.strip() or self.refresh_token.strip():
            self.accounts = [
                ExportedAccountItem(
                    name=self.name.strip() or "导入账号",
                    api_key=self.api_key.strip(),
                    refresh_token=self.refresh_token.strip(),
                    proxy=self.proxy.strip(),
                    device_id=self.device_id.strip(),
                )
            ]
            return self
        raise ValueError("导入内容必须包含 accounts 列表，或包含 api_key / refresh_token 字段")


class ApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)


class ApiKeyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None


class UpstreamApiKeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(default="gptgodpool", min_length=1, max_length=80)
    group_code: str = Field(default="default", min_length=1, max_length=64)
    models: str = Field(default="", max_length=2000)
    tokens: int | None = Field(default=None, ge=1)
    expire_time: str = Field(default="", max_length=64)
    ip_whitelist: str = Field(default="", max_length=1000)
    bind: bool = True


class UpstreamApiKeyRotate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    bind: bool = True


class AutoOAuthRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(default="", max_length=160)
    password: str = Field(default="", max_length=256)
    auto_create_apikey: bool = True
    force_create_apikey: bool = False
    api_key_title: str = Field(default="gptgodpool", min_length=1, max_length=80)
    auto_checkin: bool = False
    auto_agent_chat: bool = True


class AutoOnboardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=160)
    password: str = Field(min_length=1, max_length=256)
    name: str = Field(default="", max_length=80)
    proxy: str = Field(default="", max_length=512)
    weight: int = Field(default=1, ge=1, le=100)
    max_concurrency: int = Field(default=2, ge=1, le=32)
    auto_create_apikey: bool = True
    force_create_apikey: bool = False
    api_key_title: str = Field(default="gptgodpool", min_length=1, max_length=80)
    auto_checkin: bool = False
    auto_agent_chat: bool = True


class BatchAutoOnboardRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[AutoOnboardRequest] = Field(min_length=1, max_length=100)


class EmailPoolNextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Literal["outlook", "cloudflare"] = "outlook"
    generate_password: bool = True


class EmailPoolPollRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=160)
    provider: Literal["outlook", "cloudflare"] = "outlook"
    token: str = Field(default="", max_length=4096)
    timeout: int = Field(default=90, ge=5, le=300)
    interval: int = Field(default=3, ge=1, le=15)
    min_timestamp: float = Field(default=0.0, ge=0.0)


class EmailPoolBlacklistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=160)
    reason: str = Field(default="manual", max_length=240)


class BrowserAssistStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=160)
    password: str = Field(min_length=1, max_length=256)
    provider: Literal["outlook", "cloudflare"] = "outlook"
    token: str = Field(default="", max_length=4096)
    invite_code: str = Field(default="", max_length=128)
    proxy: str = Field(default="", max_length=512)
    use_proxy_pool: bool = True
    auto_submit: bool = True
    auto_create_apikey: bool = True
    auto_checkin: bool = False
    mail_timeout: int = Field(default=180, ge=15, le=300)
    register_timeout: int = Field(default=300, ge=30, le=600)


class BatchBrowserAssistStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_count: int = Field(default=3, ge=1, le=100)
    concurrency: int = Field(default=2, ge=1, le=6)
    provider: Literal["outlook", "cloudflare"] = "outlook"
    invite_code: str = Field(default="", max_length=128)
    proxy: str = Field(default="", max_length=512)
    use_proxy_pool: bool = True
    auto_submit: bool = True
    auto_create_apikey: bool = True
    auto_checkin: bool = False
    mail_timeout: int = Field(default=180, ge=15, le=300)
    register_timeout: int = Field(default=360, ge=30, le=600)


class ProxyPoolSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    raw_text: str = Field(default="", max_length=200000)
    default_scheme: Literal["http", "https", "socks5", "socks5h"] = "http"
    default_host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    exclusive: bool = True


class ProxyPoolAssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force_reassign: bool = False
    exclusive: bool | None = None


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["system", "developer", "user", "assistant", "tool", "function"]
    content: str | list[dict[str, Any]] | None = None
    name: str | None = Field(default=None, max_length=128)
    tool_call_id: str | None = Field(default=None, max_length=128)
    tool_calls: list[dict[str, Any]] | None = None

    def text_content(self) -> str:
        if isinstance(self.content, str):
            return self.content
        if not isinstance(self.content, list):
            return ""
        parts: list[str] = []
        for item in self.content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type in ("text", "input_text") and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts)

    def image_urls(self) -> list[str]:
        if not isinstance(self.content, list):
            return []
        urls: list[str] = []
        for item in self.content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "image_url":
                img = item.get("image_url")
                if isinstance(img, str) and img.strip():
                    urls.append(img.strip())
                elif isinstance(img, dict) and isinstance(img.get("url"), str) and img["url"].strip():
                    urls.append(img["url"].strip())
            elif item_type == "input_image" and isinstance(item.get("image_url"), str) and item["image_url"].strip():
                urls.append(item["image_url"].strip())
        return urls


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = Field(default=DEFAULT_MODEL_ID, min_length=1, max_length=120)
    messages: list[ChatMessage] = Field(min_length=1, max_length=200)
    stream: bool = False
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None
    parallel_tool_calls: bool | None = None
