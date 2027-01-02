"""가짜 TTS 서버로 요청 형식, 오류 처리, 폴백, 복귀를 확인한다."""
import array
import asyncio
import logging
import math
import socket

import pytest
from aiohttp import web

from ttsbot.server import NothingToRead, VoiceServer
from ttsbot.speech import FALLBACK_VOICE, Cache, Speech, find_ffmpeg

from test_speech import fake_ogg, heard

VOICES = [{'id': 'a', 'name': '가', 'description': '', 'default': True},
          {'id': 'b', 'name': '나', 'description': '', 'default': False}]


class Fake:
    """answers 에 (상태, 코드)를 넣으면 음성 요청에 차례로 돌려주고, 비면 성공한다."""

    def __init__(self):
        self.ready, self.voices, self.answers = True, list(VOICES), []
        self.spoken, self.keys, self.lists, self.hang = [], [], 0, False
        self.runner = None
        self.stream = None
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
        if self.stream:
            response = web.StreamResponse()
            await response.prepare(request)
            await self.stream(request, response)
            return response
        return web.Response(body=b'wav:' + body.get('voice', '').encode(), content_type='audio/pcm')


class Edge:
    name = 'edge'

    def __init__(self):
        self.voices = []

    async def fetch(self, text, voice):
        self.voices.append(voice)
        return b'edge'


async def until(check):
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.01)


@pytest.fixture
async def rig(tmp_path, monkeypatch):
    async def convert(audio, ffmpeg):
        return fake_ogg(audio)

    async def stream(pcm, ffmpeg, sound):
        async for chunk in pcm:
            sound.add(fake_ogg(chunk))
    monkeypatch.setattr('ttsbot.speech.to_opus', convert)
    monkeypatch.setattr('ttsbot.speech.stream_opus', stream)
    fake, edge = Fake(), Edge()
    await fake.up()
    server = VoiceServer(fake.url, 'secret-key', recheck=0.1)
    server.start()
    await until(lambda: server.ready)
    yield fake, edge, server, Speech(edge, Cache(tmp_path, 10000), server, ffmpeg='x', first_sound=0.5)
    await server.close()
    await fake.down()


async def test_request_and_cache(rig):
    fake, edge, _, speech = rig
    assert await heard(speech, '글', 'b') == await heard(speech, '글', 'b') == b'wav:b'
    assert await heard(speech, '글', '') == b'wav:a'
    assert await heard(speech, '글', '없어진 id') == b'wav:a'
    assert [(b['input'], b['voice']) for b in fake.spoken] == [('글', 'b'), ('글', 'a')]
    assert all(b['stream'] is True and b['response_format'] == 'pcm' for b in fake.spoken)
    assert set(fake.keys) == {'Bearer secret-key'} and fake.lists == 1 and not edge.voices


async def test_empty_list_is_not_kept(rig):
    fake, _, server, speech = rig
    fake.voices = []
    assert await server.voices() == []
    assert await heard(speech, '글', '') == b'wav:'
    assert len(fake.spoken) == 1 and 'voice' not in fake.spoken[0]
    fake.voices = list(VOICES)
    assert [v.name for v in await server.voices()] == ['가', '나']
    assert await heard(speech, '글', '') == b'wav:a'


async def test_unknown_voice_refreshes_and_uses_default_once(rig):
    fake, edge, server, speech = rig
    await server.voices()
    fake.voices = [VOICES[0]]
    fake.answers = [(400, 'unknown_voice')]
    assert await heard(speech, '글', 'b') == b'wav:a'
    assert fake.lists == 2 and [s['voice'] for s in fake.spoken] == ['b', 'a'] and not edge.voices
    fake.answers = [(400, 'unknown_voice')] * 5
    assert await heard(speech, '둘', 'a') == b'edge'
    assert [b.get('voice') for b in fake.spoken[2:]] == ['a', None]


