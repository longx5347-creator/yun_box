import asyncio
import datetime
import hashlib
import io
import logging
import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.types import Message

from .config import Config
from .r2 import R2
from .rules import TARGET_CLOUD, TARGET_PRIVATE, parse_tag
from .store import Store

log = logging.getLogger("r2-archive-bot")

OFFICIAL_LIMIT = 20 * 1024 * 1024          # 官方 Bot API 下载上限
LOCAL_LIMIT = 2 * 1024 * 1024 * 1024       # 自建本地 Bot API server 上限
GROUP_FLUSH_DELAY = 1.5                     # 相册消息聚合等待（秒）

HELP_TEXT = (
    "📦 <b>归档机器人</b>\n\n"
    "在来源群里发内容，用<b>结尾</b>的说明决定存到哪：\n\n"
    "• 内容 + <code>mm</code> → 存到云盘（Cloudflare R2）\n"
    "• 内容 + <code>mn</code> → 转发到私密群\n\n"
    "例：\n"
    "<code>https://example.com mm</code>\n"
    "<code>这是一段笔记 mn</code>\n\n"
    "支持链接、文字、图片、视频、文件等；处理完会回执，并按规则删除源消息（有权限时）。"
)

_BAD_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name: str) -> str:
    return _BAD_NAME.sub("_", name).strip() or "file"


def _media_of(msg: Message):
    """返回 (可下载对象, 建议文件名)；无媒体返回 None。"""
    if msg.document:
        return msg.document, safe_name(msg.document.file_name or msg.document.file_unique_id)
    if msg.video:
        return msg.video, safe_name(msg.video.file_name or f"{msg.video.file_unique_id}.mp4")
    if msg.audio:
        return msg.audio, safe_name(msg.audio.file_name or f"{msg.audio.file_unique_id}.mp3")
    if msg.voice:
        return msg.voice, f"{msg.voice.file_unique_id}.ogg"
    if msg.photo:
        return msg.photo[-1], f"{msg.photo[-1].file_unique_id}.jpg"
    return None


class ArchiveBot:
    def __init__(self, bot: Bot, cfg: Config, r2: R2, store: Store):
        self.bot = bot
        self.cfg = cfg
        self.r2 = r2
        self.store = store
        self.media_limit = LOCAL_LIMIT if cfg.bot_api_base else OFFICIAL_LIMIT
        self._groups: dict[str, dict] = {}
        self.router = Router()
        self.router.message.register(
            self.on_message,
            F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}),
        )
        self.router.message.register(self.on_private, F.chat.type == ChatType.PRIVATE)

    # ---------- 私聊菜单 ----------
    async def on_private(self, msg: Message):
        # 绑定了所有者时，只在私聊回应本人，其它人静默忽略
        if self.cfg.owner_id and (not msg.from_user or msg.from_user.id != self.cfg.owner_id):
            return
        text = (msg.text or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text else ""
        if cmd == "/id":
            who = msg.from_user.id if msg.from_user else 0
            await msg.answer(f"你的 Telegram id：<code>{who}</code>", parse_mode="HTML")
        elif cmd in ("/start", "/help"):
            await msg.answer(HELP_TEXT, parse_mode="HTML")

    # ---------- 入口 ----------
    async def on_message(self, msg: Message):
        if msg.from_user and msg.from_user.id == self.bot.id:
            return
        if self.cfg.source_chats and msg.chat.id not in self.cfg.source_chats:
            return

        target, clean = parse_tag(msg.text or msg.caption)

        # 相册：等待同组其它消息到齐后再一起处理
        if msg.media_group_id:
            group = self._groups.setdefault(
                msg.media_group_id, {"target": None, "items": [], "task": None}
            )
            if target:
                group["target"] = target
            group["items"].append((msg, clean))
            if group["task"]:
                group["task"].cancel()
            group["task"] = asyncio.create_task(self._flush_group(msg.media_group_id))
            return

        if not target:
            return
        await self._handle(msg, target, clean)

    async def _flush_group(self, gid: str):
        await asyncio.sleep(GROUP_FLUSH_DELAY)
        group = self._groups.pop(gid, None)
        if not group or not group["target"]:
            return  # 相册里没带说明，整组忽略
        for msg, clean in group["items"]:
            await self._handle(msg, group["target"], clean)

    # ---------- 分发 ----------
    async def _handle(self, msg: Message, target: str, clean: str):
        try:
            if target == TARGET_PRIVATE:
                await self._forward(msg)
                await self._notify(msg, "✅ 已转发到私密群")
            else:
                await self._to_cloud(msg, clean)
        except Exception as exc:
            log.exception("处理失败 msg=%s", msg.message_id)
            await self._notify(msg, f"⚠️ 处理失败：{exc}")
        finally:
            await self._delete_source(msg)

    async def _forward(self, msg: Message):
        await self.bot.forward_message(self.cfg.private_chat_id, msg.chat.id, msg.message_id)

    async def _to_cloud(self, msg: Message, clean: str):
        media = _media_of(msg)
        today = datetime.date.today().isoformat()

        # 媒体文件
        if media:
            obj, name = media
            uid = obj.file_unique_id
            if self.store.seen(uid):
                await self._notify(msg, "⏭ 重复文件，已跳过")
                return
            size = obj.file_size or 0
            if size > self.media_limit:
                raise ValueError(
                    f"文件 {size / 1048576:.1f}MB 超过上限 {self.media_limit // 1048576}MB"
                    "（自建本地 Bot API server 可提升到 2GB）"
                )
            buf = io.BytesIO()
            await self.bot.download(obj, destination=buf)
            key = f"media/{today}/{name}"
            await self.r2.put(key, buf.getvalue())
            self.store.mark(uid, TARGET_CLOUD, key, msg.chat.id, msg.message_id)
            log.info("媒体已入库 %s", key)
            await self._notify(msg, "✅ 已存入云盘")
            return

        # 纯文本 / 链接
        content = (clean or "").strip()
        if not content:
            raise ValueError("没有可保存的内容")
        uid = "txt:" + hashlib.sha1(content.encode("utf-8")).hexdigest()
        if self.store.seen(uid):
            await self._notify(msg, "⏭ 重复内容，已跳过")
            return
        stamp = datetime.datetime.now().strftime("%H%M%S")
        h = hashlib.md5(f"{msg.chat.id}:{msg.message_id}".encode()).hexdigest()[:8]
        key = f"links/{today}/{stamp}-{h}.txt"
        await self.r2.put(key, content.encode("utf-8"), content_type="text/plain; charset=utf-8")
        self.store.mark(uid, TARGET_CLOUD, key, msg.chat.id, msg.message_id)
        log.info("文本已入库 %s", key)
        await self._notify(msg, "✅ 已存入云盘")

    # ---------- 收尾 ----------
    async def _notify(self, msg: Message, text: str):
        if not self.cfg.notify:
            return
        try:
            sent = await self.bot.send_message(msg.chat.id, text)
            asyncio.create_task(self._delayed_delete(msg.chat.id, sent.message_id, self.cfg.notify_ttl))
        except Exception as exc:
            log.warning("发送提示失败: %s", exc)

    async def _delayed_delete(self, chat_id: int, message_id: int, ttl: int):
        await asyncio.sleep(ttl)
        try:
            await self.bot.delete_message(chat_id, message_id)
        except Exception:
            pass

    async def _delete_source(self, msg: Message):
        # 客户发来的消息：有权限就删，没有就忽略
        try:
            await self.bot.delete_message(msg.chat.id, msg.message_id)
        except Exception:
            pass
