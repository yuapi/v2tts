"""설정 읽기. 비밀값을 os.environ 에 넣지 않아 ffmpeg 같은 하위 프로세스로 넘어가지 않는다."""
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_env(path: Path) -> dict[str, str]:
    values = {}
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                values[key.strip()] = value.strip().strip('"\'')
    return values


@dataclass
class Config:
    token: str = field(repr=False)
    engine: str = 'edge'
    tts_url: str = ''
    tts_key: str = field(default='', repr=False)
    tts_default_voice: str = ''
    azure_key: str = field(default='', repr=False)
    azure_region: str = ''
    cache_bytes: int = 100 * 1024 * 1024
    data_dir: Path = ROOT / 'data'
    cache_dir: Path = ROOT / 'cache'


def load(path: Path = ROOT / '.env') -> Config:
    env = {**os.environ, **read_env(path)}
    return Config(
        token=env.get('DISCORD_TOKEN', ''),
        engine=env.get('TTS_ENGINE') or 'edge',
        tts_url=env.get('TTS_URL', ''),
        tts_key=env.get('TTS_KEY', ''),
        tts_default_voice=env.get('TTS_DEFAULT_VOICE', ''),
        azure_key=env.get('AZURE_SPEECH_KEY', ''),
        azure_region=env.get('AZURE_SPEECH_REGION', ''),
        cache_bytes=int(env.get('CACHE_MB') or 100) * 1024 * 1024,
    )
