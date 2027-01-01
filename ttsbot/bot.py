import asyncio
import logging
import signal

import discord
from discord import app_commands

from . import __version__
from .config import Config, load
from .prefs import Channels, Prefs
from .server import ServerError, Voice, VoiceServer
from .session import Session, channel_problem
from .speech import Cache, Speech, make_engine
from .text import speakable

log = logging.getLogger(__name__)
PRIVACY = '채팅 내용은 음성으로 바꾸기 위해 Microsoft로 전송돼요.'
PRIVACY_SERVER = '채팅 내용은 음성으로 바꾸기 위해 집 TTS 서버로 보내고, 서버가 안 되면 Microsoft로 전송돼요.'
VOICE_GONE = '전에 고른 목소리가 없어져서 기본 목소리로 읽고 있어요. `/목소리`에서 다시 골라 주세요.'
NO_VOICES = '지금은 목소리를 고를 수 없어요.'
PERMISSIONS = discord.Permissions(view_channel=True, connect=True, speak=True)


def make_intents() -> discord.Intents:
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.voice_states = True
    intents.message_content = True
    return intents


def message_text(message: discord.Message) -> str:
    """메시지에서 읽을 문장을 만든다. 읽지 않을 메시지면 빈 문자열."""
    if message.author.bot or message.webhook_id:
        return ''
    if message.type not in (discord.MessageType.default, discord.MessageType.reply):
        return ''
    guild = message.guild
    names = {user.id: user.display_name for user in message.mentions}

    def user_name(user_id: int) -> str | None:
        member = guild.get_member(user_id)
        return names.get(user_id) or (member and member.display_name)

    def role_name(role_id: int) -> str | None:
        role = guild.get_role(role_id)
        return role and role.name

    def channel_name(channel_id: int) -> str | None:
        channel = guild.get_channel_or_thread(channel_id)
        return channel and channel.name

    images = sum((a.content_type or '').startswith('image/') for a in message.attachments)
    return speakable(
        message.content, images=images, files=len(message.attachments) - images,
        user_name=user_name, role_name=role_name, channel_name=channel_name,
    )


