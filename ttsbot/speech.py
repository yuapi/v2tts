"""글을 디스코드에서 바로 틀 수 있는 Ogg Opus 음성으로 만든다.

집 TTS 서버(server.py)를 먼저 쓰고, 안 되면 Engine 으로 넘어간다. Engine 은 글을 압축 음성(mp3)으로 바꾸는 일만 한다.
오류와 로그에는 글 내용을 넣지 않는다.
"""
import asyncio
import hashlib
import logging
import os
import shutil
import time
from collections.abc import AsyncIterator
from contextlib import aclosing
from pathlib import Path
from typing import Protocol
from xml.sax.saxutils import escape, quoteattr

import aiohttp
import edge_tts

from .server import NothingToRead, ServerError, UnknownVoice, VoiceServer
from .sound import Sound

log = logging.getLogger(__name__)

# 서버를 못 쓸 때의 목소리. 사용자가 무엇을 골랐든 이것으로 읽는다. 이름은 edge-tts 와 Azure 가 같다.
FALLBACK_VOICE = 'ko-KR-SunHiNeural'
ATTEMPTS = 2
# 서버가 다른 앱의 요청을 먼저 처리하면 몇 초 더 걸릴 수 있다.
FIRST_SOUND_TIMEOUT = 20
# ffmpeg 가 알아서 스테레오로 바꾸면 소리가 3dB 작아진다. 양쪽에 원래 크기 그대로 넣는다.
STEREO = 'pan=stereo|c0=c0|c1=c0'
# 말이 끝나자마자 재생을 끝내면 듣는 쪽에서 말끝이 잘린다.
TAIL_SECONDS = 0.2
# 만드는 방법을 바꾸면 올린다. 전에 저장한 음성을 쓰지 않게 된다.
CACHE_VERSION = '2'
TRIM_START = 'silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.08'
OPUS_OUT = ['-ar', '48000', '-ac', '2', '-c:a', 'libopus', '-b:a', '64k', '-frame_duration', '20', '-f', 'ogg']


class SpeechError(Exception):
    """음성을 만들지 못함. 메시지에는 원인의 종류만 담는다."""


class Engine(Protocol):
    name: str

    async def fetch(self, text: str, voice: str) -> bytes: ...


class EdgeEngine:
    name = 'edge'

    async def fetch(self, text: str, voice: str) -> bytes:
        audio = bytearray()
        async for chunk in edge_tts.Communicate(text, voice).stream():
            if chunk['type'] == 'audio':
                audio += chunk['data']
        return bytes(audio)


class AzureEngine:
    name = 'azure'

    def __init__(self, key: str, region: str, url: str | None = None) -> None:
        if not key or not region:
            raise ValueError('AZURE_SPEECH_KEY 와 AZURE_SPEECH_REGION 이 필요해요.')
        self._key = key
        self._url = url or f'https://{region}.tts.speech.microsoft.com/cognitiveservices/v1'

    async def fetch(self, text: str, voice: str) -> bytes:
        ssml = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="ko-KR">'
            f'<voice name={quoteattr(voice)}>{escape(text)}</voice></speak>'
        )
        headers = {
            'Ocp-Apim-Subscription-Key': self._key,
            'Content-Type': 'application/ssml+xml',
            'X-Microsoft-OutputFormat': 'audio-24khz-48kbitrate-mono-mp3',
            'User-Agent': 'tts-bot',
        }
        async with aiohttp.ClientSession() as session:
            async with session.post(self._url, data=ssml.encode(), headers=headers) as response:
                if response.status != 200:
                    raise SpeechError(f'azure http {response.status}')
                return await response.read()


def make_engine(name: str, azure_key: str = '', azure_region: str = '') -> Engine:
    if name == 'edge':
        return EdgeEngine()
    if name == 'azure':
        return AzureEngine(azure_key, azure_region)
    raise ValueError('TTS_ENGINE 은 edge 또는 azure 여야 해요.')


def find_ffmpeg() -> str:
    found = shutil.which('ffmpeg')
    if found:
        return found
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