@pytest.mark.parametrize('status', [400, 401, 413, 429, 500, 503])
async def test_error_falls_back_to_sunhi_without_resending(rig, caplog, status):
    fake, edge, server, speech = rig
    fake.answers = [(status, 'some_code')]
    assert await heard(speech, '비밀 글', 'b') == b'edge'
    assert edge.voices == [FALLBACK_VOICE] and len(fake.spoken) == 1
    assert '비밀' not in caplog.text and 'secret-key' not in caplog.text
    assert ('TTS_KEY' in caplog.text) == (status == 401)
    await until(lambda: server.ready)
    assert await heard(speech, '비밀 글', 'b') == b'wav:b'


async def test_nothing_to_read_is_skipped(rig):
    fake, edge, server, speech = rig
    fake.answers = [(422, 'empty')]
    with pytest.raises(NothingToRead):
        await speech.get('글', 'b')
    assert not edge.voices and server.ready


async def test_connection_lost_and_back(rig, caplog):
    caplog.set_level(logging.INFO)
    fake, edge, server, speech = rig
    assert await heard(speech, '하나', 'b') == b'wav:b'
    await fake.down()
    assert await heard(speech, '둘', 'b') == b'edge'
    assert not server.ready
    fake.ready = False
    await fake.up()
    await asyncio.sleep(0.3)
    assert not server.ready  # 켜졌지만 아직 준비 전
    assert await heard(speech, '셋', 'b') == b'edge' and len(fake.spoken) == 1
    fake.ready = True
    await until(lambda: server.ready)
    assert await heard(speech, '둘', 'b') == b'wav:b'
    assert set(edge.voices) == {FALLBACK_VOICE}


async def test_timeout_falls_back(rig):
    fake, edge, server, speech = rig
    fake.hang = True
    assert await heard(speech, '글', 'b') == b'edge'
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
    assert await heard(speech, '글', 'a') == b'wav:a'
    fake.voices = [{**VOICES[0], 'name': '새 이름', 'description': '밝고  따뜻함'}, VOICES[1],
                   {'id': 'c', 'name': '다', 'description': '긴 설명 ' * 20, 'default': False}]
    labels = [v.label for v in await server.voices_soon()]
    assert labels[:2] == ['새 이름 · 밝고 따뜻함', '나'] and labels[2].endswith('…') and len(labels[2]) < 50
    assert await heard(speech, '글', 'c') == b'wav:c'
    await heard(speech, '글', 'a')
    assert [s['voice'] for s in fake.spoken] == ['a', 'c', 'a']  # 바뀐 목소리는 저장해 둔 음성을 쓰지 않는다


def tone(seconds):
    """24kHz 16비트 모노 톱니파."""
    return b''.join(((i * 400) % 16000 - 8000).to_bytes(2, 'little', signed=True) for i in range(int(24000 * seconds)))


@pytest.fixture
async def live(tmp_path):
    """실제 ffmpeg 로 바꾸는 환경."""
    fake, edge = Fake(), Edge()
    await fake.up()
    server = VoiceServer(fake.url, 'k', recheck=0.1)
    server.start()
    await until(lambda: server.ready)
    yield fake, edge, server, Speech(edge, Cache(tmp_path, 10**7), server, first_sound=1)
    await server.close()
    await fake.down()


async def test_plays_before_everything_is_made(live):
    fake, edge, _, speech = live
    more = asyncio.Event()

    async def stream(request, response):
        pcm = tone(2)
        await response.write(pcm[:48001])  # 표본 중간에서 잘려 와도 된다
        await more.wait()
        await response.write(pcm[48001:])
    fake.stream = stream
    sound = await speech.get('글', 'a')
    assert sound.packets and not sound.done
    await asyncio.sleep(1.1)  # 첫 소리 제한 시간이 지나도 끊지 않는다
    assert not sound.done and 0.8 < sound.seconds < 1.1
    more.set()
    await sound.maker
    assert sound.seconds == pytest.approx(2.2, abs=0.05) and not sound.error
    again = await speech.get('글', 'a')
    assert again.packets == sound.packets and len(fake.spoken) == 1 and not edge.voices


