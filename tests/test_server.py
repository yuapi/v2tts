"""가짜 TTS 서버로 요청 형식, 오류 처리, 폴백, 복귀를 확인한다."""
import asyncio
import logging
import socket

import pytest
from aiohttp import web

from ttsbot.server import NothingToRead, VoiceServer
from ttsbot.session import OpusSource
from ttsbot.speech import FALLBACK_VOICE, Cache, Speech, find_ffmpeg, to_opus

VOICES = [{'id': 'a', 'name': '가', 'description': '', 'default': True},
          {'id': 'b', 'name': '나', 'description': '', 'default': False}]


class Fake:
    """answers 에 (상태, 코드)를 넣으면 음성 요청에 차례로 돌려주고, 비면 성공한다."""

    def __init__(self):
        self.ready, self.voices, self.answers = True, list(VOICES), []
        self.spoken, self.keys, self.lists, self.hang = [], [], 0, False
        self.runner = None
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]
        self.url = f'http://127.0.0.1:{self.port}'

    async def up(self):
        app = web.Application()
        app.router.add_get('/health', self._health)
        app.router.add_get('/v1/audio/voices', self._voices)
        app.router.add_post('/v1/audio/speech', self._speech)
        self.runner = web.AppRunner(app, shutdown_timeout=0)
        await self.runner.setup()
        await web.TCPSite(self.runner, '127.0.0.1', self.port).start()

    async def down(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    async def _health(self, request):
        return web.json_response({'ok': True, 'ready': self.ready})

    async def _voices(self, request):
        self.lists += 1
        self.keys.append(request.headers.get('Authorization'))
        return web.json_response({'voices': self.voices})

    async def _speech(self, request):
        body = await request.json()
        self.keys.append(request.headers.get('Authorization'))
        self.spoken.append(body)
        if self.hang:
            await asyncio.sleep(5)
        if self.answers:
            status, code = self.answers.pop(0)
            return web.json_response({'error': {'code': code, 'message': body['input']}}, status=status)
        return web.Response(body=b'wav:' + body.get('voice', '').encode(), content_type='audio/wav')


class Edge:
    name = 'edge'

    def __init__(self):
        self.voices = []

    async def fetch(self, text, voice, rate):
        self.voices.append(voice)
        return b'edge'


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.01)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    async def convert(audio, ffmpeg, rate=0):
        return audio
    monkeypatch.setattr('ttsbot.speech.to_opus', convert)
    fake, edge = Fake(), Edge()
    await fake.up()
    server = VoiceServer(fake.url, 'secret-key', recheck=0.1, timeout=0.5)
    server.start()
    await until(lambda: server.ready)
    yield fake, edge, server, Speech(edge, Cache(tmp_path, 10000), server, ffmpeg='x')
    await server.close()
    await fake.down()


async def test_request_and_cache(rig):
    fake, edge, _, speech = rig
    assert await speech.get('글', 'b', 8) == await speech.get('글', 'b', 8) == b'wav:b'
    assert await speech.get('글', '', 8) == b'wav:a'
    assert await speech.get('글', '없어진 id', 8) == b'wav:a'
    assert fake.spoken == [{'input': '글', 'voice': 'b'}, {'input': '글', 'voice': 'a'}]
    assert set(fake.keys) == {'Bearer secret-key'} and fake.lists == 1 and not edge.voices


async def test_empty_list_is_not_kept(rig):
    fake, _, server, speech = rig
    fake.voices = []
    assert await server.voices() == []
    assert await speech.get('글', '', 8) == b'wav:'
    assert fake.spoken == [{'input': '글'}]
    fake.voices = list(VOICES)
    assert [v.name for v in await server.voices()] == ['가', '나']
    assert await speech.get('글', '', 8) == b'wav:a'


async def test_unknown_voice_refreshes_and_uses_default_once(rig):
    fake, edge, server, speech = rig
    await server.voices()
    fake.voices = [VOICES[0]]
    fake.answers = [(400, 'unknown_voice')]
    assert await speech.get('글', 'b', 8) == b'wav:a'
    assert fake.lists == 2 and [s['voice'] for s in fake.spoken] == ['b', 'a'] and not edge.voices
    fake.answers = [(400, 'unknown_voice')] * 5
    assert await speech.get('둘', 'a', 8) == b'edge'
    assert fake.spoken[2:] == [{'input': '둘', 'voice': 'a'}, {'input': '둘'}]