async def to_opus(audio: bytes, ffmpeg: str) -> bytes:
    """앞뒤 무음을 잘라 48kHz Ogg Opus 로 바꾼다. 재생할 때는 ffmpeg 를 띄우지 않는다."""
    process = await asyncio.create_subprocess_exec(
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-threads', '1', '-i', 'pipe:0',
        '-af', f'{TRIM_START},areverse,{TRIM_START},areverse,apad=pad_dur={TAIL_SECONDS},{STEREO}', *OPUS_OUT, 'pipe:1',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await process.communicate(audio)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0 or not out:
        raise SpeechError('ffmpeg 변환 실패')
    return out


async def stream_opus(pcm: AsyncIterator[bytes], ffmpeg: str, sound: Sound) -> None:
    """24kHz 16비트 모노 PCM 을 오는 대로 Ogg Opus 로 바꿔 sound 에 붙인다.

    빠르기, 크기, 앞뒤 길이는 서버가 정한 그대로 두고 끝에 무음만 조금 붙인다. PCM 이 중간에 끊기면 받은 데까지 붙인 뒤 오류를 낸다.
    """
    process = await asyncio.create_subprocess_exec(
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-threads', '1',
        # 입력 형식을 알려 주고, 출력은 기본값인 1초씩 모으지 않고 20ms 마다 내보내게 한다.
        '-probesize', '32', '-analyzeduration', '0', '-f', 's16le', '-ar', '24000', '-ac', '1', '-i', 'pipe:0',
        '-af', STEREO, *OPUS_OUT, '-page_duration', '20000', '-flush_packets', '1', 'pipe:1',
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )

    async def feed() -> None:
        size = 0
        try:
            async with aclosing(pcm):
                async for chunk in pcm:
                    size += len(chunk)
                    process.stdin.write(chunk)
                    await process.stdin.drain()
        finally:
            if size:  # 마지막 조각을 20ms(960바이트)로 채우고 무음을 덧붙인다.
                process.stdin.write(bytes(-size % 960 + int(TAIL_SECONDS * 48000)))
            process.stdin.close()

    feeder = asyncio.create_task(feed())
    try:
        while data := await process.stdout.read(65536):
            sound.add(data)
        code = await process.wait()
        if code == 0 or feeder.done():
            await feeder  # 서버 쪽 오류가 있으면 그것이 진짜 원인이다.
        if code != 0:
            raise SpeechError('ffmpeg 변환 실패')
    finally:
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)
        if process.returncode is None:
            process.kill()
            await process.wait()


class Cache:
    """파일 이름은 해시라서 글 내용이 드러나지 않는다. 상한을 넘으면 오래 안 쓴 것부터 지운다."""

    def __init__(self, folder: Path, max_bytes: int) -> None:
        self._folder = folder
        self._max = max_bytes
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
        for leftover in folder.glob('*.tmp'):
            leftover.unlink(missing_ok=True)
        self._size = sum(f.stat().st_size for f in folder.glob('*.ogg'))
        self._prune()

    def get(self, key: str) -> bytes | None:
        path = self._folder / f'{key}.ogg'
        try:
            data = path.read_bytes()
            os.utime(path)
            return data
        except OSError:
            return None

    def put(self, key: str, data: bytes) -> None:
        path = self._folder / f'{key}.ogg'
        before = path.stat().st_size if path.exists() else 0
        temp = path.with_suffix('.tmp')
        temp.write_bytes(data)
        temp.replace(path)
        self._size += len(data) - before
        self._prune()

    def _prune(self) -> None:
        if self._size <= self._max:
            return
        files = sorted(((f.stat(), f) for f in self._folder.glob('*.ogg')), key=lambda x: x[0].st_mtime_ns)
        self._size = sum(stat.st_size for stat, _ in files)
        for stat, path in files:
            if self._size <= self._max:
                break
            path.unlink(missing_ok=True)
            self._size -= stat.st_size


