"""봇을 다시 켜도 남아야 하는 설정: 사람마다 고른 목소리와, 서버마다 정한 읽을 채널."""
import json
from pathlib import Path

from .speech import DEFAULT_RATE


class Store:
    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._data: dict = json.loads(path.read_text('utf-8')) if path.exists() else {}

    def _save(self) -> None:
        temp = self._path.with_suffix('.tmp')
        temp.write_text(json.dumps(self._data, indent=1), 'utf-8')
        temp.replace(self._path)


class Prefs(Store):
    """목소리는 TTS 서버의 id. 비어 있으면 서버의 기본 목소리. 1.1 까지 쓰던 Edge 목소리('voice')는 쓰지 않는다."""

    def get(self, user_id: int) -> tuple[str, int]:
        saved = self._data.get(str(user_id), {})
        return saved.get('voice_id', ''), saved.get('rate', DEFAULT_RATE)

    def set(self, user_id: int, voice: str | None = None, rate: int | None = None) -> tuple[str, int]:
        old_voice, old_rate = self.get(user_id)
        new = (voice or old_voice, old_rate if rate is None else rate)
        self._data[str(user_id)] = {'voice_id': new[0], 'rate': new[1]}
        self._save()
        return new


class Channels(Store):
    def get(self, guild_id: int) -> int | None:
        return self._data.get(str(guild_id))

    def set(self, guild_id: int, channel_id: int) -> None:
        self._data[str(guild_id)] = channel_id
        self._save()

    def clear(self, guild_id: int) -> bool:
        if self._data.pop(str(guild_id), None) is None:
            return False
        self._save()
        return True
