"""재생할 소리 하나. 다 만들어지기 전에도 앞부분부터 틀 수 있다."""
import asyncio
import io

import discord
from discord.oggparse import OggStream

# 20ms 짜리 Opus 무음
SILENCE = b'\xf8\xff\xfe'


class Sound:
    """만드는 쪽(이벤트 루프)은 뒤에 붙이기만 하고 재생 스레드는 앞에서부터 읽기만 해서 잠금이 필요 없다."""

    def __init__(self) -> None:
        self.packets: list[bytes] = []
        self.ogg = bytearray()
        self.done = False
        self.error: Exception | None = None
        self.ready = asyncio.Event()  # 첫 소리가 나왔거나, 소리 없이 끝남
        self.maker: asyncio.Task | None = None
        self._parsed = 0

    @classmethod
    def from_ogg(cls, ogg: bytes) -> 'Sound':
        sound = cls()
        sound.add(ogg)
        sound.finish()
        return sound

    @property
    def seconds(self) -> float:
        return len(self.packets) * 0.02

    def add(self, data: bytes) -> None:
        """Ogg 를 받은 만큼 붙인다. 아직 덜 온 페이지는 나머지가 올 때까지 둔다."""
        self.ogg += data
        end = self._parsed
        while len(self.ogg) >= end + 27 and len(self.ogg) >= end + 27 + self.ogg[end + 26]:
            body = end + 27 + self.ogg[end + 26]
            size = body + sum(self.ogg[end + 27:body])
            if len(self.ogg) < size:
                break
            end = size
        pages = io.BytesIO(self.ogg[self._parsed:end])
        self._parsed = end
        self.packets += [
            p for p in OggStream(pages).iter_packets() if not p.startswith((b'OpusHead', b'OpusTags'))]
        if self.packets:
            self.ready.set()

    def finish(self, error: Exception | None = None) -> None:
        self.error = error
        self.done = True
        self.ready.set()

    def stop(self) -> None:
        """더 필요 없으면 만들기를 그만둔다. 서버에 보낸 요청도 끊긴다."""
        if self.maker:
            self.maker.cancel()


class SoundSource(discord.AudioSource):
    def __init__(self, sound: Sound) -> None:
        self._sound = sound
        self._next = 0
        self.reads = 0
        self.gaps = 0

    def read(self) -> bytes:
        """재생 스레드가 20ms 마다 부른다. 여기서 기다리면 밀린 만큼 빠르게 재생되므로 모자라면 무음을 준다."""
        self.reads += 1
        done = self._sound.done  # 개수보다 먼저 봐야 마지막 조각을 놓치지 않는다.
        if self._next < len(self._sound.packets):
            self._next += 1
            return self._sound.packets[self._next - 1]
        if done:
            return b''
        self.gaps += 1
        return SILENCE

    def is_opus(self) -> bool:
        return True
