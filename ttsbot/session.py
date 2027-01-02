"""서버 하나의 음성 연결: 글쓴이의 채널로 가서 재생, 끊겼을 때 다시 연결, 빈 채널에서 나가기."""
import asyncio
import logging
import time
from collections.abc import Callable

import discord

from .reader import Reader
from .sound import Sound, SoundSource
from .speech import Speech

log = logging.getLogger(__name__)
CONNECT_TIMEOUT = 20
EMPTY_SECONDS = 60
TICK_SECONDS = 5
# 라이브러리가 스스로 다시 연결할 시간을 준 뒤 새로 연결한다.
STUCK_SECONDS = 60
ENCRYPTION_SECONDS = 5
# 연결이 끊겨 재생 스레드가 이만큼 나아가지 못하면 그 글은 포기한다.
STALL_SECONDS = 30
# discord.py 는 재생을 끝낼 때 무음 5조각(0.1초)을 한꺼번에 보낸다. 바로 이어서 틀면 그만큼 밀려서 빨라진다.
SETTLE_SECONDS = 0.1


class VoiceLink(discord.VoiceClient):
    """사람이 봇을 내보낸 것과 연결이 끊긴 것을 구분한다. 내보냈으면 스스로 다시 들어가지 않는다."""

    removed = False

    @property
    def ready(self) -> bool:
        """종단간 암호화까지 준비됐는지. 그 전에 보낸 소리는 듣는 쪽에서 버려진다."""
        state = self._connection
        return self.is_connected() and (state.dave_protocol_version == 0 or state.can_encrypt)

    async def on_voice_state_update(self, data) -> None:
        if data['channel_id'] is None and not self._connection._expecting_disconnect:
            self.removed = True
        await super().on_voice_state_update(data)


async def open_link(channel: discord.VoiceChannel) -> VoiceLink:
    return await channel.connect(timeout=CONNECT_TIMEOUT, reconnect=True, self_deaf=True, cls=VoiceLink)


async def close_link(link: VoiceLink) -> None:
    try:
        async with asyncio.timeout(10):
            await link.disconnect(force=True)
    except Exception as error:
        log.info('음성 연결을 닫는 중 오류: %s', type(error).__name__)
    finally:
        link.cleanup()


def has_people(channel: discord.VoiceChannel) -> bool:
    # members 는 멤버 캐시에 없는 사람을 빠뜨리므로 voice_states 로 센다.
    for user_id in channel.voice_states:
        member = channel.guild.get_member(user_id)
        if member is None or not member.bot:
            return True
    return False


class CannotRead(Exception):
    """글쓴이의 음성 채널에서 읽을 수 없음."""


def channel_problem(channel) -> str | None:
    """그 음성 채널에서 말할 수 없는 이유. 문제가 없으면 None."""
    if not isinstance(channel, discord.VoiceChannel):
        return '스테이지 채널에서는 읽을 수 없어요. 일반 음성 채널을 써 주세요.'
    me = channel.guild.me
    allowed = channel.permissions_for(me)
    if not (allowed.view_channel and allowed.connect and allowed.speak):
        return '그 음성 채널에서 봇에게 채널 보기, 연결, 말하기 권한이 필요해요.'
    full = channel.user_limit and len(channel.voice_states) >= channel.user_limit
    if full and me.id not in channel.voice_states and not allowed.move_members:
        return '그 음성 채널에 자리가 없어서 들어갈 수 없어요.'
    return None


