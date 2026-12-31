import pytest

from ttsbot.text import CUT_NOTICE, MAX_CHARS, speakable


@pytest.mark.parametrize('content, expected', [
    ('안녕하세요', '안녕하세요'),
    ('이거 봐 https://example.com/a?b=1 대박', '이거 봐 링크 대박'),
    ('<https://example.com>', '링크'),
    ('[공지](https://example.com) 확인', '공지 링크 확인'),
    ('<:good_job:123456> 최고', 'good job 최고'),
    ('<a:춤:123456>', '춤'),
    ('전 ```py\nprint("비밀")\n``` 후', '전 후'),
    ('범인은 ||집사|| 였어', '범인은 였어'),
    ('||첫 줄\n둘째 줄|| 끝', '끝'),
    ('||https://example.com/비밀||', ''),
    ('ㅋㅋㅋㅋㅋㅋ', '크크'),
    ('ㅋ' * 200, '크크'),
    ('ㅎㅎㅎㅎ', '흐흐'),
    ('ㅋㅎㅋㅎㅋㅎㅋㅎ', '크크 흐흐'),
    ('ㅠㅠㅜㅜ', '흑흑'),
    ('진짜ㅋㅋㅋㅋ웃겨', '진짜 크크 웃겨'),
    ('ㅇㅇ', '응'),
    ('ㄴㄴㅋㅋㅋ', '노노 크크'),
    ('ㅇㅋ', '오케이'),
    ('하하하하하하', '하하하'),
    ('아하아하아하아하', '아하아하'),
    ('와!!!!!!!!', '와!!!'),
    ('1000000원', '1000000원'),
    ('**굵게** ~~취소~~ `코드`', '굵게 취소 코드'),
    ('# 제목\n> 인용', '제목 인용'),
    ('3 * 4 * 5', '3 * 4 * 5'),
    ('@everyone 모여', '모두 모여'),
    ('😀', '😀'),
])
def test_rules(content, expected):
    assert speakable(content) == expected


@pytest.mark.parametrize('content', ['', '   ', '...', '?', 'ㅁㄴㅇㄹ', '```코드만```', '||스포일러만||', '\u200b'])
def test_nothing_to_read(content):
    assert speakable(content) == ''


def test_names():
    text = speakable(
        '<@1> <@!2> <@&3> <#4> <@9>',
        user_name={1: '철수', 2: '영희'}.get, role_name={3: '운영진'}.get, channel_name={4: '잡담'}.get,
    )
    assert text == '철수 영희 운영진 잡담 누군가'


def test_attachments():
    assert speakable('', images=1) == '사진'
    assert speakable('', files=1) == '파일'
    assert speakable('이거', images=3, files=2) == '이거, 사진 3장, 파일 2개'


def test_length_limit():
    words = ''.join(chr(0xAC00 + i) for i in range(MAX_CHARS + 1))
    assert speakable(words[:MAX_CHARS]) == words[:MAX_CHARS]
    assert speakable(words) == f'{words[:MAX_CHARS]} {CUT_NOTICE}'
    assert speakable(words, images=1).endswith(f'{CUT_NOTICE}, 사진')
