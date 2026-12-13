"""管理员豁免的角色校验回归测试。

覆盖工单现象：普通群员的刷屏完全不处理，日志却写着
「用户 X 是群主/管理员，命中管理员豁免」。

根因：豁免判定只读消息事件里的 `sender.role`，而该字段由协议端填写。
普通群员被写成 admin/owner 时，整条检测链被静默跳过。修复后以
get_group_member_info 的实时角色为权威：

1. 消息声称 admin/owner + 接口返回 member  → 不豁免，按普通成员检测；
2. 消息声称 admin/owner + 接口返回 admin   → 豁免；
3. 消息 role=member                        → 不调用接口（零额外开销）；
4. 接口不可用/抛异常                        → 保持旧行为豁免并落 warning；
5. 接口返回 administrator 等别名            → 归一化为 admin。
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
from cop.moderation import ModerationService, TextModeration  # noqa: E402
from cop.runtime import RuntimeState  # noqa: E402
from cop.text_utils import normalize_group_role  # noqa: E402


class _FakeApi:
    """只实现 _get_group_member_role 的 OneBotApi 替身。"""

    def __init__(self, role="", exc=None):
        self.role = role
        self.exc = exc
        self.calls = []

    async def _get_group_member_role(self, event, group_id, user_id) -> str:
        self.calls.append((str(group_id), str(user_id)))
        if self.exc is not None:
            raise self.exc
        # 与 OneBotApi._get_group_member_role 一致：出参已归一化
        return normalize_group_role(self.role)


class _FakeParser:
    def _extract_text(self, raw):
        return "刷屏刷屏"

    def _build_text(self, text):
        return text


def _service(test, api=None, **overrides):
    conf = {"spam_threshold": 1, "spam_time_window": 10, "admin_bypass": True}
    conf.update(overrides)
    store = make_store(test, _Config(**conf))
    runtime = RuntimeState(stats={}, reports={}, max_history=5)
    svc = ModerationService(
        config_store=store,
        onebot_api=api,
        stats=None,
        permissions=None,
        message_parse=_FakeParser(),
        runtime=runtime,
        text_moderation=TextModeration(config_store=store, runtime=runtime),
        image_moderation=None,
        voice_moderation=None,
    )
    return svc, store


def _raw(role, user_id="200", group_id="100"):
    return {
        "post_type": "message",
        "group_id": group_id,
        "user_id": user_id,
        "message_id": "1",
        "sender": {"user_id": user_id, "role": role},
        "message": [{"type": "text", "data": {"text": "刷屏刷屏"}}],
    }


class NormalizeGroupRoleTests(unittest.TestCase):
    def test_standard_values(self):
        self.assertEqual(normalize_group_role("owner"), "owner")
        self.assertEqual(normalize_group_role("admin"), "admin")
        self.assertEqual(normalize_group_role("member"), "member")

    def test_aliases_and_case(self):
        self.assertEqual(normalize_group_role("Administrator"), "admin")
        self.assertEqual(normalize_group_role(" creator "), "owner")
        self.assertEqual(normalize_group_role("NORMAL"), "member")

    def test_integer_permissions(self):
        self.assertEqual(normalize_group_role(2), "owner")
        self.assertEqual(normalize_group_role(1), "admin")
        self.assertEqual(normalize_group_role(0), "member")

    def test_unknown_is_empty_not_member(self):
        self.assertEqual(normalize_group_role(""), "")
        self.assertEqual(normalize_group_role(None), "")
        self.assertEqual(normalize_group_role("乱码角色"), "")


class AdminBypassRoleVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_mislabeled_as_admin_is_still_moderated(self):
        """工单主场景：消息写 admin，接口说 member → 不再豁免。"""
        api = _FakeApi(role="member")
        svc, _store = _service(self, api=api)
        self.assertFalse(await svc._moderation_admin_bypass(None, "100", _raw("admin")))
        self.assertEqual(api.calls, [("100", "200")])

    async def test_confirmed_admin_is_exempt(self):
        api = _FakeApi(role="admin")
        svc, _store = _service(self, api=api)
        self.assertTrue(await svc._moderation_admin_bypass(None, "100", _raw("admin")))

    async def test_confirmed_owner_is_exempt(self):
        api = _FakeApi(role="owner")
        svc, _store = _service(self, api=api)
        self.assertTrue(await svc._moderation_admin_bypass(None, "100", _raw("owner")))

    async def test_alias_administrator_is_treated_as_admin(self):
        api = _FakeApi(role="administrator")
        svc, _store = _service(self, api=api)
        self.assertTrue(
            await svc._moderation_admin_bypass(None, "100", _raw("administrator")))

    async def test_plain_member_never_calls_the_api(self):
        api = _FakeApi(role="member")
        svc, _store = _service(self, api=api)
        self.assertFalse(await svc._moderation_admin_bypass(None, "100", _raw("member")))
        self.assertEqual(api.calls, [])

    async def test_unknown_role_keeps_legacy_bypass_with_warning(self):
        api = _FakeApi(role="")
        svc, _store = _service(self, api=api)
        with patch("cop.moderation.service.logger") as log:
            self.assertTrue(
                await svc._moderation_admin_bypass(None, "100", _raw("admin")))
        self.assertTrue(any("无法通过 get_group_member_info 复核" in c[0][0]
                            for c in log.warning.call_args_list))

    async def test_api_exception_keeps_legacy_bypass(self):
        api = _FakeApi(exc=RuntimeError("boom"))
        svc, _store = _service(self, api=api)
        self.assertTrue(await svc._moderation_admin_bypass(None, "100", _raw("admin")))

    async def test_no_api_configured_keeps_legacy_bypass(self):
        svc, _store = _service(self, api=None)
        self.assertTrue(await svc._moderation_admin_bypass(None, "100", _raw("admin")))

    async def test_verified_role_is_cached_for_repeated_messages(self):
        api = _FakeApi(role="member")
        svc, _store = _service(self, api=api)
        raw = _raw("admin")
        for _ in range(3):
            self.assertFalse(await svc._moderation_admin_bypass(None, "100", raw))
        self.assertEqual(len(api.calls), 1)

    async def test_cache_is_per_group_and_user(self):
        api = _FakeApi(role="member")
        svc, _store = _service(self, api=api)
        await svc._moderation_admin_bypass(None, "100", _raw("admin", user_id="200"))
        await svc._moderation_admin_bypass(None, "101", _raw("admin", user_id="200"))
        await svc._moderation_admin_bypass(None, "100", _raw("admin", user_id="201"))
        self.assertEqual(len(api.calls), 3)

    async def test_disabled_admin_bypass_never_calls_api(self):
        api = _FakeApi(role="admin")
        svc, store = _service(self, api=api, admin_bypass=False)
        store.set_group_override("100", "admin_bypass", False)
        self.assertFalse(await svc._moderation_admin_bypass(None, "100", _raw("admin")))
        self.assertEqual(api.calls, [])

    async def test_spam_still_handled_when_role_is_wrong(self):
        """端到端：消息写 admin、接口说 member，刷屏照样命中违规处置。"""
        api = _FakeApi(role="member")
        svc, _store = _service(self, api=api)
        hits = []

        async def fake_handle(event, kind, group_id, user_id, message_id,
                              reason="", severity=""):
            hits.append((kind, group_id, user_id))
            return True

        svc._handle_violation = fake_handle
        self.assertTrue(await svc._moderation_dispatch(None, _raw("admin"), "100", "200"))
        self.assertEqual(hits, [("spam", "100", "200")])

    async def test_spam_skipped_when_role_confirmed_admin(self):
        api = _FakeApi(role="admin")
        svc, _store = _service(self, api=api)
        hits = []

        async def fake_handle(event, kind, group_id, user_id, message_id,
                              reason="", severity=""):
            hits.append(kind)
            return True

        svc._handle_violation = fake_handle
        self.assertFalse(await svc._moderation_dispatch(None, _raw("admin"), "100", "200"))
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
