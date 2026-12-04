"""加群申请引用回复的 handler 优先级回归测试。

AstrBot 把「引用 bot 消息」视为唤醒指令；人际关系类插件注册的 /同意
（priority=1、block=True）会先命中并 stop_event，导致本插件的引用回复
逻辑收不到消息，管理员只会看到对方报「待处理列表为空」。这里钉住：
1. 引用回复 handler 必须以 priority=2 注册，抢在对方同名指令之前；
2. 命中本插件待处理记录时必须 stop_event，阻断对方继续处理；
3. 未命中（被引用消息不属于本插件）时不能阻断其它插件。
"""

import importlib.util
import logging
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _load_plugin():
    def passthrough(*args, **kwargs):
        def decorator(func):
            func.handler_kwargs = kwargs
            return func

        return decorator

    def command(name, description, *, alias=()):
        def register(func):
            func.command_names = {name, *alias}
            func.command_metadata = (name, description, set(alias))
            return func

        return register

    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test_join_reply_priority")
    api.AstrBotConfig = dict
    event_api = ModuleType("astrbot.api.event")
    event_api.AstrMessageEvent = object
    event_api.filter = SimpleNamespace(
        command=command,
        event_message_type=passthrough,
        after_message_sent=passthrough,
        EventMessageType=SimpleNamespace(GROUP_MESSAGE=1, ALL=2),
    )
    star = ModuleType("astrbot.api.star")
    star.Star, star.Context, star.register = object, object, passthrough
    components = ModuleType("astrbot.api.message_components")
    components.At = components.AtAll = components.Plain = object
    astrbot = ModuleType("astrbot")
    astrbot.api = api
    with patch.dict(sys.modules, {
        "astrbot": astrbot,
        "astrbot.api": api,
        "astrbot.api.event": event_api,
        "astrbot.api.star": star,
        "astrbot.api.message_components": components,
    }):
        spec = importlib.util.spec_from_file_location(
            "_join_reply_priority_test", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


class _Event:
    def __init__(self):
        self.raw_message = {
            "post_type": "message",
            "group_id": 100,
            "user_id": "1",
        }
        self.stopped = False

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return ("text", text)


class JoinReplyHandlerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_plugin()

    def _plugin(self, service):
        plugin = self.module.GroupAdminPlugin.__new__(self.module.GroupAdminPlugin)
        plugin._mp = SimpleNamespace(
            _get_raw_message=lambda event: event.raw_message,
            _get_reply_id=lambda event: "mid-1",
        )
        plugin._join_review = service
        return plugin

    def test_handler_registered_with_higher_priority_than_relationship_plugin(self):
        # 人际关系插件的 /同意 为 priority=1，本 handler 必须更高
        kwargs = self.module.GroupAdminPlugin.on_join_request_reply.handler_kwargs
        self.assertEqual(kwargs.get("priority"), 2)

    async def test_handled_reply_stops_event_to_block_other_plugins(self):
        class _Service:
            async def _handle_group_request_reply(
                    self, event, raw, group_id, user_id, reply_id):
                yield event.plain_result("已同意 777 的加群申请")

        event = _Event()
        plugin = self._plugin(_Service())
        results = [r async for r in plugin.on_join_request_reply(event)]
        self.assertEqual(results, [("text", "已同意 777 的加群申请")])
        self.assertTrue(event.stopped)

    async def test_unmatched_reply_does_not_stop_event(self):
        class _Service:
            async def _handle_group_request_reply(
                    self, event, raw, group_id, user_id, reply_id):
                return
                yield  # pragma: no cover - 保持异步生成器语义

        event = _Event()
        plugin = self._plugin(_Service())
        results = [r async for r in plugin.on_join_request_reply(event)]
        self.assertEqual(results, [])
        self.assertFalse(event.stopped)


if __name__ == "__main__":
    unittest.main()
