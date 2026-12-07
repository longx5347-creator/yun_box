import asyncio
import datetime
import hashlib
import io
import logging
import re

from aiogram import Bot, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.types import KeyboardButton, Message, ReplyKeyboardMarkup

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
    """流程：
    私聊点「启动」-> 放开群组/频道接收「开始」命令
    群组/频道发「开始」-> 进入选择目标状态
    群组/频道（或私聊）发 私密/sm 或 云盘/yun -> 选定目的地
    之后 文件/文档/链接 等全部自动转存，并删除源消息
    私聊点「停止」-> 全部强制停止；私聊具备与群组/频道相同的控制命令。
    """

    def __init__(self, bot: Bot, cfg: Config, r2: R2, store: Store):
        self.bot = bot
        self.cfg = cfg
        self.r2 = r2
        self.store = store
        self.media_limit = LOCAL_LIMIT if cfg.bot_api_base else OFFICIAL_LIMIT
        self._groups: dict[str, dict] = {}

        # 总电源默认关闭，需在私聊点「启动」才开始工作
        self.power = False         # 私聊「启动/停止」控制，权限最高
        self.armed = False         # 收到「开始」后进入选择目标状态
        self.target = None         # TARGET_PRIVATE / TARGET_CLOUD / None

        self.router = Router()
        self.router.message.register(self.on_message)

    # ---------- 私聊面板（贴在最下面打字处的常驻键盘） ----------
    @staticmethod
    def _panel() -> ReplyKeyboardMarkup:
        return ReplyKeyboardMarkup(
            keyboard=[[
                KeyboardButton(text="启动"),
                KeyboardButton(text="停止"),
            ]],
            resize_keyboard=True,
            is_persistent=True,
        )

    async def push_panel(self):
        """启动时直接把键盘贴到所有者私聊的最下面，无需再发 /start。"""
        if not self.cfg.owner_id:
            return
        try:
            await self.bot.send_message(self.cfg.owner_id, "\u2063", reply_markup=self._panel())
        except Exception as exc:
            log.warning("推送面板失败: %s", exc)

    def _is_owner(self, user) -> bool:
        if not self.cfg.owner_id:
            return True
        return bool(user) and user.id == self.cfg.owner_id

    async def _is_group_admin(self, chat_id: int, user_id: int) -> bool:
        try:
            member = await self.bot.get_chat_member(chat_id, user_id)
        except Exception as exc:
            log.warning("查询管理员身份失败 chat=%s user=%s: %s", chat_id, user_id, exc)
            return False
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)

    # ---------- 统一入口 ----------
    async def on_message(self, msg: Message):
        if msg.from_user and msg.from_user.id == self.bot.id:
            return
        is_private = msg.chat.type == ChatType.PRIVATE

        if is_private:
            # 私聊只服务所有者
            if not self._is_owner(msg.from_user):
                return
        elif self.cfg.source_chats and msg.chat.id not in self.cfg.source_chats:
            return

        text = (msg.text or "").strip()
        low = text.lower()

        # 私聊专有：电源按钮 / id
        if is_private and await self._private_control(msg, text, low):
            return
        # 控制命令（私聊与群组/频道通用，仅所有者有效）
        if await self._control(msg, text, low):
            return

        # 未启动 / 未选目标：不转存
        if not (self.power and self.target):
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

    async def _private_control(self, msg: Message, text: str, low: str) -> bool:
        cmd = low.split()[0].split("@")[0] if low else ""
        if cmd == "/id":
            who = msg.from_user.id if msg.from_user else 0
            await msg.answer(f"你的 Telegram id：<code>{who}</code>", parse_mode="HTML")
            return True
        if cmd in ("/start", "/help"):
            # 仅作兜底：重贴一次键盘，避免被当成内容转存
            await msg.answer("\u2063", reply_markup=self._panel())
            return True
        if text == "启动":
            self.power = True
            self.armed = False
            self.target = None
            log.info("私聊：已启动，可接收「开始」命令")
            return True
        if text == "停止":
            self.power = False
            self.armed = False
            self.target = None
            log.info("私聊：已停止，全部活动强制停止")
            return True
        return False

    async def _control(self, msg: Message, text: str, low: str) -> bool:
        is_start = text in ("开始", "/开始")
        is_private_target = low in ("私密", "sm")
        is_cloud_target = low in ("云盘", "yun")
        if not (is_start or is_private_target or is_cloud_target):
            return False

        # 权限：私聊仅所有者；群组/频道里管理员（含创建者）或所有者均可
        allowed = self._is_owner(msg.from_user)
        if not allowed and msg.chat.type != ChatType.PRIVATE and msg.from_user:
            allowed = await self._is_group_admin(msg.chat.id, msg.from_user.id)
        if not allowed:
            return False

        who = msg.from_user.id if msg.from_user else None
        if is_start:
            if self.power:
                self.armed = True
                self.target = None
                log.info("收到「开始」命令 chat=%s user=%s，进入选择目标状态", msg.chat.id, who)
            return True
        if is_private_target:
            if self.power and self.armed:
                self.target = TARGET_PRIVATE
                self.armed = False
                log.info("已选择目的地：私密频道 chat=%s user=%s", msg.chat.id, who)
            return True
        if is_cloud_target:
            if self.power and self.armed:
                self.target = TARGET_CLOUD
                self.armed = False
                log.info("已选择目的地：云盘 chat=%s user=%s", msg.chat.id, who)
            return True
        return False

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
            # 转存失败时保留源消息，避免内容丢失
            return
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
