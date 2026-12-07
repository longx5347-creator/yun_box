import asyncio
import datetime
import hashlib
import io
import logging
import re

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from .config import Config
from .r2 import R2
from .rules import TARGET_CLOUD, TARGET_PRIVATE
from .store import Store

log = logging.getLogger("r2-archive-bot")

OFFICIAL_LIMIT = 20 * 1024 * 1024          # 官方 Bot API 下载上限
LOCAL_LIMIT = 2 * 1024 * 1024 * 1024       # 自建本地 Bot API server 上限
GROUP_FLUSH_DELAY = 1.5                     # 相册消息聚合等待（秒）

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

        # 运行状态：开始/停止总开关；目标由隐藏命令选定，切换目标需重新点「开始」
        self.active = False          # 是否已点「开始」
        self.awaiting_target = False  # 已开始、等待选择转存目标
        self.target = None           # TARGET_PRIVATE / TARGET_CLOUD / None

        self.router = Router()
        self.router.message.register(
            self.on_message,
            F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL}),
        )
        self.router.message.register(self.on_private, F.chat.type == ChatType.PRIVATE)
        self.router.callback_query.register(self.on_callback)

    # ---------- 私聊面板 ----------
    @staticmethod
    def _panel() -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[[
                InlineKeyboardButton(text="▶ 开始", callback_data="start"),
                InlineKeyboardButton(text="⏹ 停止", callback_data="stop"),
            ]]
        )

    async def on_private(self, msg: Message):
        # 绑定了所有者时，只在私聊回应本人，其它人静默忽略
        if self.cfg.owner_id and (not msg.from_user or msg.from_user.id != self.cfg.owner_id):
            return
        text = (msg.text or "").strip()
        low = text.lower()
        cmd = low.split()[0].split("@")[0] if low else ""

        if cmd == "/id":
            who = msg.from_user.id if msg.from_user else 0
            await msg.answer(f"你的 Telegram id：<code>{who}</code>", parse_mode="HTML")
            return

        if cmd == "/start":
            # 只给按钮，不做任何说明
            await msg.answer("\u2063", reply_markup=self._panel())
            return

        # 隐藏命令：仅在已点「开始」等待选择目标时生效
        if self.awaiting_target:
            if low in ("私密", "sm"):
                self.target = TARGET_PRIVATE
                self.awaiting_target = False
                log.info("目标已设为：私密频道")
            elif low in ("云盘", "yun"):
                self.target = TARGET_CLOUD
                self.awaiting_target = False
                log.info("目标已设为：云盘")

    async def on_callback(self, cb: CallbackQuery):
        if self.cfg.owner_id and (not cb.from_user or cb.from_user.id != self.cfg.owner_id):
            await cb.answer()
            return
        data = cb.data or ""
        if data == "start":
            # 重新点「开始」= 复位目标，等待重新选择
            self.active = True
            self.awaiting_target = True
            self.target = None
            log.info("已开始，等待选择转存目标")
        elif data == "stop":
            self.active = False
            self.awaiting_target = False
            self.target = None
            log.info("已停止")
        await cb.answer()

    # ---------- 群消息入口 ----------
    async def on_message(self, msg: Message):
        if msg.from_user and msg.from_user.id == self.bot.id:
            return
        if self.cfg.source_chats and msg.chat.id not in self.cfg.source_chats:
            return
        # 未开始或未选定目标：不处理
        if not (self.active and self.target):
            return

        # 相册：等待同组其它消息到齐后再一起处理
        if msg.media_group_id:
            group = self._groups.setdefault(
                msg.media_group_id, {"items": [], "task": None}
            )
            group["items"].append(msg)
            if group["task"]:
                group["task"].cancel()
            group["task"] = asyncio.create_task(self._flush_group(msg.media_group_id))
            return

        await self._handle(msg)

    async def _flush_group(self, gid: str):
        await asyncio.sleep(GROUP_FLUSH_DELAY)
        group = self._groups.pop(gid, None)
        if not group:
            return
        for msg in group["items"]:
            await self._handle(msg)

    # ---------- 分发 ----------
    async def _handle(self, msg: Message):
        try:
            if self.target == TARGET_PRIVATE:
                await self._forward(msg)
            else:
                await self._to_cloud(msg)
        except Exception as exc:
            log.exception("处理失败 msg=%s", msg.message_id)
            await self._notify(msg, f"⚠️ 处理失败：{exc}")
        finally:
            await self._delete_source(msg)

    async def _forward(self, msg: Message):
        await self.bot.forward_message(self.cfg.private_chat_id, msg.chat.id, msg.message_id)

    async def _to_cloud(self, msg: Message):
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
        content = (msg.text or msg.caption or "").strip()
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
        # 删除已转发的源消息：机器人是管理员时可删任何人发的消息，没有权限则忽略
        try:
            await self.bot.delete_message(msg.chat.id, msg.message_id)
        except Exception:
            pass
