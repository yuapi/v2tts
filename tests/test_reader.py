import asyncio

import pytest

from ttsbot.reader import Reader


class FakeSound:
    def __init__(self, text, aborted):
        self.text, self.aborted = text, aborted

    def stop(self):
        self.aborted.append(self.text)


class Fake:
    """음성 만들기와 재생을 흉내 낸다. 재생은 finish() 를 부를 때까지 끝나지 않는다."""

    def __init__(self):
        self.made, self.played, self.stopped, self.arrived = [], [], [], []
        self.aborted = []
        self.gate = asyncio.Semaphore(0)

    async def make(self, text, voice, rate):
        self.made.append(text)
        if text == '실패':
            raise RuntimeError
        if text == '느림':
            await asyncio.sleep(100)
        return FakeSound(text, self.aborted)

    async def arrive(self, writer):
        self.arrived.append(writer)
        if writer == '못 감':
            raise RuntimeError

    async def play(self, audio):
        self.played.append(audio.text)
        try:
            await self.gate.acquire()
        except asyncio.CancelledError:
            self.stopped.append(audio.text)
            raise

    def finish(self):
        self.gate.release()


async def settle():
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture
async def setup():
    fake = Fake()
    reader = Reader(fake.make, fake.arrive, fake.play)
    yield fake, reader, lambda *texts: [reader.submit(t, 'v', 0) for t in texts]
    await reader.close()


async def test_order_one_at_a_time(setup):
    fake, _, say = setup
    say('가', '나', '다')
    for expected in (['가'], ['가', '나'], ['가', '나', '다']):
        await settle()
        assert fake.played == expected
        fake.finish()


async def test_prepares_only_next(setup):
    fake, _, say = setup
    say('가', '나', '다')
    await settle()
    assert fake.played == ['가'] and fake.made == ['가', '나']


async def test_prepares_when_arriving_during_playback(setup):
    fake, _, say = setup
    say('가')
    await settle()
    say('나')
    await settle()
    assert fake.made == ['가', '나'] and fake.played == ['가']


async def test_failure_does_not_block(setup):
    fake, _, say = setup
    say('실패', '나')
    await settle()
    assert fake.played == ['나']


async def test_skip_playing(setup):
    fake, reader, say = setup
    say('가', '나', '다')
    await settle()
    assert reader.skip()
    await settle()
    assert fake.stopped == ['가'] and fake.played == ['가', '나'] and fake.aborted == ['가']


async def test_skip_while_making(setup):
    fake, reader, say = setup
    say('느림', '나')
    await settle()
    assert reader.skip()
    await settle()
    assert fake.played == ['나']


async def test_skip_when_idle(setup):
    fake, reader, say = setup
    assert not reader.skip()
    say('가')
    await settle()
    fake.finish()
    await settle()
    assert not reader.skip()


async def test_limit_drops_new(setup):
    fake, _, say = setup
    say('현재')
    await settle()
    assert say(*map(str, range(21))) == [True] * 20 + [False]
    for _ in range(21):
        fake.finish()
        await settle()
    assert fake.played == ['현재', *map(str, range(20))]


async def test_close_stops_and_clears(setup):
    fake, reader, say = setup
    say('가', '나')
    await settle()
    await reader.close()
    fake.finish()
    await settle()
    assert fake.stopped == ['가'] and fake.played == ['가'] and sorted(fake.aborted) == ['가', '나']


async def test_readers_are_independent(setup):
    fake, _, say = setup
    other_fake = Fake()
    other = Reader(other_fake.make, other_fake.arrive, other_fake.play)
    say('가')
    other.submit('나', 'v', 0)
    await settle()
    assert (fake.played, other_fake.played) == (['가'], ['나'])
    await other.close()


async def test_goes_to_each_writer_only_on_their_turn(setup):
    fake, reader, _ = setup
    reader.submit('가', 'v', 0, '철수')
    reader.submit('나', 'v', 0, '영희')
    await settle()
    assert fake.arrived == ['철수']
    fake.finish()
    await settle()
    assert fake.arrived == ['철수', '영희'] and fake.played == ['가', '나']


async def test_unreachable_writer_does_not_block(setup):
    fake, reader, _ = setup
    reader.submit('가', 'v', 0, '못 감')
    reader.submit('나', 'v', 0, '영희')
    await settle()
    assert fake.played == ['나']
