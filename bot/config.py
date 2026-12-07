import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

# 未填这些直接启动失败，避免跑起来才发现
_REQUIRED = [
    "BOT_TOKEN",
    "PRIVATE_CHAT_ID",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
]


@dataclass
class Config:
    bot_token: str
    private_chat_id: int
    source_chats: list | None
    owner_id: int | None
    bot_api_base: str
    r2_account_id: str
    r2_access_key: str
    r2_secret_key: str
    r2_bucket: str
    r2_prefix: str
    notify: bool
    notify_ttl: int
    db_path: str
    log_level: str


def _parse_ids(raw: str):
    items = []
    for part in raw.split(","):
        part = part.strip()
        if part:
            items.append(int(part))
    return items or None


def _env(name: str, default: str = "") -> str:
    # 环境变量缺失或为空串时都回退默认值（Actions 里未设置的 Secret 会注入空串）
    value = os.environ.get(name)
    return default if not value else value


def load_config() -> Config:
    e = os.environ.get
    missing = [k for k in _REQUIRED if not e(k)]
    if missing:
        raise SystemExit("缺少必需的环境变量：" + ", ".join(missing))

    return Config(
        bot_token=_env("BOT_TOKEN"),
        private_chat_id=int(_env("PRIVATE_CHAT_ID", "0")),
        source_chats=_parse_ids(_env("SOURCE_CHATS")),
        owner_id=int(_env("OWNER_ID")) if _env("OWNER_ID") else None,
        bot_api_base=_env("BOT_API_BASE").strip(),
        r2_account_id=_env("R2_ACCOUNT_ID"),
        r2_access_key=_env("R2_ACCESS_KEY_ID"),
        r2_secret_key=_env("R2_SECRET_ACCESS_KEY"),
        r2_bucket=_env("R2_BUCKET"),
        r2_prefix=_env("R2_PREFIX", "tg"),
        notify=_env("NOTIFY", "true").lower() == "true",
        notify_ttl=int(_env("NOTIFY_TTL", "3")),
        db_path=_env("DB_PATH", "archive.db"),
        log_level=_env("LOG_LEVEL", "INFO").upper(),
    )
