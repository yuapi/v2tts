"""디스코드 글을 소리 내어 읽을 문장으로 바꾼다. 디스코드 객체를 모르는 순수 함수만 둔다."""
import re
import unicodedata
from collections.abc import Callable

MAX_CHARS = 100
CUT_NOTICE = '이하 생략'

CODE_BLOCK = re.compile(r'```.*?```', re.S)
SPOILER = re.compile(r'\|\|.+?\|\|', re.S)
MASKED_LINK = re.compile(r'\[([^\[\]]+)\]\(\s*<?https?://[^\s)]+[^)]*\)', re.I)
TOKEN = re.compile(
    r'<a?:(?P<emoji>\w+):\d+>'
    r'|<@!?(?P<user>\d+)>'
    r'|<@&(?P<role>\d+)>'
    r'|<#(?P<channel>\d+)>'
    r'|</(?P<command>[^:<>]+):\d+>'
    r'|<t:-?\d+(?::\w)?>'
    r'|(?P<url><?(?:https?://|www\.)[^\s<>]+>?)'
    r'|(?P<everyone>@everyone|@here)',
    re.I,
)
LINE_MARK = re.compile(r'^\s*(?:#{1,3}\s+|-#\s+|>{1,3}\s+|[-*]\s+)', re.M)
PAIRED_MARK = re.compile(r'(\*{1,3}|~~|__)(?=\S)(.+?)(?<=\S)\1', re.S)

# edge-tts 는 자모만 있는 글자를 소리 내지 않아서, 자주 쓰는 것은 읽을 수 있는 말로 바꾼다.
JAMO_WORDS = {
    'ㅇㅇ': '응', 'ㄴㄴ': '노노', 'ㄱㄱ': '고고', 'ㅇㅋ': '오케이', 'ㄷㄷ': '덜덜',
    'ㄱㅅ': '감사', 'ㅈㅅ': '죄송', 'ㅊㅋ': '축하', 'ㅎㅇ': '하이', 'ㅂㅂ': '바이바이',
    'ㅂㅇ': '바이', 'ㅅㄱ': '수고', 'ㄹㅇ': '리얼', 'ㅇㅈ': '인정', 'ㄱㄷ': '기다려',
}
JAMO_RUN = re.compile(r'[ㄱ-ㅣ]+')
LAUGHS = {'ㅋ': '크크', 'ㅎ': '흐흐', 'ㅠ': '흑흑', 'ㅜ': '흑흑'}


def _read_jamo(match: re.Match) -> str:
    """"ㅋㅋㅋㅋ"는 "크크", "ㄴㄴㅋㅋ"는 "노노 크크". 모르는 자모는 소리가 나지 않으니 뺀다."""
    run = re.sub(r'(.)\1{2,}', r'\1\1', match.group())
    if run in JAMO_WORDS:
        return f' {JAMO_WORDS[run]} '
    head = run.rstrip('ㅋㅎㅠㅜ')
    laughs = dict.fromkeys(LAUGHS[c] for c in run[len(head):])
    return f" {' '.join(filter(None, [JAMO_WORDS.get(head), *laughs]))} "


def _shorten(text: str) -> str:
    text = JAMO_RUN.sub(_read_jamo, text)
    text = re.sub(r'([^\d\s])\1{3,}', r'\1\1\1', text)
    # "아하아하아하"처럼 묶음으로 반복되는 것도 줄인다.
    return re.sub(r'([^\d\s]{2,4}?)\1{2,}', r'\1\1', text)


def _is_readable(ch: str) -> bool:
    if 'ㄱ' <= ch <= 'ㅣ':
        return False
    return unicodedata.category(ch)[0] in 'LN' or unicodedata.category(ch) == 'So'


def _count(word: str, unit: str, n: int) -> str:
    return '' if n == 0 else word if n == 1 else f'{word} {n}{unit}'


def speakable(
    content: str,
    *,
    images: int = 0,
    files: int = 0,
    user_name: Callable[[int], str | None] = lambda _id: None,
    role_name: Callable[[int], str | None] = lambda _id: None,
    channel_name: Callable[[int], str | None] = lambda _id: None,
) -> str:
    """읽을 문장을 돌려준다. 읽을 것이 없으면 빈 문자열."""

    def replace(match: re.Match) -> str:
        if match['emoji']:
            return f" {match['emoji'].replace('_', ' ')} "
        if match['user']:
            return f" {user_name(int(match['user'])) or '누군가'} "
        if match['role']:
            return f" {role_name(int(match['role'])) or '역할'} "
        if match['channel']:
            return f" {channel_name(int(match['channel'])) or '채널'} "
        if match['command']:
            return f" {match['command']} "
        if match['url']:
            return ' 링크 '
        if match['everyone']:
            return ' 모두 '
        return ' 시간 '

    text = CODE_BLOCK.sub(' ', content)
    text = SPOILER.sub(' ', text)
    text = MASKED_LINK.sub(r'\1 링크 ', text)
    text = LINE_MARK.sub('', text)
    text = PAIRED_MARK.sub(r'\2', text)
    text = TOKEN.sub(replace, text)
    text = text.replace('`', '').replace('||', ' ')
    text = ''.join(' ' if unicodedata.category(c) == 'Cc' else c for c in text)
    text = ' '.join(_shorten(text).split())

    if not any(map(_is_readable, text)):
        text = ''
    if len(text) > MAX_CHARS:
        text = f'{text[:MAX_CHARS].rstrip()} {CUT_NOTICE}'
    return ', '.join(filter(None, [text, _count('사진', '장', images), _count('파일', '개', files)]))