class Session:
    def __init__(
        self, guild: discord.Guild, speech: Speech, on_end: Callable[['Session'], None], lock: asyncio.Lock,
    ) -> None:
        self.guild = guild
        self.link: VoiceLink | None = None
        self.channel: discord.VoiceChannel | None = None
        self.reader = Reader(speech.get, self.arrive, self.play)
        self._on_end = on_end
        self._lock = lock
        self._closed = False
        self._empty_since: float | None = None
        self._down_since: float | None = None
        self._retry_at = 0.0
        self._failures = 0
        self._play_after = 0.0
        self._arriving: asyncio.Task | None = None
        self._watcher = asyncio.create_task(self._watch())

    async def arrive(self, writer: discord.Member) -> None:
        """글쓴이가 지금 있는 음성 채널로 간다. 읽을 차례가 됐을 때의 위치를 쓴다."""
        # 연결 도중에 끊으면 상태가 꼬이므로, 건너뛰기를 해도 이동은 끝까지 한다.
        self._arriving = asyncio.create_task(self._go_to(writer))
        await asyncio.shield(self._arriving)

    async def _go_to(self, writer: discord.Member) -> None:
        async with self._lock:
            if self._closed:
                return
            if not writer.voice or not writer.voice.channel:
                raise CannotRead
            channel = writer.voice.channel
            connected = self.link is not None and self.link.is_connected()
            if connected and self.link.channel and self.link.channel.id == channel.id:
                return
            if channel_problem(channel):
                raise CannotRead
            if connected:
                await self.link.move_to(channel, timeout=CONNECT_TIMEOUT)
            else:
                old = self.link or self.guild.voice_client
                if old:
                    await close_link(old)
                self.link = await open_link(channel)
            self.channel = channel
            self._empty_since = self._down_since = None

    async def play(self, sound: Sound) -> None:
        source = SoundSource(sound)
        async with asyncio.timeout(STUCK_SECONDS):
            while not self.link.is_connected():
                await asyncio.sleep(0.5)
        link = self.link
        await self._wait_encryption(link)
        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def after(error: Exception | None) -> None:
            if error:
                log.warning('재생 중 오류: %s', type(error).__name__)
            loop.call_soon_threadsafe(done.set)

        await asyncio.sleep(self._play_after - time.monotonic())
        link.play(source, after=after)
        try:
            # 전체 길이를 미리 알 수 없어서, 재생이 나아가고 있는지만 본다.
            while not done.is_set():
                before = source.reads
                try:
                    async with asyncio.timeout(STALL_SECONDS):
                        await done.wait()
                except TimeoutError:
                    if source.reads == before:
                        raise
        finally:
            link.stop()
            self._play_after = time.monotonic() + SETTLE_SECONDS

    async def _wait_encryption(self, link: VoiceLink) -> None:
        try:
            async with asyncio.timeout(ENCRYPTION_SECONDS):
                while not link.ready:
                    await asyncio.sleep(0.05)
        except TimeoutError:
            log.warning('음성 암호화가 준비되지 않아 소리가 안 들릴 수 있어요.')

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._on_end(self)
        if self._watcher is not asyncio.current_task():
            self._watcher.cancel()
            await asyncio.gather(self._watcher, return_exceptions=True)
        await self.reader.close()
        if self.link:
            await close_link(self.link)

    async def _watch(self) -> None:
        while not self._closed:
            await asyncio.sleep(TICK_SECONDS)
            try:
                # 이동·퇴장과 겹치면 새로 만든 연결을 끊을 수 있어서 같은 잠금을 쓴다.
                async with self._lock:
                    if not self._closed:
                        await self.tick(time.monotonic())
            except Exception as error:
                log.warning('음성 연결 확인 중 오류: %s', type(error).__name__)

    async def tick(self, now: float) -> None:
        if self.link is None:
            if not self.reader.busy:
                await self.close()
            return
        if self.link.removed:
            log.info('봇이 음성 채널에서 내보내져서 끝내요.')
            return await self.close()
        connected = self.link.is_connected()
        if connected and self.link.channel:
            self.channel = self.link.channel

        if has_people(self.channel):
            self._empty_since = None
        elif self._empty_since is None:
            self._empty_since = now
        elif now - self._empty_since >= EMPTY_SECONDS:
            log.info('음성 채널에 사람이 없어서 나가요.')
            return await self.close()

        if connected:
            self._down_since = None
            self._failures = 0
            return
        if self._down_since is None:
            self._down_since = now
        gave_up = self.guild.voice_client is not self.link
        if (gave_up or now - self._down_since >= STUCK_SECONDS) and now >= self._retry_at:
            await self._reconnect(now)

    async def _reconnect(self, now: float) -> None:
        log.info('음성 연결이 끊겨서 다시 연결해요.')
        await close_link(self.link)
        try:
            self.link = await open_link(self.channel)
            self._down_since = None
        except (discord.Forbidden, discord.NotFound):
            await self.close()
        except Exception as error:
            self._failures += 1
            self._retry_at = now + min(5 * 2 ** self._failures, 60)
            log.warning('다시 연결하지 못했어요: %s', type(error).__name__)