class Speech:
    def __init__(
        self, engine: Engine, cache: Cache, server: VoiceServer | None = None,
        *, timeout: float = 15, first_sound: float = FIRST_SOUND_TIMEOUT, ffmpeg: str | None = None,
    ) -> None:
        self._engine = engine
        self._cache = cache
        self._server = server
        self._timeout = timeout
        self._first_sound = first_sound
        self._ffmpeg = ffmpeg or find_ffmpeg()

    async def get(self, text: str, voice: str) -> Sound:
        """첫 소리가 나오면 돌아온다. voice 는 서버의 목소리 id 이고, 비어 있으면 기본 목소리다."""
        if self._server and self._server.ready:
            try:
                return await self._from_server(self._server, text, voice)
            except NothingToRead:
                raise
            except Exception as error:
                log.warning('목소리 서버 대신 %s 로 만들어요: %s', self._engine.name, reason_of(error))
        return Sound.from_ogg(await self._from_engine(text))

    async def _from_server(self, server: VoiceServer, text: str, voice: str) -> Sound:
        voice = await server.pick(voice)
        key = server_key(server, voice, text)
        if key and (cached := self._cache.get(key)) is not None:
            return Sound.from_ogg(cached)
        try:
            return await self._start(server, text, voice, key)
        except UnknownVoice:
            default = await server.pick('', refresh=True)
            voice = '' if default == voice else default
            return await self._start(server, text, voice, server_key(server, voice, text))

    async def _start(self, server: VoiceServer, text: str, voice: str, key: str) -> Sound:
        """만들기를 시작하고 첫 소리까지만 기다린다. 그 전에 실패하면 오류를 내서 폴백할 수 있게 한다."""
        sound = Sound()
        sound.maker = asyncio.create_task(self._make(server, text, voice, key, sound))
        try:
            async with asyncio.timeout(self._first_sound):
                await sound.ready.wait()
        except TimeoutError as error:
            sound.stop()
            raise server.lost(error) from None
        except BaseException:
            sound.stop()
            raise
        if not sound.packets:
            raise sound.error or SpeechError('빈 음성')
        return sound

    async def _make(self, server: VoiceServer, text: str, voice: str, key: str, sound: Sound) -> None:
        error = None
        try:
            await stream_opus(server.speak(text, voice), self._ffmpeg, sound)
        except Exception as caught:
            error = caught
            if sound.packets:
                log.warning('읽는 도중에 음성이 끊겼어요: %s', reason_of(error))
        finally:
            sound.finish(error)
        if key and not error and sound.packets:
            self._save(key, bytes(sound.ogg))

    async def _from_engine(self, text: str) -> bytes:
        key = cache_key(self._engine.name, FALLBACK_VOICE, text)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        reason = ''
        for _ in range(ATTEMPTS):
            try:
                async with asyncio.timeout(self._timeout):
                    audio = await to_opus(await self._engine.fetch(text, FALLBACK_VOICE), self._ffmpeg)
                break
            except Exception as error:
                reason = reason_of(error)
        else:
            raise SpeechError(reason)
        self._save(key, audio)
        return audio

    def _save(self, key: str, audio: bytes) -> None:
        try:
            self._cache.put(key, audio)
        except OSError as error:
            log.warning('음성을 저장하지 못했어요: %s', type(error).__name__)


def cache_key(engine: str, voice: str, text: str) -> str:
    return hashlib.sha256('\0'.join([CACHE_VERSION, engine, voice, text]).encode()).hexdigest()


def server_key(server: VoiceServer, voice_id: str, text: str) -> str:
    """같은 id 라도 이름이나 설명이 바뀌면 다른 목소리로 보고 새로 만든다.

    서버가 빠르기나 소리를 다듬을 수 있어서 날짜도 넣는다. 저장한 음성은 그날까지만 쓴다.
    목록에 없어서 어떤 목소리인지 모르면 빈 문자열이고, 음성을 저장하지 않는다.
    """
    voice = server.find(voice_id)
    if not voice or voice.id != voice_id:
        return ''
    return cache_key('server', '\0'.join([voice.id, voice.name, voice.description, time.strftime('%F')]), text)


def reason_of(error: Exception) -> str:
    """직접 만든 오류만 내용을 쓴다. 다른 오류의 문장에는 글이 섞일 수 있다."""
    return str(error) if isinstance(error, (SpeechError, ServerError)) else type(error).__name__
