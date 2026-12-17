"""SRT 자막 검사·교정 도구 (표준 라이브러리만 사용).

사용법:
  python srt_tool.py check 파일.srt [--max-chars 16] [--max-lines 2]
  python srt_tool.py fix   파일.srt [--max-chars 16] [--shift 0.5] [-o 출력.srt]
"""
import argparse
import re
import sys
from pathlib import Path

TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})\s*-->\s*(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})"
)

MIN_DUR = 0.7
MAX_DUR = 6.0
MIN_GAP = 0.05


def to_sec(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")) / 1000


def to_tc(sec):
    sec = max(0.0, sec)
    ms_total = int(round(sec * 1000))
    h, rem = divmod(ms_total, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse(text):
    """SRT 텍스트를 [{'start','end','lines','src_no'}] 로 바꾼다. 번호가 틀려도 읽는다."""
    text = text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    blocks, problems = [], []
    for chunk in re.split(r"\n\s*\n", text.strip()):
        rows = [r for r in chunk.split("\n")]
        tc_idx = next((i for i, r in enumerate(rows) if TIME_RE.search(r)), None)
        if tc_idx is None:
            problems.append(f"타임코드 없는 블록 무시: {rows[0][:30]!r}")
            continue
        g = TIME_RE.search(rows[tc_idx]).groups()
        src_no = rows[0].strip() if tc_idx > 0 else "?"
        lines = [r.strip() for r in rows[tc_idx + 1 :] if r.strip()]
        if not lines:
            problems.append(f"#{src_no}: 내용이 비어 있음")
        blocks.append(
            {
                "start": to_sec(*g[:4]),
                "end": to_sec(*g[4:]),
                "lines": lines,
                "src_no": src_no,
                "raw_tc": rows[tc_idx],
            }
        )
    return blocks, problems


def check(blocks, max_chars, max_lines):
    issues = []
    for i, b in enumerate(blocks, 1):
        tag = f"#{i}"
        if b["src_no"] != str(i):
            issues.append(f"{tag}: 번호가 {b['src_no']!r} (→ {i} 이어야 함)")
        if "." in b["raw_tc"].split("-->")[0][-5:] or "." in b["raw_tc"].split("-->")[1][-5:]:
            issues.append(f"{tag}: 타임코드에 마침표(.) 사용 — SRT는 쉼표(,)")
        dur = b["end"] - b["start"]
        if dur <= 0:
            issues.append(f"{tag}: 끝 시각이 시작보다 빠르거나 같음")
        elif dur < MIN_DUR - 1e-6:
            issues.append(f"{tag}: 너무 짧음 ({dur:.2f}초 < {MIN_DUR}초)")
        elif dur > MAX_DUR + 1e-6:
            issues.append(f"{tag}: 너무 김 ({dur:.2f}초 > {MAX_DUR}초)")
        if i > 1 and b["start"] < blocks[i - 2]["end"]:
            issues.append(f"{tag}: 앞 블록과 시간이 겹침")
        if len(b["lines"]) > max_lines:
            issues.append(f"{tag}: {len(b['lines'])}줄 (최대 {max_lines}줄)")
        for ln in b["lines"]:
            if len(ln) > max_chars:
                issues.append(f"{tag}: 글자 수 초과 {len(ln)}자 > {max_chars}자 — {ln!r}")
    return issues


def fix(blocks, shift):
    blocks = sorted(blocks, key=lambda b: b["start"])
    for b in blocks:
        b["start"] = max(0.0, b["start"] + shift)
        b["end"] = max(0.0, b["end"] + shift)
        if b["end"] - b["start"] < MIN_DUR:
            b["end"] = b["start"] + MIN_DUR
    for prev, cur in zip(blocks, blocks[1:]):
        if prev["end"] > cur["start"] - MIN_GAP:
            prev["end"] = max(prev["start"] + 0.1, cur["start"] - MIN_GAP)
    blocks = [b for b in blocks if b["lines"]]
    for i, b in enumerate(blocks, 1):
        b["src_no"] = str(i)
        b["raw_tc"] = f"{to_tc(b['start'])} --> {to_tc(b['end'])}"
    return blocks


def dump(blocks):
    out = []
    for i, b in enumerate(blocks, 1):
        out.append(f"{i}\n{to_tc(b['start'])} --> {to_tc(b['end'])}\n" + "\n".join(b["lines"]))
    return "\n\n".join(out) + "\n"


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="SRT 자막 검사·교정")
    ap.add_argument("cmd", choices=["check", "fix"])
    ap.add_argument("file")
    ap.add_argument("--max-chars", type=int, default=16)
    ap.add_argument("--max-lines", type=int, default=2)
    ap.add_argument("--shift", type=float, default=0.0, help="초 단위, +늦추기 / -당기기")
    ap.add_argument("-o", "--output")
    a = ap.parse_args()

    path = Path(a.file)
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp949"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        sys.exit("인코딩을 읽을 수 없습니다 (UTF-8 / CP949 아님)")

    blocks, problems = parse(text)

    if a.cmd == "check":
        issues = problems + check(blocks, a.max_chars, a.max_lines)
        total = blocks[-1]["end"] if blocks else 0
        print(f"블록 {len(blocks)}개, 전체 길이 {to_tc(total)}")
        if not issues:
            print("문제 없음 ✅")
            return
        print(f"문제 {len(issues)}개:")
        for s in issues:
            print("  -", s)
        sys.exit(1)

    fixed = fix(blocks, a.shift)
    out = Path(a.output) if a.output else path.with_name(path.stem + ".fixed.srt")
    out.write_text(dump(fixed), encoding="utf-8")
    print(f"저장: {out}  (블록 {len(fixed)}개)")
    remain = check(fixed, a.max_chars, a.max_lines)
    if remain:
        print(f"자동으로 못 고친 문제 {len(remain)}개 (직접 줄바꿈 필요):")
        for s in remain:
            print("  -", s)


if __name__ == "__main__":
    main()
