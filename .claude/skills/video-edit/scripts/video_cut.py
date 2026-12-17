"""영상 컷편집 도구: 머뭇거림·반복·씹힘·NG 컷 + 1.1배속 + 잡음 제거 + 자막.

1단계 analyze : 음성을 받아쓰고(단어별 시각) 잘라낼 곳을 찾아 plan.json / cuts.md 로 저장
2단계 render  : plan.json 대로 잘라 붙이고, 배속·잡음 제거·음량 정리 후 mp4 + srt 출력

  python video_cut.py analyze 원본.mp4 [--model small]
  python video_cut.py render  원본.mp4 [--speed 1.1]

render 전에 plan.json 의 words[*].cut 값을 null 로 바꾸면 그 단어는 살리고,
이유 문자열을 넣으면 그 단어를 자른다. (cuts.md 를 보고 판단)
"""
import argparse
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import srt_tool  # noqa: E402

# ── 판단 기준 ────────────────────────────────────────────────
STRONG_FILLERS = {"음", "어", "으", "아", "에", "흠", "엄", "응", "으음", "어음", "음어", "아음"}
WEAK_FILLERS = {"그", "저", "저기", "뭐", "막"}          # 앞뒤로 쉼이 있을 때만 머뭇거림
NG_CUE = re.compile(r"(다시\s*(할게요|하겠습니다|갈게요|찍을게요|할께요|해볼게요|할게|간다)|다시다시|잠깐만?요?|아\s*틀렸|틀렸다|엔지|NG|컷)")
SENT_END = re.compile(r"[.?!]$")
COMPLETE_END = re.compile(r"(다|요|죠|까|네|지|래|게)[.?!]?$")
# whisper 가 '음/어' 를 지우지 않고 받아쓰도록 유도하는 문장
DISFLUENT_PROMPT = "음, 어, 그, 저기... 아 다시 할게요. 음 그러니까 어 이게, 그 그래서 저 저는"


def norm(tok):
    return re.sub(r"[\s.,!?~…\-·'\"“”‘’]", "", tok)


def collapse(tok):
    return re.sub(r"(.)\1+", r"\1", tok)


# ── ffmpeg 찾기 ─────────────────────────────────────────────
def find_bin(name):
    p = shutil.which(name)
    if p:
        return p
    la = os.environ.get("LOCALAPPDATA", "")
    pats = [
        os.path.join(la, "Microsoft", "WinGet", "Links", name + ".exe"),
        os.path.join(la, "Microsoft", "WinGet", "Packages", "Gyan.FFmpeg*", "**", "bin", name + ".exe"),
        os.path.join("C:\\", "ffmpeg", "**", "bin", name + ".exe"),
    ]
    for pat in pats:
        hits = glob.glob(pat, recursive=True)
        if hits:
            return hits[0]
    sys.exit(f"{name} 를 찾을 수 없습니다. 설치: winget install Gyan.FFmpeg (설치 후 터미널을 새로 여세요)")


def probe(src):
    out = subprocess.run(
        [find_bin("ffprobe"), "-v", "error", "-show_entries",
         "stream=codec_type,avg_frame_rate,r_frame_rate:format=duration", "-of", "json", str(src)],
        capture_output=True, text=True, encoding="utf-8",
    )
    info = json.loads(out.stdout or "{}")
    dur = float(info.get("format", {}).get("duration", 0) or 0)
    fps, has_audio = 30.0, False
    for s in info.get("streams", []):
        if s.get("codec_type") == "audio":
            has_audio = True
        if s.get("codec_type") == "video":
            for key in ("avg_frame_rate", "r_frame_rate"):
                num, _, den = (s.get(key) or "0/0").partition("/")
                try:
                    f = float(num) / float(den or 1)
                except (ValueError, ZeroDivisionError):
                    f = 0
                if 1 <= f <= 120:
                    fps = f
                    break
    if not has_audio:
        sys.exit("오디오 트랙이 없는 영상입니다.")
    return dur, fps


