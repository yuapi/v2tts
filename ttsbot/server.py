"""집 네트워크의 TTS 서버. 쓸 수 있는지 살피고, 목소리 목록과 음성을 받아 온다.

키와 글 내용, 서버가 보낸 오류 문장은 로그와 예외에 넣지 않는다.
"""
import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass

import aiohttp

log = logging.getLogger(__name__)
RECHECK_SECONDS = 30
# 첫 소리가 온 뒤에는 전체 시간을 재지 않는다. 이만큼 아무것도 오지 않을 때만 끊긴 것으로 본다.
IDLE_TIMEOUT = 30
CONNECT_TIMEOUT = 3
SHORT_TIMEOUT = 5
# 목소리는 언제든 늘거나 바뀐다. 읽을 때는 1분, 고를 때는 몇 초만 같은 목록을 쓴다.
LIST_SECONDS = 60
PICK_SECONDS = 5
DESCRIPTION_LIMIT = 40


class ServerError(Exception):
    """메시지에는 상태 번호와 오류 코드만 담는다."""


class UnknownVoice(ServerError):
    pass


class NothingToRead(ServerError):
    """읽을 내용이 없는 글. 다른 엔진으로도 읽지 않는다."""


@dataclass(frozen=True)
class Voice:
    id: str
    name: str
    default: bool = False
    description: str = ''

    @property
    def short_description(self) -> str:
        text = ' '.join(self.description.split())
        return text if len(text) <= DESCRIPTION_LIMIT else text[:DESCRIPTION_LIMIT - 1].rstrip() + '…'

    @property
    def label(self) -> str:
        """사용자에게 보여 줄 말. id 는 넣지 않는다."""
        return f'{self.name} · {self.short_description}' if self.description.strip() else self.name


def error_code(body: bytes) -> str:
    try:
        code = json.loads(body)['error']['code']
        return code if re.fullmatch(r'[a-z0-9_]{1,40}', code) else ''
    except (ValueError, KeyError, TypeError):
        return ''


