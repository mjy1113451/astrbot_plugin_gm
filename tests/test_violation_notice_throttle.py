"""违规提示节流回归测试。

工单现象：用户刷屏时 bot 连发多条完全相同的
「检测到刷屏行为，已撤回并禁言 600 秒。」，提示本身反过来刷屏。

修复：同一群同一用户在一个冷却窗口（violation_notify_cooldown，默认 60 秒，
可按群覆盖，0 = 不节流）内只发一条违规提示；撤回/禁言/计数照常逐条执行，
不同用户、不同群互不影响。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from test_config_store import _Config, make_store  # noqa: E402  先注入 astrbot 桩
from cop.moderation import ModerationService  # noqa: E402
from cop.runtime import RuntimeState  # noqa: E402


class _FakeApi:
    def __init__(self, recall=True, mute=True):
        self.recall_ok = recall
        self.mute_ok = mute
        self.recalls = []
        self.mutes = []
        self.sent = []

    async def _recall_message(self, event, message_id):
        self.recalls.append(str(message_id))
        return self.recall_ok

    async def _mute_member(self, event, group_id, user_id, duration):
        self.mutes.append((str(group_id), str(user_id), duration))
        return self.mute_ok

    async def _send(self, event, text):
        self.sent.append(text)
        return True


class _FakeStats:
    def __init__(self):
        self.violations = []
        self.mute_records = []

    async def _record_mute_and_maybe_kick(self, event, group_id, user_id, source):
        self.mute_records.append((str(group_id), str(user_id), source))

    def _record_violation(self, group_id, user_id, kind):
        self.violations.append((str(group_id), str(user_id), kind))


class _FakeParser:
    def _build_text(self, text):
        return text


class ViolationNoticeThrottleTests(unittest.IsolatedAsyncioTestCase):
    def _build(self, **overrides):
        conf = {
            "notify_on_violation": True,
            "violation_notify_cooldown": 60,
            "spam_ban_duration": 600,
        }
        conf.update(overrides)
        store = make_store(self, _Config(**conf))
        runtime = RuntimeState(stats={}, reports={}, max_history=5)
        api = _FakeApi()
        stats = _FakeStats()
        svc = ModerationService(
            config_store=store,
            onebot_api=api,
            stats=stats,
            permissions=None,
            message_parse=_FakeParser(),
            runtime=runtime,
            text_moderation=None,
            image_moderation=None,
            voice_moderation=None,
        )
        return svc, api, stats, store

    async def _violate(self, svc, now, kind="spam", group_id="100",
                       user_id="200", message_id="1"):
        with patch("cop.moderation.service.time.time", return_value=now):
            return await svc._handle_violation(
                None, kind, group_id, user_id, message_id)

    async def test_burst_sends_notice_only_once(self):
        svc, api, stats, _store = self._build()
        for i in range(3):
            self.assertTrue(await self._violate(svc, 1000.0 + i, message_id=str(i)))
        self.assertEqual(len(api.sent), 1)
        self.assertIn("检测到刷屏行为", api.sent[0])
        self.assertIn("600 秒", api.sent[0])
        # 处置本身照常逐条执行
        self.assertEqual(len(api.recalls), 3)
        self.assertEqual(len(api.mutes), 3)
        self.assertEqual(len(stats.violations), 3)

    async def test_notice_allowed_again_after_cooldown(self):
        svc, api, _stats, _store = self._build()
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1059.9)
        self.assertEqual(len(api.sent), 1)
        await self._violate(svc, 1060.0)
        self.assertEqual(len(api.sent), 2)
        self.assertEqual(api.sent[0], api.sent[1])

    async def test_different_users_are_independent(self):
        svc, api, _stats, _store = self._build()
        await self._violate(svc, 1000.0, user_id="200")
        await self._violate(svc, 1001.0, user_id="200")
        await self._violate(svc, 1002.0, user_id="201")
        self.assertEqual(len(api.sent), 2)
        self.assertEqual([m[1] for m in api.mutes], ["200", "200", "201"])

    async def test_different_groups_are_independent(self):
        svc, api, _stats, _store = self._build()
        await self._violate(svc, 1000.0, group_id="100")
        await self._violate(svc, 1000.5, group_id="101")
        self.assertEqual(len(api.sent), 2)

    async def test_cooldown_zero_disables_throttle(self):
        svc, api, _stats, _store = self._build(violation_notify_cooldown=0)
        for _ in range(3):
            await self._violate(svc, 1000.0)
        self.assertEqual(len(api.sent), 3)

    async def test_notify_disabled_sends_nothing(self):
        svc, api, stats, _store = self._build(notify_on_violation=False)
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1001.0)
        self.assertEqual(api.sent, [])
        self.assertEqual(len(api.mutes), 2)
        self.assertEqual(len(stats.violations), 2)

    async def test_invalid_cooldown_falls_back_to_default(self):
        svc, api, _stats, _store = self._build(violation_notify_cooldown="abc")
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1001.0)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(svc._violation_notify_cooldown("100"), 60)

    async def test_negative_cooldown_means_no_throttle(self):
        svc, api, _stats, _store = self._build(violation_notify_cooldown=-5)
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1001.0)
        self.assertEqual(len(api.sent), 2)

    async def test_runtime_group_override_is_honored(self):
        svc, api, _stats, store = self._build()
        store.set_group_override("100", "violation_notify_cooldown", 0)
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1001.0)
        self.assertEqual(len(api.sent), 2)
        # 其它群仍按全局默认节流
        await self._violate(svc, 1002.0, group_id="101")
        await self._violate(svc, 1003.0, group_id="101")
        self.assertEqual(len(api.sent), 3)

    async def test_suppressed_notice_still_reports_enforcement_result(self):
        svc, api, _stats, _store = self._build()
        await self._violate(svc, 1000.0)
        self.assertTrue(await self._violate(svc, 1001.0))
        self.assertEqual(len(api.recalls), 2)

    async def test_notice_cooldown_shared_across_violation_kinds(self):
        svc, api, _stats, _store = self._build()
        await self._violate(svc, 1000.0, kind="spam")
        await self._violate(svc, 1001.0, kind="profanity")
        self.assertEqual(len(api.sent), 1)
        await self._violate(svc, 1061.0, kind="profanity")
        self.assertEqual(len(api.sent), 2)
        self.assertIn("检测到骂人行为", api.sent[1])

    async def test_notice_sent_once_even_when_mute_fails(self):
        svc, api, stats, _store = self._build()
        api.mute_ok = False
        await self._violate(svc, 1000.0)
        await self._violate(svc, 1000.5)
        await self._violate(svc, 1001.0)
        self.assertEqual(len(api.sent), 1)
        self.assertEqual(len(api.recalls), 3)
        self.assertEqual(len(stats.violations), 3)


if __name__ == "__main__":
    unittest.main()