# ── 받아쓰기 ─────────────────────────────────────────────────
def transcribe(src, workdir, model_name):
    wav = workdir / "audio.wav"
    subprocess.run([find_bin("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src), "-vn", "-ac", "1", "-ar", "16000", str(wav)], check=True)
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        sys.exit("faster-whisper 가 없습니다. 설치: pip install faster-whisper")
    print(f"받아쓰는 중... (모델 {model_name}, 처음엔 모델 내려받기 때문에 오래 걸림)")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    import wave
    import numpy as np
    with wave.open(str(wav), "rb") as wf:   # PyAV 를 거치지 않고 직접 읽는다 (버전 충돌 방지)
        audio = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    segments, _ = model.transcribe(
        audio, language="ko", word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 300},
        initial_prompt=DISFLUENT_PROMPT, condition_on_previous_text=False,
    )
    words = []
    for seg in segments:
        for w in seg.words or []:
            words.append({"start": round(w.start, 3), "end": round(w.end, 3),
                          "word": w.word, "prob": round(w.probability, 3), "cut": None})
    return words


# ── 잘라낼 곳 찾기 ───────────────────────────────────────────
def detect(words, mumble_prob=0.35):
    # 1) 단어 하나만 보고 판단: 머뭇거림, 씹힘
    for i, w in enumerate(words):
        n = norm(w["word"])
        c = collapse(n)
        gb = w["start"] - words[i - 1]["end"] if i else 9
        ga = words[i + 1]["start"] - w["end"] if i + 1 < len(words) else 9
        if not n:
            w["cut"] = "잡음/빈 소리"
        elif n in STRONG_FILLERS or c in STRONG_FILLERS:
            w["cut"] = "머뭇거림(음·어)"
        elif n in WEAK_FILLERS and max(gb, ga) >= 0.25:
            w["cut"] = "머뭇거림(그·저)"
        elif w["word"].strip().endswith("-"):
            w["cut"] = "말 씹힘"
        elif w["prob"] < mumble_prob and (w["end"] - w["start"]) < 0.35:
            w["cut"] = "말 씹힘(발음 뭉개짐)"

    # 2) 바로 이어지는 반복·더듬음
    keep = [i for i, w in enumerate(words) if not w["cut"]]
    for k in (4, 3, 2):                                   # "그래서 우리가 그래서 우리가"
        for p in range(len(keep) - 2 * k + 1):
            a = [norm(words[x]["word"]) for x in keep[p:p + k]]
            b = [norm(words[x]["word"]) for x in keep[p + k:p + 2 * k]]
            if a == b and not any(words[x]["cut"] for x in keep[p:p + 2 * k]):
                for x in keep[p:p + k]:
                    words[x]["cut"] = "같은 말 반복"
    keep = [i for i, w in enumerate(words) if not w["cut"]]
    for a, b in zip(keep, keep[1:]):
        na, nb = norm(words[a]["word"]), norm(words[b]["word"])
        gap = words[b]["start"] - words[a]["end"]
        if na == nb:
            words[a]["cut"] = "같은 말 반복"
        elif len(na) == 1 and len(nb) > 1 and nb.startswith(na) and (gap >= 0.12 or words[a]["prob"] < 0.6):
            words[a]["cut"] = "말 씹힘(더듬음)"

    # 3) 문장 단위: 틀려서 다시 말한 부분(NG)은 마지막 테이크만 남긴다
    phrases, cur = [], []
    keep = [i for i, w in enumerate(words) if not w["cut"]]
    for idx in keep:
        if cur and (words[idx]["start"] - words[cur[-1]]["end"] >= 0.5 or SENT_END.search(words[cur[-1]]["word"].strip())):
            phrases.append(cur)
            cur = []
        cur.append(idx)
    if cur:
        phrases.append(cur)
    text = ["".join(norm(words[x]["word"]) for x in ph) for ph in phrases]
    raw_end = [words[ph[-1]]["word"].strip() for ph in phrases]

    def cut_phrase(pi, reason):
        for x in phrases[pi]:
            if not words[x]["cut"]:
                words[x]["cut"] = reason

    for pi, t in enumerate(text):
        if len(t) <= 14 and NG_CUE.search(t):
            cut_phrase(pi, "NG 멘트(다시 할게요 등)")
            if pi > 0:
                cut_phrase(pi - 1, "NG 재촬영(틀린 말)")
    for i in range(len(phrases)):
        a = text[i]
        if len(a) < 4:
            continue
        complete = bool(COMPLETE_END.search(raw_end[i]))
        for j in range(i + 1, min(i + 4, len(phrases))):
            b = text[j]
            head = SequenceMatcher(None, a[:6], b[:6]).ratio()
            body = SequenceMatcher(None, a, b[:len(a)]).ratio()
            if head >= 0.6 and (body >= 0.85 or (not complete and body >= 0.6)):
                for k in range(i, j):
                    cut_phrase(k, "NG 재촬영(같은 문장 다시 말함)")
                break
    return words


# ── 남길 구간 계산 ───────────────────────────────────────────
def keep_intervals(words, fps, duration, pad_pre=0.10, pad_post=0.12, merge_gap=0.35):
    iv, cur, last_kept, cut_between = [], None, None, False
    prev_cut_end = 0.0
    for w in words:
        if w["cut"]:
            cut_between = True
            if cur:   # 잘린 단어 직전에서 끝낸다
                cur[1] = min(cur[1], w["start"])
            prev_cut_end = w["end"]
            continue
        if cur and not cut_between and w["start"] - last_kept["end"] <= merge_gap:
            cur[1] = w["end"] + pad_post
        else:
            if cur:
                iv.append(cur)
            s = w["start"] - pad_pre
            if cut_between:
                s = max(s, prev_cut_end)
            cur = [s, w["end"] + pad_post]
        last_kept, cut_between = w, False
    if cur:
        iv.append(cur)
    # 프레임 격자에 맞춰 영상·음성 길이를 똑같이 (싱크 밀림 방지)
    snapped = []
    for s, e in iv:
        s = max(0.0, round(s * fps) / fps)
        e = min(duration or e, round(e * fps) / fps)
        if e - s < 1 / fps:
            continue
        if snapped and s <= snapped[-1][1]:
            snapped[-1][1] = max(snapped[-1][1], e)
        else:
            snapped.append([s, e])
    return snapped


def fmt(t):
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:04.1f}"


def write_report(plan, iv, path):
    words, dur, speed = plan["words"], plan["duration"], plan.get("speed", 1.1)
    kept = sum(e - s for s, e in iv)
    rows, run = [], None
    for w in words:
        if w["cut"] and run and run["reason"] == w["cut"] and w["start"] - run["end"] < 1.0:
            run["end"], run["text"] = w["end"], run["text"] + w["word"]
        elif w["cut"]:
            run = {"start": w["start"], "end": w["end"], "reason": w["cut"], "text": w["word"]}
            rows.append(run)
        else:
            run = None
    counts = {}
    for r in rows:
        counts[r["reason"]] = counts.get(r["reason"], 0) + 1
    lines = [
        "# 컷 리스트", "",
        f"- 원본 길이: {fmt(dur)}",
        f"- 말 남는 길이: {fmt(kept)}  (침묵·머뭇거림 제거 후)",
        f"- {speed}배속 후 예상 길이: **{fmt(kept / speed)}**  (원본 대비 {100 * (1 - kept / speed / dur):.0f}% 짧아짐)" if dur else "",
        f"- 남는 조각 수: {len(iv)}", "",
        "| 이유 | 횟수 |", "|---|---|",
        *[f"| {k} | {v} |" for k, v in sorted(counts.items(), key=lambda x: -x[1])],
        "", "| 시각 | 이유 | 잘리는 말 |", "|---|---|---|",
        *[f"| {fmt(r['start'])}–{fmt(r['end'])} | {r['reason']} | {r['text'].strip()} |" for r in rows],
        "", "살리고 싶은 줄이 있으면 plan.json 에서 해당 단어의 \"cut\" 을 null 로 바꾸고 render 하세요.",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


# ── 자막 ─────────────────────────────────────────────────────
def build_srt(words, iv, speed, max_chars, out):
    offsets, acc = [], 0.0
    for s, e in iv:
        offsets.append(acc)
        acc += e - s

    def remap(t):
        for (s, e), off in zip(iv, offsets):
            if s - 0.01 <= t <= e + 0.01:
                return (off + min(max(t, s), e) - s) / speed
        return None

    toks = []
    for w in words:
        if w["cut"]:
            continue
        a, b = remap(w["start"]), remap(w["end"])
        if a is None or b is None:
            continue
        toks.append((a, b, w["word"].strip()))

    blocks, lines, line, bstart, last_end = [], [], "", None, None

    def flush():
        nonlocal lines, line, bstart
        if line:
            lines.append(line)
        if lines:
            blocks.append({"start": bstart, "end": last_end,
                           "lines": [re.sub(r"\.$", "", l) for l in lines], "src_no": "", "raw_tc": ""})
        lines, line, bstart = [], "", None

    for a, b, t in toks:
        if bstart is not None and a - last_end > 0.6:
            flush()
        cand = (line + " " + t).strip()
        if line and len(cand) > max_chars:
            if lines:            # 이미 두 줄이 찼으면 블록을 넘긴다
                flush()
            else:
                lines.append(line)
            line = t
        else:
            line = cand
        if bstart is None:
            bstart = a
        last_end = b
        if SENT_END.search(t):
            flush()
    flush()
    blocks = srt_tool.fix(blocks, 0.0)
    out.write_text(srt_tool.dump(blocks), encoding="utf-8")
    return srt_tool.check(blocks, max_chars, 2)


# ── 렌더링 ───────────────────────────────────────────────────
def render(src, plan, iv, speed, out, denoise=True, crf=18):
    fps = plan["fps"]
    expr = "+".join(f"between(t,{s:.3f},{e:.3f})" for s, e in iv)
    # 저역 웅웅거림(80Hz↓)·고역 치찰 잡음 컷 → 배경 잡음 학습 제거 → 말 없는 틈의 잡음을 게이트로 눌러 줌
    afx = ["highpass=f=80", "lowpass=f=14000", "afftdn=nr=20:nf=-40:tn=1",
           "agate=threshold=0.01:ratio=3:range=0.1:attack=5:release=200"] if denoise else []
    afx += [f"atempo={speed}", "loudnorm=I=-14:TP=-1.5:LRA=11", "aresample=48000"]
    graph = (
        f"[0:v]fps={fps:.6f},select='{expr}',setpts=N/FRAME_RATE/TB/{speed},fps={fps:.6f}[v];\n"
        f"[0:a]aselect='{expr}',asetpts=N/SR/TB,{','.join(afx)}[a]"
    )
    script = out.with_suffix(".filter.txt")
    script.write_text(graph, encoding="utf-8")
    tail = ["-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
    base = [find_bin("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error", "-stats", "-i", str(src)]
    for opt in (["-/filter_complex", str(script)], ["-filter_complex_script", str(script)]):
        r = subprocess.run(base + opt + tail, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0:
            script.unlink(missing_ok=True)
            return
        if "Unrecognized option" not in r.stderr and "not found" not in r.stderr:
            break
    sys.exit("ffmpeg 렌더링 실패:\n" + r.stderr[-2000:])


# ── 진입점 ───────────────────────────────────────────────────
def main():
    sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="영상 컷편집 (머뭇거림·반복·씹힘·NG 컷, 배속, 잡음 제거, 자막)")
    ap.add_argument("cmd", choices=["analyze", "render"])
    ap.add_argument("video")
    ap.add_argument("--model", default="small", help="whisper 모델: small(빠름) / medium(정확)")
    ap.add_argument("--speed", type=float, default=1.1)
    ap.add_argument("--max-chars", type=int, default=16, help="자막 한 줄 최대 글자 수")
    ap.add_argument("--mumble-prob", type=float, default=0.35, help="이 확신도 미만의 짧은 단어는 씹힘으로 봄")
    ap.add_argument("--retranscribe", action="store_true", help="words.json 이 있어도 다시 받아쓰기")
    ap.add_argument("--no-denoise", action="store_true")
    ap.add_argument("-o", "--output")
    a = ap.parse_args()

    src = Path(a.video).resolve()
    workdir = src.with_name(src.stem + "_edit")
    workdir.mkdir(exist_ok=True)
    plan_path = workdir / "plan.json"

    if a.cmd == "analyze":
        dur, fps = probe(src)
        wj = workdir / "words.json"
        if wj.exists() and not a.retranscribe:
            words = json.loads(wj.read_text(encoding="utf-8"))
            for w in words:
                w["cut"] = None
            print(f"기존 받아쓰기 재사용: {wj}")
        else:
            words = transcribe(src, workdir, a.model)
            wj.write_text(json.dumps(words, ensure_ascii=False, indent=1), encoding="utf-8")
        detect(words, a.mumble_prob)
        plan = {"source": str(src), "duration": dur, "fps": fps, "speed": a.speed, "words": words}
        plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        iv = keep_intervals(words, fps, dur)
        write_report(plan, iv, workdir / "cuts.md")
        print(f"단어 {len(words)}개 중 {sum(1 for w in words if w['cut'])}개 컷 → {workdir / 'cuts.md'}")
        return

    if not plan_path.exists():
        sys.exit(f"{plan_path} 가 없습니다. 먼저 analyze 를 실행하세요.")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    iv = keep_intervals(plan["words"], plan["fps"], plan["duration"])
    if not iv:
        sys.exit("남길 구간이 없습니다. plan.json 을 확인하세요.")
    out = Path(a.output) if a.output else src.with_name(src.stem + "_edited.mp4")
    print(f"렌더링: 조각 {len(iv)}개, {a.speed}배속, 잡음 제거 {'끔' if a.no_denoise else '켬'}")
    render(src, plan, iv, a.speed, out, denoise=not a.no_denoise)
    srt = out.with_suffix(".srt")
    remain = build_srt(plan["words"], iv, a.speed, a.max_chars, srt)
    new_dur, _ = probe(out)
    print(f"완료: {out}\n자막: {srt}\n길이: {fmt(plan['duration'])} → {fmt(new_dur)}")
    if remain:
        print(f"자막 확인 필요 {len(remain)}개:")
        for s in remain:
            print("  -", s)


if __name__ == "__main__":
    main()
