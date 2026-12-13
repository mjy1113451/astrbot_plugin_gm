"""文字刷屏检测回归测试。

覆盖两类「达到阈值却完全没反应」的原因：
1. 群消息监听优先级过低，文本消息先被其它插件 stop_event（表情包/图片消息
   不受影响，表现为「文字刷屏没反应、重复表情包却会撤回」）；
2. 刷屏阈值/开关来自按群覆盖模板或字符串配置，解析后未真正生效。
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
from test_join_reply_priority import _load_plugin  # noqa: E402
from cop.moderation import ModerationService, TextModeration  # noqa: E402
from cop.runtime import RuntimeState  # noqa: E402


class SpamThresholdTests(unittest.IsolatedAsyncioTestCase):
    def _text_moderation(self, **overrides):
        conf = {"spam_threshold": 3, "spam_time_window": 10}
        conf.update(overrides)
        store = make_store(self, _Config(**conf))
        runtime = RuntimeState(stats={}, reports={}, max_history=5)
        return TextModeration(config_store=store, runtime=runtime)

    async def test_triggers_at_configured_threshold(self):
        text = self._text_moderation()
        results = [
            await text._check_spam("100", "200", True, False)
            for _ in range(3)
        ]
        self.assertEqual(results, [False, False, True])

    async def test_string_false_disables_spam_check(self):
        text = self._text_moderation(spam_check_enabled="false")
        results = [
            await text._check_spam("100", "200", True, False)
            for _ in range(3)
        ]
        self.assertEqual(results, [False, False, False])

    async def test_per_group_threshold_override_is_applied(self):
        text = self._text_moderation(
            spam_threshold=5,
            spam_threshold_group_overrides=[
                {"__template_key": "group", "group_id": "100", "value": 2},
            ],
        )
        self.assertFalse(await text._check_spam("100", "200", True, False))
        self.assertTrue(await text._check_spam("100", "200", True, False))


class GroupMessagePriorityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_plugin()

    def test_group_message_runs_before_other_text_listeners(self):
        kwargs = self.module.GroupAdminPlugin.on_group_message.handler_kwargs
        # 哨兵优先级：必须高于常见响应类插件（0/1/2/10/100），否则群消息被
        # stop_event 后本插件完全收不到，表现为「有的群文字刷屏没反应」。
        self.assertEqual(kwargs.get("priority"), self.module._GROUP_MESSAGE_PRIORITY)
        self.assertGreaterEqual(kwargs.get("priority"), 1000)
        # 必须高于引用回复 handler（priority=2），否则文本会被聊天类插件先消费
        self.assertGreater(
            kwargs.get("priority"),
            self.module.GroupAdminPlugin.on_join_request_reply.handler_kwargs.get("priority"),
        )


class SkipReasonLoggingTests(unittest.IsolatedAsyncioTestCase):
    """「有的群完全没反应」的可观测性：跳检原因与链路自检都要有日志。"""

    def _service(self, **overrides):
        conf = {"spam_threshold": 5, "spam_time_window": 10, "admin_bypass": True}
        conf.update(overrides)
        store = make_store(self, _Config(**conf))
        runtime = RuntimeState(stats={}, reports={}, max_history=5)
        return ModerationService(
            config_store=store,
            onebot_api=None,
            stats=None,
            permissions=None,
            message_parse=None,
            runtime=runtime,
            text_moderation=TextModeration(config_store=store, runtime=runtime),
            image_moderation=None,
            voice_moderation=None,
        )

    async def test_disabled_scope_logs_skip_reason_once_per_interval(self):
        svc = self._service(enabled_groups=["999"])
        raw = {"sender": {"role": "member"}}
        with patch("cop.moderation.service.logger") as log:
            self.assertFalse(await svc._moderation_dispatch(None, raw, "100", "200"))
            self.assertFalse(await svc._moderation_dispatch(None, raw, "100", "200"))
        self.assertEqual(log.info.call_count, 1)
        self.assertIn("未启用违规检测", log.info.call_args[0][0])

    async def test_admin_bypass_logs_skip_reason(self):
        svc = self._service()
        raw = {"sender": {"role": "admin"}}
        with patch("cop.moderation.service.logger") as log:
            self.assertFalse(await svc._moderation_dispatch(None, raw, "100", "200"))
        reasons = [c[0][0] for c in log.info.call_args_list]
        self.assertTrue(any("管理员豁免" in r for r in reasons), reasons)

    def test_group_pipeline_log_is_throttled_and_shows_effective_config(self):
        svc = self._service()
        with patch("cop.moderation.service.logger") as log:
            svc._log_group_pipeline("100")
            svc._log_group_pipeline("100")
        self.assertEqual(log.info.call_count, 1)
        message = log.info.call_args[0][0]
        self.assertIn("检测链路生效", message)
        self.assertIn("5 条/10 秒", message)


if __name__ == "__main__":
    unittest.main()
