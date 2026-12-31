import asyncio
from types import SimpleNamespace as NS

import pytest

from ttsbot import session as module
from ttsbot.session import Session


class FakeLink:
    def __init__(self, channel):
        self.channel, self.connected, self.removed, self.closed = channel, True, False, False
        self.after = None
        self.ready = True
        channel.guild.voice_client = self

    def is_connected(self):
        return self.connected

    def play(self, source, after):
        self.after = after

    def stop(self):
        if self.after:
            self.after(None)

    async def move_to(self, channel, timeout):
        self.channel = channel

    async def disconnect(self, force):
        self.closed, self.connected = True, False

    def cleanup(self):
        self.channel.guild.voice_client = None


@pytest.fixture
async def world(monkeypatch):
    bots = {99}
    guild = NS(voice_client=None, get_member=lambda i: NS(bot=i in bots))
    channel = NS(id=1, guild=guild, voice_states={99: None, 1: None})
    opened, ended = [], []

    async def open_link(ch):
        if opened and isinstance(opened[-1], Exception):
            raise opened.pop()
        opened.append(FakeLink(ch))
        return opened[-1]

    monkeypatch.setattr(module, 'open_link', open_link)
    monkeypatch.setattr(module, 'channel_problem', lambda ch: getattr(ch, 'problem', None))
    s = Session(guild, NS(get=None), ended.append, asyncio.Lock())
    s.link, s.channel = FakeLink(channel), channel
    yield NS(s=s, channel=channel, opened=opened, ended=ended)
    await s.close()


async def test_leaves_after_a_minute_alone(world):
    world.channel.voice_states.pop(1)
    await world.s.tick(0)
    await world.s.tick(59)
    assert not world.ended
    await world.s.tick(60)
    assert world.ended and world.s.link.closed


async def test_return_resets_timer(world):
    world.channel.voice_states.pop(1)
    await world.s.tick(0)
    world.channel.voice_states[1] = None
    await world.s.tick(50)
    world.channel.voice_states.pop(1)
    await world.s.tick(70)
    await world.s.tick(120)
    assert not world.ended


async def test_reconnects_when_library_gave_up(world):
    world.s.link.connected = False
    world.channel.guild.voice_client = None
    await world.s.tick(0)
    assert world.s.link is world.opened[0] and world.s.link.is_connected()


async def test_gives_library_time_first(world):
    old = world.s.link
    old.connected = False
    await world.s.tick(0)
    await world.s.tick(30)
    assert world.s.link is old
    await world.s.tick(60)
    assert world.s.link is not old


async def test_failed_reconnect_backs_off_then_recovers(world):
    world.s.link.connected = False
    world.channel.guild.voice_client = None
    world.opened.append(TimeoutError())
    await world.s.tick(0)
    await world.s.tick(5)
    assert not world.opened and not world.ended
    await world.s.tick(10)
    assert world.s.link.is_connected()


async def test_does_not_return_after_removed_by_person(world):
    world.s.link.removed = True
    await world.s.tick(0)
    assert world.ended and not world.opened


async def test_play_waits_for_encryption(world, monkeypatch):
    monkeypatch.setattr(module, 'OpusSource', lambda ogg: NS(seconds=1))
    link = world.s.link
    link.ready = False
    task = asyncio.create_task(world.s.play(b''))
    await asyncio.sleep(0.1)
    assert link.after is None
    link.ready = True
    await asyncio.sleep(0.1)
    link.after(None)
    await asyncio.wait_for(task, 1)


def test_davey_matches_discord_py():
    """davey 0.2 는 prepare_transition 을 불러 줘야 키가 바뀐다. 부르지 않는 discord.py 와 쓰면 무음이 된다."""
    import inspect

    import davey
    from discord import gateway

    needs_call = hasattr(davey.DaveSession, 'prepare_transition')
    assert not needs_call or 'prepare_transition' in inspect.getsource(gateway)


async def test_play_waits_for_end_and_stops_on_cancel(world, monkeypatch):
    monkeypatch.setattr(module, 'OpusSource', lambda ogg: NS(seconds=1))
    task = asyncio.create_task(world.s.play(b''))
    await asyncio.sleep(0.01)
    assert not task.done()
    world.s.link.after(None)
    await asyncio.wait_for(task, 1)


def writer(channel):
    return NS(voice=channel and NS(channel=channel))


def other(world, **kw):
    return NS(id=2, guild=world.channel.guild, voice_states={1: None}, **kw)


async def test_stays_when_writer_is_in_same_channel(world):
    link = world.s.link
    await world.s.arrive(writer(world.channel))
    assert world.s.link is link and not world.opened


async def test_moves_to_writer_in_other_channel(world):
    link, second = world.s.link, other(world)
    await world.s.arrive(writer(second))
    assert world.s.link is link and link.channel is second and world.s.channel is second


async def test_first_arrival_connects(world):
    world.s.link = world.s.channel = world.channel.guild.voice_client = None
    await world.s.arrive(writer(world.channel))
    assert world.s.link is world.opened[0]


async def test_does_not_move_when_writer_left_or_blocked(world):
    for target in (None, other(world, problem='권한 없음')):
        with pytest.raises(module.CannotRead):
            await world.s.arrive(writer(target))
    assert world.s.link.channel is world.channel


async def test_skip_does_not_break_connecting(world, monkeypatch):
    world.s.link = world.channel.guild.voice_client = None
    gate = asyncio.Event()

    async def slow(ch):
        await gate.wait()
        return FakeLink(ch)

    monkeypatch.setattr(module, 'open_link', slow)
    task = asyncio.create_task(world.s.arrive(writer(world.channel)))
    await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    gate.set()
    await asyncio.sleep(0.01)
    assert world.s.link.is_connected()


async def test_session_ends_when_never_connected(world):
    world.s.link = None
    await world.s.tick(0)
    assert world.ended
