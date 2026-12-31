"""디스코드에 연결하지 않고 메시지 처리와 명령 등록만 확인한다."""
from types import SimpleNamespace as NS

import discord
import pytest

from ttsbot.bot import PERMISSIONS, TTSBot, make_intents, message_text, status_text
from ttsbot.config import Config, load
from ttsbot.prefs import Channels, Prefs
from ttsbot.speech import DEFAULT_VOICE, VOICES


def message(content='안녕', **kw):
    guild = NS(id=1, get_member=lambda i: None, get_role=lambda i: None, get_channel_or_thread=lambda i: None)
    base = dict(
        author=NS(id=7, bot=False, voice=NS(channel=NS(id=50))), webhook_id=None, type=discord.MessageType.default, guild=guild,
        mentions=[], attachments=[], content=content, channel=NS(id=5))
    return NS(**{**base, **kw})


@pytest.fixture
def config(tmp_path):
    return Config(token='', data_dir=tmp_path / 'data', cache_dir=tmp_path / 'cache')


def test_who_is_read():
    assert message_text(message()) == '안녕'
    assert message_text(message(type=discord.MessageType.reply)) == '안녕'
    assert message_text(message(author=NS(id=7, bot=True))) == ''
    assert message_text(message(webhook_id=3)) == ''
    assert message_text(message(type=discord.MessageType.pins_add)) == ''


def test_mention_and_attachment():
    m = message('<@3> 봐', mentions=[NS(id=3, display_name='별명')],
                attachments=[NS(content_type='image/png'), NS(content_type=None)])
    assert message_text(m) == '별명 봐, 사진, 파일'


async def test_only_chosen_channel_with_own_voice(config):
    bot = TTSBot(config)
    got = []
    bot.sessions[1] = NS(reader=NS(submit=lambda *a: got.append(a) or True))
    bot.channels.set(1, 5)
    bot.prefs.set(7, VOICES['인준'], 20)
    await bot.on_message(message('하나'))
    await bot.on_message(message('둘', channel=NS(id=6)))
    await bot.on_message(message('셋', guild=None))
    await bot.on_message(message('넷', author=NS(id=8, bot=False, voice=None)))
    assert [g[:3] for g in got] == [('하나', VOICES['인준'], 20)]
    assert got[0][3].id == 7


async def test_commands_and_least_privilege(config):
    bot = TTSBot(config)
    assert {c.name for c in bot.tree.get_commands()} == {'채널지정', '채널해제', '상태', '퇴장', '건너뛰기', '목소리'}
    for command in bot.tree.get_commands():
        command.to_dict(bot.tree)
    assert PERMISSIONS.value == 1 << 10 | 1 << 20 | 1 << 21  # 채널 보기, 연결, 말하기
    assert {n for n, on in make_intents() if on} >= {'guilds', 'guild_messages', 'voice_states', 'message_content'}
    assert not make_intents().members and not make_intents().presences


def test_prefs_survive_restart(tmp_path):
    path = tmp_path / 'voices.json'
    assert Prefs(path).get(1) == (DEFAULT_VOICE, 8)
    Prefs(path).set(1, voice=VOICES['인준'])
    Prefs(path).set(1, rate=0)
    assert Prefs(path).get(1) == (VOICES['인준'], 0)


def test_secrets_not_shown(tmp_path, monkeypatch):
    monkeypatch.delenv('DISCORD_TOKEN', raising=False)
    path = tmp_path / 'env'
    path.write_text('DISCORD_TOKEN="abc"\nAZURE_SPEECH_KEY=def\n')
    config = load(path)
    assert config.token == 'abc'
    assert 'abc' not in repr(config) and 'def' not in repr(config)


def test_channel_survives_restart(tmp_path):
    path = tmp_path / 'channels.json'
    Channels(path).set(1, 5)
    assert Channels(path).get(1) == 5 and Channels(path).get(2) is None
    assert Channels(path).clear(1) and not Channels(path).clear(1)
    assert Channels(path).get(1) is None


async def test_session_starts_on_first_message(config):
    bot = TTSBot(config)
    await bot.on_message(message())
    assert not bot.sessions  # 채널을 지정하기 전
    bot.channels.set(1, 5)
    await bot.on_message(message(author=NS(id=7, bot=False, voice=None)))
    assert not bot.sessions  # 글쓴이가 음성 채널에 없음
    await bot.on_message(message())
    assert 1 in bot.sessions
    assert await bot.leave(1) and not bot.sessions


async def test_status_explains(config):
    bot = TTSBot(config)
    user = NS(id=7, voice=None)
    assert '/채널지정' in status_text(bot, NS(id=1), user)
    bot.channels.set(1, 5)
    text = status_text(bot, NS(id=1), user)
    assert '<#5>' in text and '음성 채널에 들어가' in text and 'Microsoft' in text
