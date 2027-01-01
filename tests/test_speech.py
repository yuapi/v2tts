import asyncio
import os

import pytest
from aiohttp import web

from ttsbot.sound import SILENCE, Sound, SoundSource
from ttsbot.speech import AzureEngine, Cache, Speech, SpeechError, find_ffmpeg, make_engine, to_opus


def fake_ogg(packet):
    return b'OggS' + bytes(22) + bytes([1, len(packet)]) + packet


async def heard(speech, text, voice, rate):
    sound = await speech.get(text, voice, rate)
    if sound.maker:
        await sound.maker  # 끝까지 받아야 저장된다
    return b''.join(sound.packets)


class FakeEngine:
    name = 'fake'

    def __init__(self, *results):
        self.results, self.calls = list(results), 0

    async def fetch(self, text, voice, rate):
        self.calls += 1
        result = self.results.pop(0)
        if result == 'hang':
            await asyncio.sleep(100)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def plain_convert(monkeypatch):
    async def convert(audio, ffmpeg):
        return fake_ogg(audio)
    monkeypatch.setattr('ttsbot.speech.to_opus', convert)


def speech(tmp_path, engine, **kw):
    return Speech(engine, Cache(tmp_path, 1000), ffmpeg='x', **kw)


async def test_cache_reuse(tmp_path, plain_convert):
    engine = FakeEngine(b'1', b'2', b'3')
    s = speech(tmp_path, engine)
    assert await heard(s, '가', 'v', 0) == await heard(s, '가', 'v', 0) == b'1'
    assert engine.calls == 1
    assert await heard(s, '가', 'w', 0) == b'1'  # 무엇을 골랐든 선희 하나로 읽는다
    assert [await heard(s, '나', 'v', 0), await heard(s, '가', 'v', 1)] == [b'2', b'3']


async def test_retries_once(tmp_path, plain_convert):
    engine = FakeEngine(OSError(), b'ok')
    assert await heard(speech(tmp_path, engine), '가', 'v', 0) == b'ok'


async def test_gives_up_without_leaking_text(tmp_path, plain_convert):
    engine = FakeEngine(OSError('비밀 글'), OSError('비밀 글'), b'never')
    with pytest.raises(SpeechError) as caught:
        await speech(tmp_path, engine).get('비밀 글', 'v', 0)
    assert engine.calls == 2 and '비밀' not in str(caught.value)
    assert not list(tmp_path.iterdir())


async def test_timeout(tmp_path, plain_convert):
    engine = FakeEngine('hang', 'hang')
    with pytest.raises(SpeechError, match='TimeoutError'):
        await speech(tmp_path, engine, timeout=0.02).get('가', 'v', 0)
    assert engine.calls == 2


def test_cache_evicts_least_recently_used(tmp_path):
    cache = Cache(tmp_path, 25)
    for age, key in ((300, 'a'), (200, 'b')):
        cache.put(key, b'x' * 10)
        stamp = os.stat(tmp_path / f'{key}.ogg').st_mtime - age
        os.utime(tmp_path / f'{key}.ogg', (stamp, stamp))
    assert cache.get('a')  # 다시 쓴 것은 새것으로 친다
    cache.put('c', b'x' * 10)
    assert cache.get('b') is None and cache.get('a') and cache.get('c')


def test_cache_limit_applies_at_start(tmp_path):
    Cache(tmp_path, 100).put('a', b'x' * 50)
    Cache(tmp_path, 10)
    assert not list(tmp_path.iterdir())


async def test_real_conversion():
    ffmpeg = find_ffmpeg()
    # 무음 1초 + 소리 1초 + 무음 1초
    process = await asyncio.create_subprocess_exec(
        ffmpeg, '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=440:r=24000:d=1',
        '-af', 'adelay=1000,apad=pad_dur=1', '-f', 'mp3', 'pipe:1', stdout=asyncio.subprocess.PIPE)
    mp3, _ = await process.communicate()
    sound = Sound.from_ogg(await to_opus(mp3, ffmpeg))
    source = SoundSource(sound)
    assert 1.0 <= sound.seconds <= 1.4
    assert source.is_opus() and not source.read().startswith(b'Opus')


async def test_conversion_failure():
    with pytest.raises(SpeechError):
        await to_opus(b'not audio', find_ffmpeg())


async def test_azure_request():
    seen = {}

    async def handle(request):
        seen['body'], seen['key'] = await request.text(), request.headers['Ocp-Apim-Subscription-Key']
        return web.Response(body=b'mp3')

    app = web.Application()
    app.router.add_post('/', handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        engine = AzureEngine('key', 'r', url=f'http://127.0.0.1:{port}/')
        assert await engine.fetch('a < b & c', 'ko-KR-SunHiNeural', 8) == b'mp3'
    finally:
        await runner.cleanup()
    assert seen['key'] == 'key' and 'a &lt; b &amp; c' in seen['body'] and 'rate="+8%"' in seen['body']


def test_engine_choice():
    assert make_engine('edge').name == 'edge'
    assert make_engine('azure', 'k', 'r').name == 'azure'
    with pytest.raises(ValueError):
        make_engine('azure')
    with pytest.raises(ValueError):
        make_engine('other')


def test_sound_keeps_pace_when_audio_is_late():
    sound = Sound()
    source = SoundSource(sound)
    data = fake_ogg(b'OpusHead') + fake_ogg(b'1') + fake_ogg(b'2') + fake_ogg(b'3')
    for i in range(0, 95):  # 페이지가 어디서 잘려 와도 된다
        sound.add(data[i:i + 1])
    assert [source.read() for _ in range(3)] == [b'1', b'2', SILENCE]
    sound.add(data[95:])
    sound.finish()
    assert [source.read(), source.read()] == [b'3', b''] and source.gaps == 1
    assert bytes(sound.ogg) == data
