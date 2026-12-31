# v2tts

디스코드 채팅을 음성으로 읽어 주는 봇이에요. 친구들끼리 쓰는 서버 한 곳을 위한 것이에요.
VOICEVOX를 쓰던 예전 버전은 `v0.1.0` 브랜치에 있어요.

- `/채널지정`으로 정한 채널에 글이 올라오면, 글 쓴 사람이 있는 음성 채널로 가서 읽어요. 지정은 봇을 다시 켜도 남아요.
- 명령: `/채널지정` `/채널해제`(채널 관리 권한 필요) `/상태` `/퇴장` `/건너뛰기` `/목소리`
- 채팅 내용은 음성으로 바꾸기 위해 Microsoft로 전송돼요. 로그에는 남기지 않아요.
- 만든 음성은 `cache/`에 최대 100MB까지 저장하고 오래 안 쓴 것부터 지워요.

## 설치와 실행

    python3 -m venv .venv
    .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python -m pytest
    .venv/bin/python -m ttsbot

봇 만들기와 토큰 넣기는 [가이드](docs/가이드_디스코드봇만들기_20261231.md)를 봐 주세요.
edge-tts가 막히면 `.env`에서 `TTS_ENGINE=azure`로 바꾸고 Azure 키와 지역을 넣어요.

버전별 변경은 [CHANGELOG](CHANGELOG.md), 브랜치와 커밋 규칙은 [CONTRIBUTING](CONTRIBUTING.md)에 있어요.

## 구조

- `text.py` 읽는 규칙 · `reader.py` 대기열 · `speech.py` 음성 만들기와 저장
- `session.py` 음성 연결과 재연결 · `bot.py` 디스코드 명령 · `prefs.py` 사람별 목소리와 서버별 읽을 채널