class VoiceServer:
    def __init__(
        self, url: str, key: str, default_voice: str = '', *, idle: float = IDLE_TIMEOUT, recheck: float = RECHECK_SECONDS,
    ) -> None:
        self._url = url.rstrip('/')
        self._key = key
        self._default = default_voice
        self._idle = idle
        self._recheck = recheck
        self.ready = False
        self._watch: asyncio.Task | None = None
        self._key_refused = False
        self._voices: list[Voice] = []
        self._voices_at = float('-inf')

    def start(self) -> None:
        self._check_after(0)

    async def close(self) -> None:
        self.ready = False
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)

    def _check_after(self, delay: float) -> None:
        """/health 가 준비됐다고 할 때까지 서버를 쓰지 않는다."""
        self.ready = False
        if self._watch is None or self._watch.done():
            self._watch = asyncio.create_task(self._wait_ready(delay))

    async def _wait_ready(self, delay: float) -> None:
        told = False
        while True:
            await asyncio.sleep(delay)
            if await self._healthy():
                self.ready = True
                log.info('목소리 서버를 쓸 수 있어요.')
                return
            if not told:
                log.warning('목소리 서버가 아직 준비되지 않았어요. %g초마다 다시 확인할게요.', self._recheck)
                told = True
            delay = self._recheck

    async def _healthy(self) -> bool:
        try:
            status, body = await self._send('GET', '/health', SHORT_TIMEOUT)
            return status == 200 and json.loads(body).get('ready') is True
        except (aiohttp.ClientError, OSError, ValueError, AttributeError):
            return False

    async def _send(self, method: str, path: str, timeout: float, **kw) -> tuple[int, bytes]:
        limits = aiohttp.ClientTimeout(total=timeout, sock_connect=CONNECT_TIMEOUT)
        async with aiohttp.ClientSession(timeout=limits) as session:
            # 다른 주소로 넘기는 응답을 따라가면 키와 글이 밖으로 나갈 수 있다.
            async with session.request(method, self._url + path, allow_redirects=False, **kw) as response:
                return response.status, await response.read()

    async def _call(self, method: str, path: str, timeout: float, **kw) -> bytes:
        try:
            status, body = await self._send(
                method, path, timeout, headers={'Authorization': f'Bearer {self._key}'}, **kw)
        except (aiohttp.ClientError, OSError) as error:  # TimeoutError 도 OSError 다.
            raise self.lost(error) from None
        self._check(status, body)
        return body

    def lost(self, error: Exception) -> ServerError:
        """연결 문제. 잠시 쓰지 않고 /health 를 다시 확인한다."""
        self._check_after(self._recheck)
        return ServerError(type(error).__name__)

    def _check(self, status: int, body: bytes) -> None:
        if status == 200:
            self._key_refused = False
            return
        code = error_code(body)
        if status == 401 and not self._key_refused:
            self._key_refused = True
            log.error('목소리 서버가 키를 받아 주지 않아요. .env 의 TTS_KEY 를 확인해 주세요.')
        if status == 503:
            self._check_after(0)
        if status == 422:
            raise NothingToRead('http 422')
        if status == 400 and code == 'unknown_voice':
            raise UnknownVoice('http 400 unknown_voice')
        raise ServerError(f'http {status} {code}'.strip())

    async def voices(self, max_age: float = LIST_SECONDS) -> list[Voice]:
        if time.monotonic() - self._voices_at < max_age:
            return self._voices
        body = await self._call('GET', '/v1/audio/voices', SHORT_TIMEOUT)
        try:
            found = [Voice(str(v['id']), str(v['name']), v.get('default') is True, str(v.get('description') or '')) for v in json.loads(body)['voices']]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ServerError('목소리 목록 형식이 달라요') from None
        if found:  # 켜지는 중의 빈 목록은 저장하지 않는다.
            self._voices, self._voices_at = found, time.monotonic()
        return found

    async def voices_soon(self) -> list[Voice]:
        """디스코드 명령용 최신 목록. 지금 받을 수 없으면 비어 있다. 3초 안에 답해야 해서 오래 기다리지 않는다."""
        if self.ready:
            try:
                async with asyncio.timeout(2):
                    return await self.voices(PICK_SECONDS)
            except (ServerError, TimeoutError):
                pass
        return []

    def find(self, voice_id: str) -> Voice | None:
        """마지막으로 받은 목록에서 찾은 목소리. 고르지 않았거나 없어진 목소리면 기본 목소리."""
        by_id = {v.id: v for v in self._voices}
        # 봇에 정해 둔 기본 목소리가 서버에 없으면 서버의 기본 목소리를 쓴다.
        return by_id.get(voice_id) or by_id.get(self._default) or next((v for v in self._voices if v.default), None)

    def gone(self, voice_id: str) -> bool:
        """고른 목소리가 서버 목록에서 사라졌는지. 목록을 모르면 사라졌다고 하지 않는다."""
        return bool(voice_id and self._voices) and all(v.id != voice_id for v in self._voices)

    async def pick(self, voice_id: str, refresh: bool = False) -> str:
        """실제로 쓸 id. 고르지 않았거나 목록에 없으면 기본 목소리, 목록을 모르면 받은 값 그대로."""
        try:
            voices = await self.voices(0 if refresh else LIST_SECONDS)
        except ServerError:
            if not self.ready:
                raise
            return voice_id or self._default
        if not voices:
            return voice_id or self._default
        voice = self.find(voice_id)
        return voice.id if voice else ''

    async def speak(self, text: str, voice_id: str) -> AsyncIterator[bytes]:
        """만드는 대로 오는 24kHz 16비트 모노 PCM. voice_id 가 비어 있으면 서버의 기본 목소리로 만든다.

        중간에 그만두면 연결이 끊겨 서버 대기열에서도 빠진다.
        """
        body = {'input': text, 'stream': True, 'response_format': 'pcm'}
        if voice_id:
            body['voice'] = voice_id
        limits = aiohttp.ClientTimeout(total=None, sock_connect=CONNECT_TIMEOUT, sock_read=self._idle)
        try:
            async with aiohttp.ClientSession(timeout=limits) as session, session.post(
                self._url + '/v1/audio/speech', json=body, allow_redirects=False,
                headers={'Authorization': f'Bearer {self._key}'},
            ) as response:
                self._check(response.status, b'' if response.status == 200 else await response.read())
                async for chunk in response.content.iter_any():
                    yield chunk
        except (aiohttp.ClientError, OSError) as error:
            raise self.lost(error) from None
