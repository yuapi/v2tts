# 작업 규칙

## 브랜치 (gitflow)

| 브랜치 | 용도 | 갈라지는 곳 | 합치는 곳 |
|---|---|---|---|
| `main` | 배포된 버전. 릴리스마다 `vX.Y.Z` 태그 | — | — |
| `develop` | 다음 릴리스 통합 | `main` | — |
| `feature/<이름>` | 기능 개발 | `develop` | `develop` |
| `bugfix/<이름>` | 아직 배포 안 된 버그 수정 | `develop` | `develop` |
| `chore/<이름>` | 빌드·문서 | `develop` | `develop` |
| `release/<버전>` | 릴리스 준비 | `develop` | `main` → `develop` 역머지 |
| `hotfix/<버전>` | 배포된 버전 긴급 수정 | `main` | `main` → `develop` 역머지 |

- `v0.1.0` 브랜치는 예전 VOICEVOX 버전 보관용이라 바꾸지 않아요.
- `main`과 `develop`에는 직접 푸시하지 않고 PR로 합쳐요.
- feature·bugfix·chore는 squash, release·hotfix와 역머지는 merge commit으로 합쳐요.
- 합치기 전에 `.venv/bin/python -m pytest`가 통과해야 해요.

## 커밋 메시지

`feat:` `fix:` `chore:` `docs:` `test:` `refactor:` 접두어를 써요. Claude가 만든 커밋에는 실행한 모델 이름으로 `Co-Authored-By` 한 줄을 붙여요.

## 버전

- 기능 추가는 가운데 자리(1.1.0), 버그 수정은 끝자리(1.0.1), 기존 사용법이 깨지는 변경은 첫 자리(2.0.0)를 올려요.
- 릴리스할 때 `ttsbot/__init__.py`의 `__version__`과 `CHANGELOG.md`를 함께 바꾸고 태그를 달아요.
