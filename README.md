# srt-subtitle — 영상 자막(SRT) 만들기·다듬기 스킬

영상 편집할 때마다 AI에게 **"이 대본 SRT로 만들어줘, 한 줄 16자, 두 줄까지, 조사 떼지 말고…"** 를 매번 처음부터 설명하던 일을 Claude Code 스킬 하나로 만들었습니다.

## 왜 만들었나 — 불편 → 해결

| 불편 (매번 겪던 일) | 해결 (스킬이 하는 일) |
|---|---|
| 새 대화마다 자막 규칙(글자 수·줄 수·줄바꿈 방식)을 길게 다시 설명해야 했다 | 규칙을 `SKILL.md`에 고정 → **"자막 만들어줘" 한마디**로 같은 기준 적용 |
| AI가 만든 SRT를 편집 프로그램에 넣으면 **타임코드가 겹치거나 번호가 빠져서** 오류가 났다 | `srt_tool.py fix`가 번호 재정렬·겹침 제거·짧은 블록 늘리기를 자동 처리 |
| 타임코드에 `.`(마침표)를 써서 불러오기가 안 되는 일이 있었다 | `check`가 형식 오류를 잡고, `fix`가 `HH:MM:SS,mmm`으로 다시 씀 |
| 한 줄이 너무 길어서 화면을 가리는데, 눈으로 일일이 세야 했다 | `check --max-chars 16`이 넘는 줄을 목록으로 보여 주고, 0개가 될 때까지 다시 줄바꿈 |
| 싱크가 0.5초 밀렸을 때 모든 타임코드를 손으로 고쳤다 | `fix --shift 0.5` 한 줄로 전체 이동 |
| 다듬다가 원본 자막을 덮어써서 날린 적이 있다 | 항상 `원본이름.fixed.srt`로 따로 저장 |

## 구성

```
.claude/skills/srt-subtitle/
├── SKILL.md              # 이름·설명(발동 조건)·자막 규칙·절차
└── scripts/srt_tool.py   # SRT 검사(check)·교정(fix)·싱크 이동(--shift), 표준 라이브러리만 사용
examples/
├── before.srt            # 문제가 있는 자막 (마침표 타임코드, 번호 누락, 겹침, 긴 줄)
└── after.srt             # 스킬로 다듬은 결과 (check 통과)
```

## 설치

```bash
# 모든 프로젝트에서 쓰려면 (개인 스킬)
cp -r .claude/skills/srt-subtitle ~/.claude/skills/

# 특정 프로젝트에서만 쓰려면 그 프로젝트의 .claude/skills/ 에 복사
```

## 사용 예 (다른 대화에서 한마디로)

- `자막 만들어줘` + 대본 붙여넣기 → SRT 생성 후 자동 검사
- `이 srt 정리해줘 examples/before.srt` → `before.fixed.srt` 생성
- `자막 싱크 0.5초 늦춰줘` → 텍스트는 그대로, 시간만 이동
- `쇼츠용이라 한 줄 12자로` → 규칙 값만 바꿔서 적용

스크립트만 직접 써도 됩니다.

```bash
python .claude/skills/srt-subtitle/scripts/srt_tool.py check examples/before.srt
python .claude/skills/srt-subtitle/scripts/srt_tool.py fix   examples/before.srt --shift 0.5
```

`examples/before.srt` 검사 결과:

```
블록 4개, 전체 길이 00:00:07,000
문제 8개:
  - #1: 타임코드에 마침표(.) 사용 — SRT는 쉼표(,)
  - #1: 글자 수 초과 40자 > 16자
  - #2: 번호가 '3' (→ 2 이어야 함)
  - #2: 너무 짧음 (0.30초 < 0.7초)
  - #2: 앞 블록과 시간이 겹침
  ...
```

`examples/after.srt` 검사 결과: `문제 없음 ✅`
