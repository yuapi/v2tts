"""서버 하나의 대기열. 글을 순서대로 읽고, 앞 글을 읽는 동안 다음 글의 음성을 미리 만든다."""
import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .sound import Sound

log = logging.getLogger(__name__)
QUEUE_LIMIT = 20


@dataclass
class Job:
    text: str = field(repr=False)
    voice: str
    rate: int
    writer: Any = None
    audio: asyncio.Task | None = field(default=None, repr=False)

    def drop(self) -> None:
        """만들던 음성을 그만둔다. 다 만든 음성에는 아무 일도 하지 않는다."""
        if self.audio is None:
            return
        self.audio.cancel()
        if self.audio.done() and not self.audio.cancelled() and not self.audio.exception():
            self.audio.result().stop()


class Reader:
    def __init__(
        self,
        make: Callable[[str, str, int], Awaitable[Sound]],
        arrive: Callable[[Any], Awaitable[None]],
        play: Callable[[Sound], Awaitable[None]],
        limit: int = QUEUE_LIMIT,
    ) -> None:
        self._make = make
        self._arrive = arrive
        self._play = play
        self._limit = limit
        self._waiting: deque[Job] = deque()
        self._wake = asyncio.Event()
        self._current: asyncio.Task | None = None
        self._worker = asyncio.create_task(self._run())

    def submit(self, text: str, voice: str, rate: int, writer: Any = None) -> bool:
        """대기열이 가득 차면 새 글을 버리고 False 를 돌려준다."""
        if len(self._waiting) >= self._limit:
            return False
        self._waiting.append(Job(text, voice, rate, writer))
        self._prepare_next()
        self._wake.set()
        return True

    @property
    def busy(self) -> bool:
        return bool(self._waiting) or (self._current is not None and not self._current.done())

    def skip(self) -> bool:
        """지금 읽는 글만 넘긴다."""
        if self._current is None or self._current.done():
            return False
        self._current.cancel()
        return True

    async def close(self) -> None:
        for job in self._waiting:
            job.drop()
        self._waiting.clear()
        self._worker.cancel()
        tasks = [t for t in (self._current, self._worker) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _prepare(self, job: Job) -> asyncio.Task:
        if job.audio is None:
            job.audio = asyncio.create_task(self._make(job.text, job.voice, job.rate))
            # 기다리는 쪽이 없어진 뒤 실패해도 경고가 남지 않게 결과를 꺼내 둔다.
            job.audio.add_done_callback(lambda t: t.cancelled() or t.exception())
        return job.audio

    def _prepare_next(self) -> None:
        if self._waiting:
            self._prepare(self._waiting[0])

    async def _read(self, job: Job) -> None:
        audio = self._prepare(job)  # 음성을 만드는 동안 글쓴이의 채널로 간다.
        try:
            await self._arrive(job.writer)
            await self._play(await audio)
        finally:
            job.drop()

    async def _run(self) -> None:
        while True:
            while not self._waiting:
                self._wake.clear()
                await self._wake.wait()
            self._current = asyncio.create_task(self._read(self._waiting.popleft()))
            self._prepare_next()
            await asyncio.wait({self._current})
            if not self._current.cancelled() and (error := self._current.exception()):
                log.warning('글 하나를 읽지 못해 건너뛰었어요: %s', type(error).__name__)
