# -*- coding: utf-8 -*-
"""v4.3.9 体检修复回归测试（体检报告 2026-12-11）。"""
import time

from social import profile as relprofile
from social import private_turn


def test_profile_empty_and_fill():
    u = {}
    assert relprofile.gist_line(u) == ""
    now = time.mktime((2026, 12, 1, 10, 0, 0, 0, 0, -1))
    assert relprofile.record_incoming(u, "今天面试完啦", now, keep=True) is True
    p = relprofile.profile_of(u)
    assert p["started_at"] == now
    assert p["first_topic"].startswith("今天面试")
    assert p["turns"] == 1
    lines = relprofile.gist_line(u)
    assert "2026年12月1日" in lines and "今天面试" in lines


def test_profile_ignores_filler_and_caps_milestones():
    u = {}
    now = 1000.0
    relprofile.record_incoming(u, "在吗", now, keep=True)
    p = relprofile.profile_of(u)
    assert p["first_topic"] == "" and p["milestones"] == []
    for i in range(12):
        relprofile.record_incoming(u, f"第{i}件值得记的事", now + i, keep=True)
    p = relprofile.profile_of(u)
    assert len(p["milestones"]) == relprofile.MAX_MILESTONES
    assert p["milestones"][-1]["text"] == "第11件值得记的事"
    assert p["turns"] == 13


def test_profile_survives_broken_payload():
    u = {"_profile": {"started_at": "oops", "milestones": "bad", "turns": None}}
    p = relprofile.profile_of(u)
    assert p["started_at"] == 0.0 and p["milestones"] == [] and p["turns"] == 0
    assert relprofile.record_incoming(None, "x", 1.0) is False


def test_awaiting_reply_holds_then_relaxes_and_releases():
    now = 1_000_000.0
    user = {"thread_asked_at": now - 3600, "last_seen": now - 7200, "thread_asked_count": 1}
    assert private_turn.awaiting_reply(user, now) is True
    # 等满 24 小时就问一次：asks=1 → 1 < 1 不成立？—— 24h 时 steps=1，1<1 为假，放行
    assert private_turn.awaiting_reply(user, now + 25 * 3600) is False
    # 刚问过（asks 变成 2）后继续等：24h 这一档已经用过，要再等 12 小时
    user = {"thread_asked_at": now - 3600, "last_seen": now - 7200, "thread_asked_count": 2}
    # asks=2：要等到 24h+12h 那一档（37h 处）才再放过一次
    assert private_turn.awaiting_reply(user, now + 13 * 3600) is True
    assert private_turn.awaiting_reply(user, now + 37 * 3600) is False
    # 问满 3 次直接放行，不再永久静音（线上「永久静音」就是这里没有上限）
    user = {"thread_asked_at": now - 3600, "last_seen": now - 7200, "thread_asked_count": 3}
    assert private_turn.awaiting_reply(user, now + 3600) is False


def test_awaiting_reply_false_when_answered():
    now = 1_000_000.0
    assert private_turn.awaiting_reply({"thread_asked_at": now - 60, "last_seen": now}, now) is False
    assert private_turn.awaiting_reply({}, now) is False


def test_identity_merge_runs_every_startup(tmp_path):
    """开关置位之后再造一条拆开的记录：下一次启动仍要合（原来只合一次）。"""
    import json
    from social.state import SocialState
    path = str(tmp_path / "state.json")
    seed = {
        "version": 2,
        "bots": {"b": {"users": {
            "webchat!u!aaa": {"umo": "webchat!u!aaa", "message_count": 1, "last_seen": 10.0},
            "webchat!u!bbb": {"umo": "webchat!u!bbb", "message_count": 2, "last_seen": 20.0},
        }}},
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(seed, fh)
    st = SocialState(path)
    users = st.data["bots"]["b"]["users"]
    assert len(users) == 1
    assert st.data.get("_merged_identities_v1") is True
    st.data["bots"]["b"]["users"]["webchat!u!ccc"] = {"umo": "webchat!u!ccc", "message_count": 4}
    st.mark_dirty()
    st.save()
    st2 = SocialState(path)
    users = st2.data["bots"]["b"]["users"]
    assert len(users) == 1
    assert users[next(iter(users))].get("message_count") == 7
