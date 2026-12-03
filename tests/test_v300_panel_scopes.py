"""v3.0.0 面板与指令必须看到「同一个人的真实记录」，而不是旧版扁平表。

背景：v3.0.0 把私聊记录按「账号 + 精确平台实例 + UID + 人格」分层存放，
扁平 `bots[bid]["users"]` 只剩旧数据的兼容镜像。面板、人数统计、断点标记、
最近联系、角色人设这几处如果还裸读扁平表，用户在升级后会看到：

* `/自主社交状态` 说「候选用户 0」，可私聊明明一直在发生；
* 「最近一次主动联系」永远说「还没有主动联系过任何人」；
* 「话正断着」那一列永久空白；
* 每个角色的人设都变成「没有可用的会话来源，无法判定」。

这个文件钉住三件事：实例桶里的人算进面板；看面板**不会**新建记录（旧版
`state.user()` 会，查一个不存在的 ID 就多一个空壳候选）；同 UID 在两个账号下
分别计数，不合并成一个人。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PLUGIN_ROOT = _HERE.parent if (_HERE.parent / "_conf_schema.json").is_file() else _HERE.parent / "astrbot_plugin_autonomous_social"
def _install_stub() -> None:
    """astrbot 不在测试环境里：按仓库既有做法打最小桩，只补被 import 到的名字。"""
    if "astrbot" in sys.modules:
        return
    import logging
    import types

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("autonomous_social_panel_test")
    event = types.ModuleType("astrbot.api.event")
    event.MessageChain = object

    star = types.ModuleType("astrbot.api.star")

    class _Context:
        pass

    class _Star:
        def __init__(self, *a, **k):
            pass

    star.Context = _Context
    star.Star = _Star

    class _EventMessageType:
        ALL = "ALL"

    filter_mod = types.ModuleType("astrbot.api.event.filter")

    def _pass_decorator(*_a, **_k):
        def _wrap(func):
            return func

        return _wrap

    filter_mod.EventMessageType = _EventMessageType
    filter_mod.command = _pass_decorator
    filter_mod.event_message_type = _pass_decorator
    event.filter = filter_mod
    event.AstrMessageEvent = type("AstrMessageEvent", (), {})

    api.star = star
    api.event = event
    api.AstrBotConfig = dict
    astrbot.api = api
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.event.filter": filter_mod,
            "astrbot.api.star": star,
        }
    )


_install_stub()
sys.path.insert(0, str(PLUGIN_ROOT))

from social.config import SocialConfig  # noqa: E402
from social.engine import SocialEngine  # noqa: E402


def _engine() -> SocialEngine:
    tmp = tempfile.mkdtemp()
    return SocialEngine(
        context=None,
        config=SocialConfig(),
        state_path=os.path.join(tmp, "state.json"),
        data_dir=tmp,
    )


def _seed(engine: SocialEngine, bid: str, platform: str, uid: str, **fields) -> dict:
    """在精确实例作用域里建一条真记录（模拟私聊进来那一刻）。"""
    with engine.state.user_scope(bid, platform, uid=uid):
        u = engine.state.user(bid, uid)
    u.setdefault("umo", f"{platform}:FriendMessage:{bid}-{uid}")
    u.setdefault("last_seen", engine._time() - 1800)
    u.update(fields)
    return u


class PanelSeesInstanceBucketsTest(unittest.TestCase):
    """实例桶里的用户必须在面板上出现，且人数按真实记录算。"""

    def test_instance_bucket_user_is_counted_on_the_panel(self):
        eng = _engine()
        _seed(eng, "bot1", "aiocqhttp", "u1", name="小明")
        rows = eng._user_rows()
        self.assertIn(("bot1", "aiocqhttp", "u1"),
                      [(b, p, u) for b, p, u, _r in rows],
                      "面板看不到精确实例桶里的用户")
        text = eng._per_bot_status_text()
        self.assertIn("1 人", text, f"面板人数没算上实例桶：{text!r}")

    def test_same_uid_on_two_accounts_counts_twice(self):
        eng = _engine()
        _seed(eng, "bot1", "aiocqhttp", "u1")
        _seed(eng, "bot2", "aiocqhttp", "u1")
        scopes = [(b, p, u) for b, p, u, _r in eng._user_rows()]
        self.assertEqual(scopes.count(("bot1", "aiocqhttp", "u1")), 1)
        self.assertEqual(scopes.count(("bot2", "aiocqhttp", "u1")), 1)
        text = eng._per_bot_status_text()
        self.assertEqual(text.count("1 人"), 2,
                         "同一个 UID 在两个账号下应该各算一个人，不能合并")

    def test_urge_panel_reads_the_instance_record(self):
        eng = _engine()
        _seed(eng, "bot1", "aiocqhttp", "u1", urge=5.0, interest=0.8)
        text = eng.urge_panel_text()
        self.assertIn("u1", text, f"念头面板读不到实例桶里的记录：{text!r}")

    def test_last_contact_reads_the_instance_record(self):
        eng = _engine()
        now = eng._time()
        _seed(eng, "bot1", "aiocqhttp", "u1", last_sent=now - 600,
              conversation=[{"dir": "out", "text": "刚说过的话", "ts": now - 600}])
        text = eng.last_contact_text()
        self.assertIn("刚说过的话", text, f"最近联系读不到实例桶里的记录：{text!r}")


class PanelIsReadOnlyTest(unittest.TestCase):
    """看面板不能写账本：旧版 `_thread_mark` 走 `state.user()`，查谁建谁。"""

    def test_thread_mark_of_unknown_user_creates_nothing(self):
        eng = _engine()
        _seed(eng, "bot1", "aiocqhttp", "u1")
        self.assertEqual(eng._thread_mark("bot1", "ghost", eng._time()), "")
        self.assertIsNone(eng.state.find_user("bot1", "ghost"),
                          "看面板把一个不存在的用户写进了账本")
        self.assertEqual([u for _b, _p, u, _r in eng._user_rows()], ["u1"])

    def test_preview_reason_does_not_create_a_ghost_user(self):
        eng = _engine()
        text = eng._why_not_sending("bot1", "ghost", eng._time())
        self.assertIn("没有这个人", text)
        self.assertIsNone(eng.state.find_user("bot1", "ghost"))


if __name__ == "__main__":
    unittest.main()