async def test_cut_after_start_ends_there(live):
    fake, edge, _, speech = live

    async def stream(request, response):
        await response.write(tone(1))
        await asyncio.sleep(0.3)
        request.transport.abort()
    fake.stream = stream
    sound = await speech.get('글', 'a')
    await sound.maker
    assert sound.done and sound.error and 1.1 < sound.seconds < 1.3
    assert not edge.voices and len(fake.spoken) == 1
    assert not list(speech._cache._folder.iterdir())  # 잘린 음성은 저장하지 않는다


async def test_stop_cancels_request(live):
    fake, edge, server, speech = live
    gone = asyncio.Event()

    async def stream(request, response):
        await response.write(tone(1))
        while request.transport and not request.transport.is_closing():
            await asyncio.sleep(0.01)
        gone.set()
    fake.stream = stream
    sound = await speech.get('글', 'a')
    sound.stop()
    await asyncio.wait_for(gone.wait(), 2)
    assert sound.done and server.ready and not edge.voices
    assert not list(speech._cache._folder.iterdir())


async def test_skip_before_first_sound_cancels_request(live):
    fake, edge, server, speech = live
    asked, gone = asyncio.Event(), asyncio.Event()

    async def stream(request, response):
        asked.set()
        while request.transport and not request.transport.is_closing():
            await asyncio.sleep(0.01)
        gone.set()
    fake.stream = stream
    task = asyncio.create_task(speech.get('글', 'a'))
    await asked.wait()
    task.cancel()
    await asyncio.wait_for(gone.wait(), 2)
    assert task.cancelled() and server.ready and not edge.voices


async def decode(ogg):
    """왼쪽 소리만 48kHz 표본으로 푼다."""
    process = await asyncio.create_subprocess_exec(
        find_ffmpeg(), '-loglevel', 'error', '-i', 'pipe:0', '-af', 'pan=mono|c0=c0', '-f', 's16le', 'pipe:1',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    out, _ = await process.communicate(bytes(ogg))
    return array.array('h', out)


async def test_sound_is_same_as_server(live):
    """빠르기와 크기가 그대로이고, 20ms 가 안 되는 끝까지 나온 뒤 무음이 이어진다."""
    fake, _, _, speech = live
    count = 24000 + 101
    pcm = array.array('h', [round(8000 * math.sin(i * 2 * math.pi * 440 / 24000)) for i in range(count)])

    async def stream(request, response):
        await response.write(pcm.tobytes())
    fake.stream = stream
    sound = await speech.get('글', 'a')
    await sound.maker
    heard_pcm = await decode(sound.ogg)
    loud = [i for i, v in enumerate(heard_pcm) if abs(v) > 1000]
    assert (loud[-1] - loud[0]) / 48000 == pytest.approx(count / 24000, abs=0.005)
    middle = heard_pcm[20000:30000]
    assert math.sqrt(sum(v * v for v in middle) / len(middle)) == pytest.approx(8000 / math.sqrt(2), rel=0.05)
    assert 0.19 < (len(heard_pcm) - loud[-1]) / 48000 < 0.26


async def test_saved_audio_is_used_only_that_day(rig, monkeypatch):
    fake, _, _, speech = rig
    for day in ('하루', '하루', '다음 날'):
        monkeypatch.setattr('ttsbot.speech.time.strftime', lambda *_: day)
        await heard(speech, '글', 'a')
    assert len(fake.spoken) == 2


async def test_own_default_voice(rig):
    fake, edge, server, speech = rig
    server._default = 'b'
    assert await heard(speech, '글', '') == b'wav:b' and server.find('').id == 'b'
    assert await heard(speech, '글', '없어진 id') == b'wav:b'
    assert await heard(speech, '글', 'a') == b'wav:a'  # 직접 고른 사람은 그대로
    fake.voices, fake.answers = [VOICES[0]], [(400, 'unknown_voice')]
    assert await heard(speech, '둘', '') == b'wav:a'  # 서버에서 사라지면 서버의 기본 목소리
    assert server.find('').id == 'a' and not edge.voices
