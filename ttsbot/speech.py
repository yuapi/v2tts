"""글을 디스코드에서 바로 틀 수 있는 Ogg Opus 음성으로 만든다.

Engine 은 글을 압축 음성(mp3)으로 바꾸는 일만 한다. 엔진을 바꿔도 나머지 코드는 그대로다.
오류와 로그에는 글 내용을 넣지 않는다.
"""
import asyncio
import hashlib
import logging
import os
import shutil
from pathlib import Path
from typing import Protocol
from xml.sax.saxutils import escape, quoteattr

import aiohttp
import edge_tts

log = logging.getLogger(__name__)

# 이름은 edge-tts 와 Azure 가 같다.
# 현수(ko-KR-HyunsuMultilingualNeural)는 짧은 글에도 6~18초가 걸릴 때가 많아 뺐다(2026-12-31 측정).
VOICES = {
    '선희': 'ko-KR-SunHiNeural',
    '인준': 'ko-KR-InJoonNeural',
}
DEFAULT_VOICE = VOICES['선희']
DEFAULT_RATE = 8
ATTEMPTS = 2


class SpeechError(Exception):
    """음성을 만들지 못함. 메시지에는 원인의 종류만 담는다."""


class Engine(Protocol):
    name: str

    async def fetch(self, text: str, voice: str, rate: int) -> bytes: ...


class EdgeEngine:
    name = 'edge'

    async def fetch(self, text: str, voice: str, rate: int) -> bytes:
        audio = bytearray()
        async for chunk in edge_tts.Communicate(text, voice, rate=f'{rate:+d}%').stream():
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

    async def fetch(self, text: str, voice: str, rate: int) -> bytes:
        ssml = (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="ko-KR">'
            f'<voice name={quoteattr(voice)}><prosody rate="{rate:+d}%">{escape(text)}</prosody></voice></speak>'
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
    trim = 'silenceremove=start_periods=1:start_threshold=-50dB:start_silence=0.08'
    process = await asyncio.create_subprocess_exec(
        ffmpeg, '-hide_banner', '-loglevel', 'error', '-threads', '1', '-i', 'pipe:0',
        '-af', f'{trim},areverse,{trim},areverse',
        '-ar', '48000', '-ac', '2', '-c:a', 'libopus', '-b:a', '64k', '-frame_duration', '20',
        '-f', 'ogg', 'pipe:1',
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
    def __init__(self, engine: Engine, cache: Cache, *, timeout: float = 10, ffmpeg: str | None = None) -> None:
        self._engine = engine
        self._cache = cache
        self._timeout = timeout
        self._ffmpeg = ffmpeg or find_ffmpeg()

    async def get(self, text: str, voice: str, rate: int) -> bytes:
        key = hashlib.sha256('\0'.join([self._engine.name, voice, str(rate), text]).encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        reason = ''
        for _ in range(ATTEMPTS):
            try:
                async with asyncio.timeout(self._timeout):
                    audio = await to_opus(await self._engine.fetch(text, voice, rate), self._ffmpeg)
                break
            except Exception as error:
                reason = str(error) if isinstance(error, SpeechError) else type(error).__name__
        else:
            raise SpeechError(reason)
        try:
            self._cache.put(key, audio)
        except OSError as error:
            log.warning('음성을 저장하지 못했어요: %s', type(error).__name__)
        return audio
