"""디스코드에 연결하지 않고 메시지 처리와 명령 등록만 확인한다."""
from types import SimpleNamespace as NS

import discord
import pytest

from ttsbot.bot import PERMISSIONS, TTSBot, make_intents, message_text, status_text
from ttsbot.config import Config, load
from ttsbot.prefs import Channels, Prefs
from ttsbot.server import Voice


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
    bot.prefs.set(7, 'id1', 20)
    await bot.on_message(message('하나'))
    await bot.on_message(message('둘', channel=NS(id=6)))
    await bot.on_message(message('셋', guild=None))
    await bot.on_message(message('넷', author=NS(id=8, bot=False, voice=None)))
    assert [g[:3] for g in got] == [('하나', 'id1', 20)]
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
    assert Prefs(path).get(1) == ('', 8)
    Prefs(path).set(1, voice='id1')
    Prefs(path).set(1, rate=0)
    assert Prefs(path).get(1) == ('id1', 0)


def test_secrets_not_shown(tmp_path, monkeypatch):
    monkeypatch.delenv('DISCORD_TOKEN', raising=False)
    path = tmp_path / 'env'
    path.write_text('DISCORD_TOKEN="token-secret"\nAZURE_SPEECH_KEY=azure-secret\nTTS_KEY=server-secret\n')
    config = load(path)
    assert config.token == 'token-secret'
    assert 'token-secret' not in repr(config) and 'azure-secret' not in repr(config)
    assert config.tts_key == 'server-secret' and 'server-secret' not in repr(config)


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


def test_old_edge_voice_becomes_server_default(tmp_path):
    path = tmp_path / 'voices.json'
    path.write_text('{"1": {"voice": "ko-KR-InJoonNeural", "rate": 20}}')
    assert Prefs(path).get(1) == ('', 20)


def reply(**kw):
    sent = []

    async def send(content=None, view=None, **_):
        sent.append((content, view))
    return NS(guild_id=1, user=NS(id=7), response=NS(send_message=send, edit_message=send), **kw), sent


def options(view):
    return [(o.label, o.description, o.value, o.default) for menu in view.children for o in menu.options]


async def test_voice_menu_shows_name_and_saves_id(config):
    config.tts_url, config.tts_key = 'http://127.0.0.1:9', 'k'
    bot = TTSBot(config)
    voices = [Voice('id1', '하나', True, '밝음'), Voice('id2', '두리')]

    async def soon():
        return voices if bot.server.ready else []
    bot.server.voices_soon, bot.server._voices, bot.server.ready = soon, voices, True
    command = bot.tree.get_command('목소리')
    interaction, sent = reply()
    await command.callback(interaction, 20)
    text, view = sent[-1]
    assert '하나 · 밝음, 빠르기 +20%' in text
    assert options(view) == [('하나', '밝음', 'id1', True), ('두리', None, 'id2', False)]

    async def choose(voice_id):
        pick, got = reply(data={'values': [voice_id]})
        await view.children[0].callback(pick)
        return got[-1]
    text, _ = await choose('id2')
    assert bot.prefs.get(7) == ('id2', 20) and '두리' in text and 'id2' not in text
    assert [o[3] for o in options(view)] == [False, True]
    voices.append(Voice('id3', '새로'))
    text, _ = await choose('사라진 id')
    assert bot.prefs.get(7)[0] == 'id2' and '없어졌어요' in text and len(options(view)) == 3
    voices += [Voice(f'x{i}', f'x{i}') for i in range(30)]
    await choose('id1')
    assert [len(menu.options) for menu in view.children] == [25, 8]

    bot.server.ready = False
    assert (await choose('id2'))[0] == '지금은 목소리를 고를 수 없어요.' and bot.prefs.get(7)[0] == 'id1'
    await command.callback(interaction, None)
    text, view = sent[-1]
    assert '선희로 읽어요' in text and '고를 수 없어요' in text and view is None


def test_server_needs_both_url_and_key(config):
    config.tts_url = 'http://127.0.0.1:9'
    assert TTSBot(config).server is None


async def test_gone_voice_is_told_once(config):
    config.tts_url, config.tts_key = 'http://127.0.0.1:9', 'k'
    bot = TTSBot(config)
    bot.sessions[1] = NS(reader=NS(submit=lambda *a: True))
    bot.channels.set(1, 5)
    bot.prefs.set(7, 'old', 0)
    told = []

    async def send(text):
        told.append(text)

    async def voices():
        return bot.server._voices
    author = NS(id=7, bot=False, voice=NS(channel=NS(id=50)), send=send)
    bot.server.voices = voices
    bot.server._voices = [Voice('id1', '하나', True)]
    await bot.on_message(message(author=author))
    assert not told  # 서버를 못 쓰는 동안에는 사라졌다고 하지 않는다
    bot.server.ready = True
    await bot.on_message(message(author=author))
    await bot.on_message(message(author=author))
    assert len(told) == 1 and '다시 골라' in told[0]
    assert bot.prefs.get(7) == ('old', 0) and not Prefs(config.data_dir / 'voices.json').tell_gone_once(7)
    assert '다시 골라' in status_text(bot, NS(id=1), NS(id=7, voice=None))
    bot.prefs.set(7, rate=5)
    assert not bot.prefs.tell_gone_once(7)
    bot.prefs.set(7, 'id1')
    assert '다시 골라' not in status_text(bot, NS(id=1), NS(id=7, voice=None))
    assert bot.prefs.tell_gone_once(7)  # 새로 고른 것이 또 사라지면 다시 알린다
