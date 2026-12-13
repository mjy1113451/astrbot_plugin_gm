"""文字刷屏检测回归测试。

覆盖两类「达到阈值却完全没反应」的原因：
1. 群消息监听优先级过低，文本消息先被其它插件 stop_event（表情包/图片消息
   不受影响，表现为「文字刷屏没反应、重复表情包却会撤回」）；
2. 刷屏阈值/开关来自按群覆盖模板或字符串配置，解析后未真正生效。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
for path in (ROOT, TESTS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from test_config_store import _Config, make_store  # noqa: E402  先注入 astrbot 桩
from test_join_reply_priority import _load_plugin  # noqa: E402
from cop.moderation import TextModeration  # noqa: E402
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
        self.assertEqual(kwargs.get("priority"), 10)
        # 必须高于引用回复 handler（priority=2），否则文本会被聊天类插件先消费
        self.assertGreater(
            kwargs.get("priority"),
            self.module.GroupAdminPlugin.on_join_request_reply.handler_kwargs.get("priority"),
        )


if __name__ == "__main__":
    unittest.main()