class TTSBot(discord.Client):
    def __init__(self, config: Config) -> None:
        super().__init__(
            intents=make_intents(), max_messages=None, chunk_guilds_at_startup=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.tree = app_commands.CommandTree(self)
        self.prefs = Prefs(config.data_dir / 'voices.json')
        self.channels = Channels(config.data_dir / 'channels.json')
        engine = make_engine(config.engine, config.azure_key, config.azure_region)
        self.server = None
        if config.tts_url and config.tts_key:
            self.server = VoiceServer(config.tts_url, config.tts_key, config.tts_default_voice)
        if config.tts_url and not config.tts_key:
            log.warning('.env 에 TTS_KEY 가 없어서 목소리 서버를 쓰지 않아요.')
        self.privacy = PRIVACY_SERVER if self.server else PRIVACY
        self.speech = Speech(engine, Cache(config.cache_dir, config.cache_bytes), self.server)
        self.sessions: dict[int, Session] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        add_commands(self)

    def lock(self, guild_id: int) -> asyncio.Lock:
        return self._locks.setdefault(guild_id, asyncio.Lock())

    async def setup_hook(self) -> None:
        if self.server:
            self.server.start()
        await self.tree.sync()

    async def on_ready(self) -> None:
        log.info('디스코드에 연결했어요. v%s, 서버 %d곳', __version__, len(self.guilds))
        if not self.guilds:
            log.info('초대 링크: %s', discord.utils.oauth_url(self.application_id, permissions=PERMISSIONS))

    async def on_message(self, message: discord.Message) -> None:
        guild = message.guild
        if not guild or message.channel.id != self.channels.get(guild.id):
            return
        text = message_text(message)
        # 글쓴이가 음성 채널에 없으면 갈 곳이 없으니 읽지 않는다.
        if not text or not message.author.voice or not message.author.voice.channel:
            return
        session = self.sessions.get(guild.id)
        if not session:
            session = self.sessions[guild.id] = Session(guild, self.speech, self._forget, self.lock(guild.id))
        voice, rate = self.prefs.get(message.author.id)
        if not session.reader.submit(text, voice, rate, message.author):
            log.info('대기열이 가득 차서 새 글을 버렸어요.')
        await self._tell_if_gone(message.author, voice)

    async def _tell_if_gone(self, user: discord.Member, voice: str) -> None:
        """채널에 글을 쓸 권한을 받지 않으므로 개인 메시지로 알린다. 못 보내도 /상태 와 /목소리 에는 나온다."""
        if not voice or not self.server or not self.server.ready:
            return
        try:
            await self.server.voices()
        except ServerError:
            return
        if self.server.gone(voice) and self.prefs.tell_gone_once(user.id):
            try:
                await user.send(VOICE_GONE)
            except discord.HTTPException as error:
                log.info('목소리가 없어졌다는 안내를 보내지 못했어요: %s', type(error).__name__)

    def _forget(self, session: Session) -> None:
        for guild_id, current in list(self.sessions.items()):
            if current is session:
                del self.sessions[guild_id]

    async def leave(self, guild_id: int) -> bool:
        async with self.lock(guild_id):
            session = self.sessions.get(guild_id)
            if not session:
                return False
            await session.close()
            return True

    async def close(self) -> None:
        for guild_id in list(self.sessions):
            await self.leave(guild_id)
        if self.server:
            await self.server.close()
        await super().close()


def voice_label(bot: TTSBot, voice_id: str) -> str:
    """지금 실제로 읽는 목소리. 서버를 못 쓰면 고른 것과 상관없이 선희다."""
    if not bot.server:
        return '선희'
    found = bot.server.find(voice_id)
    name = found.label if found else '고른 목소리' if voice_id else '기본 목소리'
    return name if bot.server.ready else f'{name}(지금은 목소리 서버가 안 돼서 선희로 읽어요)'


def gone_note(bot: TTSBot, voice_id: str) -> str:
    return f'\n{VOICE_GONE}' if bot.server and bot.server.ready and bot.server.gone(voice_id) else ''


def status_text(bot: TTSBot, guild: discord.Guild, user: discord.Member) -> str:
    channel_id = bot.channels.get(guild.id)
    voice, rate = bot.prefs.get(user.id)
    if not channel_id:
        note = '`/채널지정`으로 읽을 채널을 먼저 정해 주세요.'
    elif not user.voice or not user.voice.channel:
        note = '음성 채널에 들어가 있어야 글을 읽어 줘요.'
    else:
        note = channel_problem(user.voice.channel) or '지금 글을 쓰면 읽어 줄 수 있어요.'
    return '\n'.join([
        f'읽을 채널: {f"<#{channel_id}>" if channel_id else "없음"}',
        f'내 목소리: {voice_label(bot, voice)}, 빠르기 {rate:+d}%{gone_note(bot, voice)}',
        note,
        bot.privacy,
    ])


def voice_text(bot: TTSBot, user_id: int) -> str:
    voice, rate = bot.prefs.get(user_id)
    return f'내 목소리: {voice_label(bot, voice)}, 빠르기 {rate:+d}%{gone_note(bot, voice)}'


class VoiceMenu(discord.ui.View):
    """목소리 선택 메뉴. 열 때마다 서버에서 받은 목록으로 만든다.

    자동완성은 디스코드 앱이 목록을 그리지 못하고 빈칸으로 남는 일이 있어서 쓰지 않는다.
    """

    def __init__(self, bot: TTSBot, voices: list[Voice], opened: discord.Interaction) -> None:
        super().__init__(timeout=600)
        self._bot = bot
        self._opened = opened
        self._fill(voices, opened.user.id)

    def _fill(self, voices: list[Voice], user_id: int) -> None:
        self.clear_items()
        using = self._bot.server.find(self._bot.prefs.get(user_id)[0])
        # 메뉴 하나에 25개, 메시지 하나에 메뉴 5개까지 넣을 수 있다.
        for start in range(0, min(len(voices), 125), 25):
            menu = discord.ui.Select(placeholder='목소리를 골라 주세요', options=[
                discord.SelectOption(
                    label=v.name[:100], value=v.id, description=v.short_description or None,
                    default=using is not None and v.id == using.id)
                for v in voices[start:start + 25]])
            menu.callback = self._choose
            self.add_item(menu)

    async def _choose(self, interaction: discord.Interaction) -> None:
        chosen = interaction.data['values'][0]
        voices = await self._bot.server.voices_soon()
        if not voices:
            await interaction.response.edit_message(content=NO_VOICES)
            return
        if any(v.id == chosen for v in voices):
            self._bot.prefs.set(interaction.user.id, chosen)
            text = f'바꿨어요. {voice_text(self._bot, interaction.user.id)}'
        else:
            text = '그 목소리는 방금 없어졌어요. 다시 골라 주세요.'
        self._fill(voices, interaction.user.id)
        await interaction.response.edit_message(content=text, view=self)

    async def on_timeout(self) -> None:
        try:
            await self._opened.edit_original_response(view=None)
        except discord.HTTPException:
            pass


def add_commands(bot: TTSBot) -> None:
    tree = bot.tree

    @tree.command(name='채널지정', description='글을 읽어 줄 채널을 정하고 읽기를 시작해요.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.rename(channel='채널')
    @app_commands.describe(channel='읽을 채널. 비워 두면 지금 이 채널이에요.')
    async def set_channel(
        interaction: discord.Interaction, channel: discord.TextChannel | discord.VoiceChannel | None = None,
    ) -> None:
        target = channel or interaction.channel
        if not target.permissions_for(interaction.guild.me).view_channel:
            await interaction.response.send_message('그 채널에서 봇에게 채널 보기 권한이 필요해요.', ephemeral=True)
            return
        bot.channels.set(interaction.guild_id, target.id)
        await interaction.response.send_message(
            f'이제 {target.mention}에 올라오는 글을, 글 쓴 사람이 있는 음성 채널로 가서 읽을게요.\n{bot.privacy}')

    @tree.command(name='채널해제', description='읽을 채널 지정을 풀고 음성 채널에서 나가요.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    async def unset_channel(interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        cleared = bot.channels.clear(interaction.guild_id)
        await bot.leave(interaction.guild_id)
        await interaction.followup.send('이제 글을 읽지 않을게요.' if cleared else '지정된 채널이 없어요.')

    @tree.command(name='상태', description='읽을 채널과 내 목소리를 확인하고, 안 읽히는 이유를 알려줘요.')
    @app_commands.guild_only()
    async def status(interaction: discord.Interaction) -> None:
        if bot.server:
            await bot.server.voices_soon()
        await interaction.response.send_message(status_text(bot, interaction.guild, interaction.user), ephemeral=True)

    @tree.command(name='퇴장', description='읽기를 멈추고 음성 채널에서 나가요.')
    @app_commands.guild_only()
    async def leave(interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        left = await bot.leave(interaction.guild_id)
        await interaction.followup.send('읽기를 멈추고 나왔어요. 새 글이 올라오면 다시 들어와요.' if left else '지금 들어가 있는 음성 채널이 없어요.')

    @tree.command(name='건너뛰기', description='지금 읽는 글만 넘겨요.')
    @app_commands.guild_only()
    async def skip(interaction: discord.Interaction) -> None:
        session = bot.sessions.get(interaction.guild_id)
        skipped = session is not None and session.reader.skip()
        await interaction.response.send_message(
            '지금 읽던 글을 넘겼어요.' if skipped else '지금 읽고 있는 글이 없어요.', ephemeral=not skipped)

    @tree.command(name='목소리', description='내 글을 읽을 목소리와 빠르기를 골라요.')
    @app_commands.guild_only()
    @app_commands.rename(rate='빠르기')
    @app_commands.describe(rate='빠르기(%). 0이 보통, 기본은 8이에요. 목소리는 명령을 보내면 고를 수 있어요.')
    async def voice(interaction: discord.Interaction, rate: app_commands.Range[int, -50, 100] | None = None) -> None:
        voices = await bot.server.voices_soon() if bot.server else []
        if rate is not None:
            bot.prefs.set(interaction.user.id, rate=rate)
        text = voice_text(bot, interaction.user.id)
        if not voices:
            await interaction.response.send_message(f'{text}\n{NO_VOICES}', ephemeral=True)
            return
        menu = VoiceMenu(bot, voices, interaction)
        await interaction.response.send_message(text, view=menu, ephemeral=True)
        log.info('목소리 메뉴를 보냈어요. 목소리 %d개', len(voices))

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        cause = getattr(error, 'original', error)
        log.warning('명령 처리 중 오류: %s', type(cause).__name__)
        send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
        await send('명령을 처리하지 못했어요. 잠시 뒤 다시 해 주세요.', ephemeral=True)


async def run(config: Config) -> None:
    async with TTSBot(config) as bot:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(bot.close()))
        await bot.start(config.token)


def main() -> None:
    # INFO 보다 자세한 로그에는 디스코드가 보낸 원문이 섞일 수 있어서 켜지 않는다.
    discord.utils.setup_logging(level=logging.INFO)
    config = load()
    if not config.token:
        raise SystemExit('.env 에 DISCORD_TOKEN 을 넣어 주세요.')
    try:
        asyncio.run(run(config))
    except discord.LoginFailure:
        raise SystemExit('봇 토큰이 올바르지 않아요. .env 의 DISCORD_TOKEN 을 확인해 주세요.') from None
    except discord.PrivilegedIntentsRequired:
        raise SystemExit('개발자 페이지의 Bot 메뉴에서 Message Content Intent 를 켜 주세요.') from None