@pytest.mark.parametrize('status', [400, 401, 413, 429, 500, 503])
async def test_error_falls_back_to_sunhi_without_resending(rig, caplog, status):
    fake, edge, server, speech = rig
    fake.answers = [(status, 'some_code')]
    assert await speech.get('비밀 글', 'b', 8) == b'edge'
    assert edge.voices == [FALLBACK_VOICE] and len(fake.spoken) == 1
    assert '비밀' not in caplog.text and 'secret-key' not in caplog.text
    assert ('TTS_KEY' in caplog.text) == (status == 401)
    await until(lambda: server.ready)
    assert await speech.get('비밀 글', 'b', 8) == b'wav:b'


async def test_nothing_to_read_is_skipped(rig):
    fake, edge, server, speech = rig
    fake.answers = [(422, 'empty')]
    with pytest.raises(NothingToRead):
        await speech.get('글', 'b', 8)
    assert not edge.voices and server.ready


async def test_connection_lost_and_back(rig, caplog):
    caplog.set_level(logging.INFO)
    fake, edge, server, speech = rig
    assert await speech.get('하나', 'b', 8) == b'wav:b'
    await fake.down()
    assert await speech.get('둘', 'b', 8) == b'edge'
    assert not server.ready
    fake.ready = False
    await fake.up()
    await asyncio.sleep(0.3)
    assert not server.ready  # 켜졌지만 아직 준비 전
    assert await speech.get('셋', 'b', 8) == b'edge' and len(fake.spoken) == 1
    fake.ready = True
    await until(lambda: server.ready)
    assert await speech.get('둘', 'b', 8) == b'wav:b'
    assert set(edge.voices) == {FALLBACK_VOICE}


async def test_timeout_falls_back(rig):
    fake, edge, server, speech = rig
    fake.hang = True
    assert await speech.get('글', 'b', 8) == b'edge'
    assert not server.ready and len(fake.spoken) == 1


async def test_command_list_survives_outage(rig):
    fake, _, server, _ = rig
    await server.voices()
    await fake.down()
    server._voices_at = float('-inf')
    assert await server.voices_soon() == []  # 고를 수는 없지만 이름은 보여 줄 수 있다
    assert server.find('b').name == '나' and server.find('').name == '가'
    assert not server.gone('b') and not server.gone('') and server.gone('c')


async def test_server_changes_show_up_without_restart(rig, monkeypatch):
    fake, _, server, speech = rig
    monkeypatch.setattr('ttsbot.server.PICK_SECONDS', 0)
    assert await speech.get('글', 'a', 8) == b'wav:a'
    fake.voices = [{**VOICES[0], 'name': '새 이름', 'description': '밝고  따뜻함'}, VOICES[1],
                   {'id': 'c', 'name': '다', 'description': '긴 설명 ' * 20, 'default': False}]
    labels = [v.label for v in await server.voices_soon()]
    assert labels[:2] == ['새 이름 · 밝고 따뜻함', '나'] and labels[2].endswith('…') and len(labels[2]) < 50
    assert await speech.get('글', 'c', 8) == b'wav:c'
    await speech.get('글', 'a', 8)
    assert [s['voice'] for s in fake.spoken] == ['a', 'c', 'a']  # 바뀐 목소리는 저장해 둔 음성을 쓰지 않는다


async def test_wav_speed():
    ffmpeg = find_ffmpeg()
    process = await asyncio.create_subprocess_exec(
        ffmpeg, '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=440:r=24000:d=2',
        '-f', 'wav', '-c:a', 'pcm_s16le', 'pipe:1', stdout=asyncio.subprocess.PIPE)
    wav, _ = await process.communicate()
    seconds = [OpusSource(await to_opus(wav, ffmpeg, rate)).seconds for rate in (-50, 0, 100)]
    assert seconds == pytest.approx([4, 2, 1], abs=0.15)


async def test_own_default_voice(rig):
    fake, edge, server, speech = rig
    server._default = 'b'
    assert await speech.get('글', '', 8) == b'wav:b' and server.find('').id == 'b'
    assert await speech.get('글', '없어진 id', 8) == b'wav:b'
    assert await speech.get('글', 'a', 8) == b'wav:a'  # 직접 고른 사람은 그대로
    fake.voices, fake.answers = [VOICES[0]], [(400, 'unknown_voice')]
    assert await speech.get('둘', '', 8) == b'wav:a'  # 서버에서 사라지면 서버의 기본 목소리
    assert server.find('').id == 'a' and not edge.voices
