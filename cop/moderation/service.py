"""L3b 群违规检测核心业务域：总开关/豁免/时长/违规处置/检测总入口。

迁出自 main.py 的以下方法（逐字保留逻辑等价）：
    _is_group_monitoring_enabled / _is_user_whitelisted
    _moderation_admin_bypass / _moderation_ban_duration
    _handle_violation / _moderation_dispatch

依赖（构造注入，L3b 只依赖 L0/L1/L2，不 import 同层）：
- ConfigStore（L1）：config / get_group_setting / get_group_scope
- OneBotApi（L2）：_recall_message / _mute_member / _send
- StatsService（L3a）：_record_mute_and_maybe_kick / _record_violation
- PermissionService（L2）：保留注入（对齐分层约定 / 后续复用）
- MessageParser（L2）：_extract_text / _build_text / _extract_audio_urls
- RuntimeState（L2）：保留注入（对齐分层约定）
- TextModeration / ImageModeration / VoiceModeration（L3b 同层子模块，实例注入）

循环依赖说明：moderation 单向依赖 stats（_handle_violation → stats._record_mute_and_maybe_kick），
stats 不反向依赖 moderation，保证无环。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from astrbot.api import logger

from ..text_utils import normalize_group_role

if TYPE_CHECKING:
    from ..config_store import ConfigStore
    from ..message_parse import MessageParser
    from ..onebot_api import OneBotApi
    from ..permissions import PermissionService
    from ..runtime import RuntimeState
    from ..stats import StatsService
    from .image import ImageModeration
    from .text import TextModeration
    from .voice import VoiceModeration


class ModerationService:
    """群违规检测核心业务域服务。"""

    # 跳检原因/链路自检日志的节流间隔（秒）：多群高频消息下避免刷屏，
    # 同一群同一原因在间隔内只输出一次。
    _LOG_INTERVAL = 1800

    # 群成员角色校验结果的缓存时长（秒）。刷屏往往集中在几十秒内，
    # 逐条调用 get_group_member_info 会打满协议端；确认过的角色按此 TTL 复用。
    _ROLE_CACHE_TTL = 300

    # 角色缓存上限：超出后整体清空（多群长期运行不至于无限增长）。
    _ROLE_CACHE_MAX = 4096

    # 违规提示节流：同一群同一用户两次群内提示的最小间隔（秒）。
    # 可按群用 violation_notify_cooldown 覆盖；<=0 表示每次都提示。
    _NOTIFY_COOLDOWN_DEFAULT = 60
    # 节流记录上限：超出后按冷却窗口清理过期项。
    _NOTIFY_CACHE_MAX = 4096

    def __init__(
        self,
        *,
        config_store: "ConfigStore",
        onebot_api: "OneBotApi",
        stats: "StatsService",
        permissions: "PermissionService",
        message_parse: "MessageParser",
        runtime: "RuntimeState",
        text_moderation: "TextModeration",
        image_moderation: "ImageModeration",
        voice_moderation: "VoiceModeration",
    ):
        self._store = config_store
        self.config = config_store.config
        self._api = onebot_api
        self._stats = stats
        self._perms = permissions
        self._mp = message_parse
        self._runtime = runtime
        self._text = text_moderation
        self._image = image_moderation
        self._voice = voice_moderation
        # 链路自检 / 跳检原因日志的上次输出时间戳
        self._pipeline_log_at: dict = {}
        self._skip_log_at: dict = {}
        # 群成员角色校验：{(group_id, user_id): (role, 校验时间戳)}
        self._role_cache: dict = {}
        # 角色不一致 / 无法校验的日志节流
        self._role_log_at: dict = {}
        # 违规提示节流：{(group_id, user_id): 上次发送提示的时间戳}
        self._notify_at: dict = {}

    # ===================== 链路自检日志（排障用） =====================

    def _log_group_pipeline(self, group_id: str) -> None:
        """每个群定期输出一次本群生效的检测配置。

        收到这行日志说明本群消息确实进入了检测链路；收不到说明消息在中途被
        其它插件 `event.stop_event()` 消费（监听优先级不足），与本插件配置无关。
        """
        now = time.time()
        gid = str(group_id)
        if now - self._pipeline_log_at.get(gid, 0) < self._LOG_INTERVAL:
            return
        self._pipeline_log_at[gid] = now
        logger.info(
            f"[违规检测] 群 {gid} 检测链路生效："
            f"违规检测={'开' if self._is_group_monitoring_enabled(gid) else '关'}，"
            f"刷屏={'开' if self._spam_enabled(gid) else '关'}"
            f"（{self._spam_threshold(gid)} 条/{self._spam_window(gid)} 秒），"
            f"刷屏禁言={self._moderation_ban_duration(gid, 'spam')} 秒，"
            f"管理员豁免={'开' if self._admin_bypass_enabled(gid) else '关'}"
        )

    def _log_skip(self, group_id: str, reason: str) -> None:
        """按群+原因节流输出跳检原因，直接回答「为什么这个群没有任何反应」。"""
        now = time.time()
        key = (str(group_id), reason)
        if now - self._skip_log_at.get(key, 0) < self._LOG_INTERVAL:
            return
        self._skip_log_at[key] = now
        logger.info(f"[违规检测] 群 {group_id} 跳过检测：{reason}")

    def _spam_enabled(self, group_id: str) -> bool:
        """刷屏检测开关（容错字符串/数字写法）。"""
        return self._text._config_flag(
            self._store.get_group_setting(group_id, "spam_check_enabled", True))

    def _spam_threshold(self, group_id: str) -> int:
        """刷屏阈值（消息数），非法值回退默认 5。"""
        try:
            return int(self._store.get_group_setting(group_id, "spam_threshold", 5) or 5)
        except (TypeError, ValueError):
            return 5

    def _spam_window(self, group_id: str) -> int:
        """刷屏时间窗口（秒），非法值回退默认 10。"""
        try:
            return int(self._store.get_group_setting(group_id, "spam_time_window", 10) or 10)
        except (TypeError, ValueError):
            return 10

    def _admin_bypass_enabled(self, group_id: str) -> bool:
        """管理员豁免开关（容错字符串/数字写法）。"""
        return self._text._config_flag(
            self._store.get_group_setting(group_id, "admin_bypass", True))

    # ===================== 群违规检测开关 / 豁免 =====================

    def _is_group_monitoring_enabled(self, group_id: str) -> bool:
        """群是否启用违规检测；旧运行时只接受布尔覆盖。"""
        enabled = self._store.get_group_scope(group_id, "enabled_groups", allow_runtime_list=False)
        if isinstance(enabled, bool):
            return enabled
        if enabled:
            for x in enabled:
                sx = str(x).lower()
                if sx in ("*", "all"):
                    return True
                if str(x) == str(group_id):
                    return True
            return False
        legacy = self.config.get("violation_enabled_groups", []) or []
        if legacy:
            return str(group_id) in [str(x) for x in legacy]
        return True

    def _is_user_whitelisted(self, group_id: str, user_id: str) -> bool:
        whitelist = self._store.get_group_setting(group_id, "whitelist_users", []) or []
        return str(user_id) in [str(x) for x in whitelist]

    def _log_role_event(self, group_id: str, key: str, message: str,
                        level: str = "info") -> None:
        """角色校验相关日志按「群 + 原因」节流，避免每群每成员都打一行。"""
        now = time.time()
        cache_key = (str(group_id), key)
        if now - self._role_log_at.get(cache_key, 0) < self._LOG_INTERVAL:
            return
        self._role_log_at[cache_key] = now
        getattr(logger, level)(message)

    async def _verified_group_role(self, event, group_id: str, user_id: str) -> str:
        """用群成员信息接口确认发送者在本群的真实角色；无法确认时返回空串。"""
        gid, uid = str(group_id or ""), str(user_id or "")
        if not gid or not uid:
            return ""
        now = time.time()
        cached = self._role_cache.get((gid, uid))
        if cached and now - cached[1] < self._ROLE_CACHE_TTL:
            return cached[0]
        if self._api is None:
            return ""
        try:
            role = await self._api._get_group_member_role(event, gid, uid)
        except Exception as e:
            logger.warning(f"[违规检测] 查询群 {gid} 成员 {uid} 角色异常：{e}")
            return ""
        if role:
            if len(self._role_cache) >= self._ROLE_CACHE_MAX:
                self._role_cache.clear()
            self._role_cache[(gid, uid)] = (role, now)
        return role or ""

    async def _moderation_admin_bypass(self, event, group_id: str, raw: dict) -> bool:
        """管理员/群主豁免：以群成员信息接口的实时角色为权威。

        旧实现直接读消息事件里的 `sender.role`，而该字段由协议端填写。部分
        实现/中间层会把它写错（把 bot 自身角色、成员资料缓存或上一条事件的
        role 带过来），普通群员被判成 admin/owner 后整条检测链被静默跳过 ——
        日志还写着「命中管理员豁免」，看起来像在处理，实际什么都没做。

        现在只在消息声称自己是 admin/owner 时才向 get_group_member_info 复核：
        - 接口确认 admin/owner → 照旧豁免；
        - 接口确认 member → 不豁免，按普通成员检测（本次修复的行为变更）；
        - 接口无通路/查询失败 → 保持旧行为豁免，避免误罚管理员，并落 warning。
        普通群员（消息 role=member）不会产生任何额外接口调用。
        """
        if not self._admin_bypass_enabled(group_id):
            return False
        sender = raw.get("sender") if isinstance(raw, dict) else None
        claimed = normalize_group_role(sender.get("role")) \
            if isinstance(sender, dict) else ""
        if claimed not in {"admin", "owner"}:
            return False
        user_id = str(raw.get("user_id") or "")
        verified = await self._verified_group_role(event, group_id, user_id)
        if not verified:
            self._log_role_event(
                group_id, f"unverified:{user_id}",
                f"[违规检测] 群 {group_id} 用户 {user_id} 消息角色={claimed}，"
                f"但无法通过 get_group_member_info 复核（协议端不支持或查询失败），"
                f"本次仍按管理员豁免；若该用户其实是普通成员，请检查协议端成员信息接口",
                level="warning",
            )
            return True
        if verified != claimed:
            suffix = "（按普通成员检测，不再豁免）" if verified == "member" else ""
            self._log_role_event(
                group_id, f"mismatch:{user_id}",
                f"[违规检测] 群 {group_id} 用户 {user_id} 消息里的角色={claimed}，"
                f"成员信息接口返回={verified}，以接口结果为准{suffix}",
            )
        return verified in {"admin", "owner"}

    def _moderation_ban_duration(self, group_id: str, kind: str, severity: str = "") -> int:
        """按违规类型读取对应禁言时长（秒）。

        #243：AI 判骂人可给出严重程度（mild/medium/severe）。仅在开关
        `profanity_severity_enabled`（默认开）打开、且命中
        `profanity_ban_duration_severity` 分级表时按级别取时长；开关关闭、
        未给出严重度或表内没有该级别时，回退 `profanity_ban_duration`
        （开关关闭 = 完全按固定时长处理）。
        """
        key_map = {
            "image": "ban_duration",
            "spam": "spam_ban_duration",
            "profanity": "profanity_ban_duration",
            "ad": "ad_ban_duration",
            "link": "link_ban_duration",
            "group_promotion": "group_promotion_ban_duration",
            "unsafe_site": "link_safety_ban_duration",
        }
        key = key_map.get(kind, "ban_duration")
        default_map = {
            "image": 600, "spam": 600, "profanity": 600,
            "ad": 600, "link": 600, "group_promotion": 600,
            "banned_image": 600, "unsafe_site": 600,
        }
        if severity and key == "profanity_ban_duration" \
                and self._store.get_group_setting(group_id, "profanity_severity_enabled", True):
            table = self._store.get_group_setting(group_id, "profanity_ban_duration_severity", None)
            if isinstance(table, dict):
                raw_v = table.get(severity)
                try:
                    if raw_v is not None:
                        return max(1, int(raw_v))
                except (TypeError, ValueError):
                    pass
        try:
            v = int(self._store.get_group_setting(group_id, key, default_map.get(kind, 600)) or 600)
        except (TypeError, ValueError):
            v = default_map.get(kind, 600)
        return max(1, v)

    # ===================== 违规处置 / 检测总入口 =====================

    async def _handle_violation(
        self,
        event,
        kind: str,
        group_id: str,
        user_id: str,
        message_id: str,
        reason: str = "",
        severity: str = "",
    ) -> bool:
        """处理一条违规：撤回 + 按配置时长禁言 + 计数 + 通知。"""
        ok_any = False
        recalled = False
        # 1. 撤回
        if message_id:
            recalled = await self._api._recall_message(event, str(message_id))
            ok_any = recalled
        # 2. 禁言
        duration = self._moderation_ban_duration(group_id, kind, severity)
        muted = await self._api._mute_member(event, group_id, user_id, duration)
        if muted:
            ok_any = True
            # 复用现有的 mute_kick_threshold 计数
            await self._stats._record_mute_and_maybe_kick(event, group_id, user_id, "moderation")
        else:
            logger.warning(
                f"[违规检测] 群 {group_id} 用户 {user_id} 禁言失败"
                f"（类型={kind}，时长={duration} 秒，撤回={'成功' if recalled else '失败'}），"
                f"请确认 bot 是否为群管理员且目标不是群主/管理员"
            )
        # 3. 计数
        self._stats._record_violation(group_id, user_id, kind)
        # 4. 通知：同一群同一用户在冷却期内只发一条，避免连发刷屏时 bot
        #    自己的「检测到…行为，已撤回并禁言 N 秒」提示反过来刷屏
        if self._store.get_group_setting(group_id, "notify_on_violation", True):
            if not self._claim_violation_notice(group_id, user_id):
                logger.debug(
                    f"[违规检测] 群 {group_id} 用户 {user_id} 违规提示冷却中，"
                    f"本次处置照常执行，不再重复发群内提示"
                )
            else:
                label_map = {
                    "image": "违规图片", "spam": "刷屏", "profanity": "骂人",
                    "ad": "广告", "link": "链接", "group_promotion": "群号推广",
                    "banned_image": "违禁图片", "unsafe_site": "不安全网站",
                }
                label = label_map.get(kind, "违规")
                note = f"检测到{label}行为"
                if reason:
                    note += f"（{reason}）"
                note += f"，已撤回并禁言 {duration} 秒。"
                await self._api._send(event, self._mp._build_text(note))
        return ok_any

    def _violation_notify_cooldown(self, group_id: str) -> int:
        """本群违规提示冷却秒数；非法值回退默认，负数按 0（不节流）处理。"""
        raw = self._store.get_group_setting(
            group_id, "violation_notify_cooldown", self._NOTIFY_COOLDOWN_DEFAULT)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = self._NOTIFY_COOLDOWN_DEFAULT
        return max(0, value)

    def _claim_violation_notice(self, group_id: str, user_id: str) -> bool:
        """判断本次是否可以发违规提示；可以则记下发送时间并返回 True。

        冷却按「群 + 用户」计：同一个人的连续违规（撤回/禁言失败、协议端
        积压消息、短时间内多种违规）只提示一次；不同用户互不影响。
        """
        cooldown = self._violation_notify_cooldown(group_id)
        if cooldown <= 0:
            return True
        now = time.time()
        key = (str(group_id), str(user_id))
        last = self._notify_at.get(key)
        if last is not None and now - last < cooldown:
            return False
        if len(self._notify_at) >= self._NOTIFY_CACHE_MAX:
            cutoff = now - cooldown
            self._notify_at = {k: t for k, t in self._notify_at.items() if t > cutoff}
            if len(self._notify_at) >= self._NOTIFY_CACHE_MAX:
                self._notify_at.clear()
        self._notify_at[key] = now
        return True

    async def _moderation_dispatch(self, event, raw, group_id: str, user_id: str) -> bool:
        """群消息违规检测总入口。"""
        if not self._is_group_monitoring_enabled(group_id):
            self._log_skip(group_id, "本群未启用违规检测（enabled_groups 范围或按群开关关闭）")
            return False
        if self._is_user_whitelisted(group_id, user_id):
            self._log_skip(group_id, f"用户 {user_id} 在违规检测白名单中")
            return False
        if await self._moderation_admin_bypass(event, group_id, raw):
            # #199：管理员/群主豁免为默认行为；记录日志便于排查"未撤回"工单
            self._log_skip(group_id, f"用户 {user_id} 是群主/管理员，命中管理员豁免")
            logger.debug(f"[违规检测] 群 {group_id} 用户 {user_id} 命中管理员豁免，跳过检测")
            return False
        msg_text = self._mp._extract_text(raw) if isinstance(raw, dict) else ""
        # 1) 刷屏（不依赖文本；#260 传入文本/媒体标志以支持「排除纯媒体」）
        seg_types = [s.get("type") for s in (raw.get("message") or []) if isinstance(s, dict)] \
            if isinstance(raw, dict) else []
        has_media = any(t in ("image", "face") for t in seg_types)
        if await self._text._check_spam(group_id, user_id, bool(msg_text), has_media):
            mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
            await self._handle_violation(event, "spam", group_id, user_id, mid)
            return True
        # 2) 文本类检测
        if msg_text:
            # #204：涉政关键词硬清单（全局配置），命中即撤回+按涉政时长禁言+固定提示
            pol_kw = self._text._check_political(msg_text)
            if pol_kw:
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                if mid:
                    await self._api._recall_message(event, mid)
                minutes = max(1, int(self.config.get("political_ban_duration", 600) or 600))
                await self._api._mute_member(event, group_id, user_id, minutes * 60)
                self._stats._record_violation(group_id, user_id, "political")
                await self._api._send(event, self._mp._build_text(
                    f"你因触碰涉政关键词(词语∶{pol_kw})被禁言{minutes}分钟"))
                return True
            profanity_violated, profanity_severity = await self._text._check_profanity(
                msg_text, event, group_id, user_id)
            if profanity_violated:
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                await self._handle_violation(event, "profanity", group_id, user_id, mid,
                                             severity=profanity_severity)
                return True
            if await self._text._check_ad(msg_text, event, group_id, user_id):
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                await self._handle_violation(event, "ad", group_id, user_id, mid)
                return True
            if await self._text._check_link(msg_text, event, group_id, user_id):
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                await self._handle_violation(event, "link", group_id, user_id, mid)
                return True
            if await self._text._check_group_promotion(msg_text, event, group_id, user_id):
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                await self._handle_violation(event, "group_promotion", group_id, user_id, mid)
                return True
            # #272：不安全网站检测（默认关，按群覆盖 /开关不安全网站检测）。
            # 置于文本类检测末位：先让刷屏/骂人/广告等本地判定生效，抓取兜底最后做。
            unsafe_hit, unsafe_reason = await self._text._check_link_safety(msg_text, group_id)
            if unsafe_hit:
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                logger.info(f"[群违规检测] 群 {group_id} 用户 {user_id} 命中不安全网站: {unsafe_reason}")
                await self._handle_violation(event, "unsafe_site", group_id, user_id, mid,
                                             unsafe_reason)
                return True
        # 3) 图片检测（#162 违禁图 MD5 比对先于 AI 鉴图）
        image_urls = self._image._collect_image_urls(raw)
        for url in image_urls:
            if await self._image._check_banned_image(url, group_id):
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                await self._handle_violation(event, "banned_image", group_id, user_id, mid, "图片命中违禁图")
                return True
            violated, reason = await self._image._check_image(url)
            if violated:
                mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                # #260：命中记录可诊断日志（含群号/用户/消息ID/原因），便于区分 AI 误判
                logger.info(f"[群违规检测] 群 {group_id} 用户 {user_id} 图片违规(消息 {mid}): {reason}")
                await self._handle_violation(event, "image", group_id, user_id, mid, reason)
                return True
            # #237：二维码内容识别（全局开关 qr_code_recall_enabled 默认关，
            # 按群覆盖指令 /开关二维码撤回）。普通二维码仅撤回、不禁言；
            # 拉群广告码按广告违规处置（ad 时长），黄赌毒码按违规图片处置
            # （image 时长），均撤回+禁言+计数。
            if self._store.get_group_setting(group_id, "qr_code_recall_enabled", False):
                qr_category, qr_reason = await self._image._check_qr_code(url)
                if qr_category in ("group_ad", "adult"):
                    mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                    kind = "ad" if qr_category == "group_ad" else "image"
                    if not qr_reason:
                        qr_reason = "二维码指向拉群广告" if qr_category == "group_ad" \
                            else "二维码涉及黄赌毒内容"
                    logger.info(f"[二维码检测] 群 {group_id} 用户 {user_id} 消息 {mid} "
                                f"命中二维码违规({qr_category}): {qr_reason}")
                    await self._handle_violation(event, kind, group_id, user_id, mid,
                                                 f"二维码内容违规({qr_reason})")
                    return True
                if qr_category == "plain":
                    mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                    if mid:
                        await self._api._recall_message(event, mid)
                    logger.info(f"[二维码检测] 群 {group_id} 用户 {user_id} 消息 {mid} 含二维码，已自动撤回")
                    await self._api._send(event, self._mp._build_text("检测到二维码图片，已自动撤回"))
                    return True
        # 4) 语音转文字检测（#128）
        if self._store.get_group_setting(group_id, "voice_check_enabled", False):
            audio_urls = self._mp._extract_audio_urls(raw.get("message") or []) if isinstance(raw, dict) else []
            for url in audio_urls:
                text = await self._voice._recognize_audio_url(event, url, group_id)
                if not text:
                    continue
                violated_kind = None
                profanity_hit, _severity = await self._text._check_profanity(text, event, group_id, user_id)
                if profanity_hit:
                    violated_kind = "profanity"
                elif await self._text._check_ad(text, event, group_id, user_id):
                    violated_kind = "ad"
                elif await self._text._check_link(text, event, group_id, user_id):
                    violated_kind = "link"
                elif await self._text._check_group_promotion(text, event, group_id, user_id):
                    violated_kind = "group_promotion"
                if violated_kind:
                    mid = str(raw.get("message_id", "")) if isinstance(raw, dict) else ""
                    await self._handle_violation(event, f"voice_{violated_kind}", group_id, user_id, mid,
                                                 f"语音内容: {text[:50]}")
                    return True
        return False


__all__ = ["ModerationService"]
