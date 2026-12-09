import asyncio
from types import SimpleNamespace

import pytest

from bot.channel import ChannelVault, channel_message_link, parse_channel_id
from bot.context import parse_admin_ids
from bot.store import Store, format_remaining


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path, clock) -> Store:
    return Store(tmp_path / "state.json", clock=clock)


def test_parse_admin_ids():
    assert parse_admin_ids("123456789, 5;x,") == {123456789, 5}
    assert parse_admin_ids("") == set()
    assert parse_admin_ids(None) == set()


def test_parse_channel_id_and_links():
    assert parse_channel_id("") is None
    assert parse_channel_id("-1001234567890") == -1001234567890
    assert parse_channel_id("1234567890") == -1001234567890
    assert parse_channel_id("mychan") == "@mychan"
    assert channel_message_link(-1001234567890, 7) == "https://t.me/c/1234567890/7"
    assert channel_message_link("@mychan", 7) == "https://t.me/mychan/7"


def test_vip_grant_extend_revoke(store, clock):
    assert not store.is_vip(1)
    store.grant_vip(1, 10)
    assert store.is_vip(1)
    store.grant_vip(1, 5)  # extends
    assert store.vip_remaining(1) == pytest.approx(15 * 86400)
    clock.now += 16 * 86400
    assert not store.is_vip(1)
    store.grant_vip(1, 2)
    store.grant_vip(1, -10)  # shortening below now → expired
    assert not store.is_vip(1)
    store.grant_vip(1, 3)
    store.revoke_vip(1)
    assert not store.is_vip(1)


def test_quota_limits_refund_and_rollover(store, clock):
    store.set_setting("free_daily_limit", 2)
    store.set_setting("vip_daily_limit", 4)
    assert store.consume_quota(1).allowed
    assert store.consume_quota(1).allowed
    blocked = store.consume_quota(1)
    assert not blocked.allowed and blocked.limit == 2
    store.refund_quota(1)
    assert store.quota_status(1).allowed
    store.consume_quota(1)
    assert not store.quota_status(1).allowed
    store.grant_vip(1, 1)
    assert store.quota_status(1).allowed  # VIP limit 4
    # unlimited
    store.set_setting("vip_daily_limit", -1)
    for _ in range(10):
        assert store.consume_quota(1).allowed
    # new day resets
    store.set_setting("vip_daily_limit", 4)
    store.get_user(1)["day"] = "1999-01-01"
    assert store.quota_status(1).used == 0


def test_refund_never_negative(store):
    store.touch_user(9)
    store.refund_quota(9)
    assert store.get_user(9)["used_today"] == 0


def test_ban(store):
    assert not store.is_banned(5)
    store.set_banned(5, True)
    assert store.is_banned(5)
    store.set_banned(5, False)
    assert not store.is_banned(5)


def test_codes_single_use(store):
    code = store.create_code(7)
    assert store.redeem_code(2, "bogus") is None
    assert store.redeem_code(2, code.lower()) == 7
    assert store.is_vip(2)
    assert store.redeem_code(3, code) is None  # already used
    with pytest.raises(ValueError):
        store.create_code(0)


def test_posts_expire_after_ttl(store, clock):
    pid = store.add_post(1, [10, 11])
    assert store.expired_post_ids() == []
    clock.now += 24 * 3600 + 1
    assert store.expired_post_ids() == [pid]
    assert store.pop_post(pid)["ids"] == [10, 11]
    assert store.pop_post(pid) is None
    assert store.summary()["deleted_posts"] == 1


def test_persistence_roundtrip_and_corruption(tmp_path, clock):
    path = tmp_path / "s.json"
    s1 = Store(path, clock=clock)
    s1.grant_vip(1, 3)
    s1.set_setting("free_daily_limit", 9)
    s2 = Store(path, clock=clock)
    assert s2.is_vip(1) and s2.setting("free_daily_limit") == 9
    path.write_text("{not json", encoding="utf-8")
    s3 = Store(path, clock=clock)  # must not crash
    assert s3.summary()["users"] == 0


def test_user_mode(store):
    assert store.user_mode(1) == "fast"
    store.set_user_mode(1, "slow")
    assert store.user_mode(1) == "slow"
    with pytest.raises(ValueError):
        store.set_user_mode(1, "weird")


def test_format_remaining():
    assert format_remaining(0) == "منقضی"
    assert "روز" in format_remaining(86400 * 3 + 7200)


class FakeBot:
    def __init__(self, fail_delete: bool = False) -> None:
        self.deleted: list[tuple] = []
        self.fail_delete = fail_delete

    async def delete_messages(self, chat, ids):
        if self.fail_delete:
            from aiogram.exceptions import TelegramBadRequest
            raise TelegramBadRequest(method=None, message="nope")
        self.deleted.append((chat, list(ids)))


class FakeUserbot:
    def __init__(self) -> None:
        self.sent: list[object] = []
        self.deleted: list[list[int]] = []

    async def get_input_entity(self, ch):
        return ch

    async def send_message(self, entity, msg):
        self.sent.append(msg)
        return SimpleNamespace(id=100 + len(self.sent))

    async def delete_messages(self, entity, ids):
        self.deleted.append(list(ids))


def test_vault_post_delete_and_cleanup(store, clock):
    async def run():
        bot, ub = FakeBot(), FakeUserbot()
        vault = ChannelVault(bot, ub, -1001, store)
        ids = await vault.post(["a", "b"])
        assert ids == [101, 102]
        pid = store.add_post(1, ids)
        assert await vault.delete_post(pid)
        assert bot.deleted == [(-1001, [101, 102])]
        assert store.get_post(pid) is None

        # bot failure → userbot fallback
        bot2 = FakeBot(fail_delete=True)
        vault2 = ChannelVault(bot2, ub, -1001, store)
        pid2 = store.add_post(1, [5])
        assert await vault2.delete_post(pid2)
        assert ub.deleted == [[5]]

        # purge + expiry loop
        store.add_post(1, [7])
        store.add_post(2, [8])
        assert await vault.purge_all() == 2

        store.add_post(1, [9])
        clock.now += 24 * 3600 + 5
        task = asyncio.create_task(vault.cleanup_loop(interval=0.01))
        await asyncio.sleep(0.1)
        task.cancel()
        assert store.data["posts"] == {}

    asyncio.run(run())


def test_force_join_membership_and_middleware(store):
    from bot.context import Deps, set_deps
    from bot.main import AccessMiddleware, _is_member_status

    assert _is_member_status(SimpleNamespace(status="member"))
    assert _is_member_status(SimpleNamespace(status="administrator"))
    assert _is_member_status(SimpleNamespace(status="creator"))
    assert _is_member_status(SimpleNamespace(status="restricted", is_member=True))
    assert not _is_member_status(SimpleNamespace(status="restricted", is_member=False))
    assert not _is_member_status(SimpleNamespace(status="left"))
    assert not _is_member_status(SimpleNamespace(status="kicked"))

    async def run():
        set_deps(Deps(store=store, admins={99}, force_join_channel="@my_channel", force_join_url="https://t.me/my_channel"))
        mw = AccessMiddleware()
        called = []

        async def handler(ev, data):
            called.append(ev.from_user.id)
            return "ok"

        class FakeBotJoin:
            def __init__(self, status: str) -> None:
                self.status = status

            async def get_chat_member(self, ch, uid):
                return SimpleNamespace(status=self.status)

        from aiogram.types import Message
        class FakeMsg(SimpleNamespace):
            pass

        # Use real Message-like check: test _check_force_join directly + admin bypass
        from bot.main import _check_force_join
        assert not await _check_force_join(FakeBotJoin("left"), 42)
        assert await _check_force_join(FakeBotJoin("member"), 42)

        # Admin bypasses force-join
        admin_ev = SimpleNamespace(from_user=SimpleNamespace(id=99, is_bot=False, full_name="A", username="a"))
        assert await mw(handler, admin_ev, {"bot": FakeBotJoin("left")}) == "ok"
        assert called == [99]

    asyncio.run(run())
