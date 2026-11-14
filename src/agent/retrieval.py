"""질문에 맞는 후보를 색인에서 미리 고른다 (순수 Python, AI 호출 없음).

agy 는 파일을 하나 열 때마다 그때까지 읽은 내용을 모두 다시 보낸다. 색인을 통째로 읽고 고르게 하면 매 단계가
무거워지므로, 질문의 낱말로 색인 줄(문서 요약·노트 제목·대화 제목·엔터티)과 노트 본문을 먼저 훑어 관련 있는
몇 줄만 프롬프트에 싣는다. 후보가 충분하면 AI 는 색인을 열지 않고 바로 그 파일을 연다.

싣는 것은 색인에 이미 있는 줄과 노트 경로·낱말 횟수뿐이다 (본문 내용은 싣지 않는다).
오염된 대화 기록(_untrusted)과 문서 원본·추출본 본문은 훑지 않는다.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

INDEX_DIR = "_Indexes"
SKIP_DIRS = {".obsidian", ".git", ".trash", ".makemd", ".space", ".claude", ".stfolder", "_Extracted", "_Indexes",
             "_Assets", "_Memory", "_Entities", "_Chat_Logs", "_Agent_Inbox"}
MAX_CANDIDATES = 12
MAX_LINE = 260
EXCERPT_HEAD, EXCERPT_HITS, EXCERPT_LINE, MAX_EXCERPT_TOTAL = 3, 5, 160, 5000
MAX_NOTE_BYTES = 200_000
# 조사·어미 (긴 것부터 떼어 본다). 형태소 분석 없이 "면접을" → "면접", "예시회사에서" → "예시회사"
PARTICLES = ("에서는", "으로는", "에서", "에게", "한테", "으로", "부터", "까지", "이랑", "하고", "이나", "처럼", "보다",
             "은", "는", "이", "가", "을", "를", "에", "의", "도", "와", "과", "로", "만", "랑", "나")
STOP = set("""나 내 내가 저 제가 우리 그 이 저것 그것 이것 것 수 때 좀 더 총 다 또 및 등 뭐 뭘 뭐가 무엇 어디 어디어디 언제 누구 어떤
어떻게 왜 몇 몇번 몇개 얼마 올해 작년 내년 오늘 내일 어제 지금 최근 이번 지난 다음 관련 대해 대한 관한 있지 있어 있나 있는 없는 했지 봤지
했어 했던 해줘 알려줘 알려 찾아줘 찾아 보여줘 정리해줘 정리 요약해줘 요약 말해줘 확인해줘 확인 궁금해 뭐야 인지 인가 그리고 그런데 혹시
자료 문서 노트 파일 내용 목록 전부 모두 전체 하나 번 개 곳""".split())


def keywords(query: str) -> list[str]:
    out: list[str] = []
    for tok in re.findall(r"[0-9A-Za-z가-힣]+", query):
        forms = [tok] + [tok[:-len(p)] for p in PARTICLES if tok.endswith(p) and len(tok) - len(p) >= 2]
        for f in forms:
            f = f.lower()
            if len(f) >= 2 and f not in STOP and not f.isdigit() and f not in out:
                out.append(f)
    return out[:12]


def _index_lines(vault: Path) -> list[str]:
    root = vault / INDEX_DIR
    files = [root / "master_index.md", *sorted((root / "문서").glob("*.md"))] if root.is_dir() else []
    lines = []
    for f in files:
        try:
            lines += [ln for ln in f.read_text(encoding="utf-8").splitlines()
                      if ln.startswith(("- [[", "  - [[")) and f"[[{INDEX_DIR}/" not in ln]
        except OSError:
            continue
    return lines


def _note_bodies(vault: Path) -> dict[str, str]:
    out = {}
    for md in vault.rglob("*.md"):
        rel = md.relative_to(vault)
        if any(p in SKIP_DIRS for p in rel.parts):
            continue
        try:
            if md.stat().st_size <= MAX_NOTE_BYTES:
                out[rel.as_posix()[:-3]] = md.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
    return out


def candidates(vault: Path, query: str, limit: int = MAX_CANDIDATES) -> str:
    """프롬프트에 싣는 후보 글. 고를 게 없으면 빈 문자열."""
    kws = keywords(query)
    if not kws:
        return ""
    lines = _index_lines(Path(vault))
    raw = _note_bodies(Path(vault))
    bodies = {rel: text.lower() for rel, text in raw.items()}
    # 엔터티 줄은 폴더 이름(_Entities/프로젝트/…)이 아니라 보이는 이름으로만 맞춘다
    low = [re.sub(r"\[\[_Entities/[^|\]]*\|?", "[[", ln).lower() for ln in lines]
    n = len(lines) + len(bodies) or 1
    # 드문 낱말일수록 무겁게. 어디에도 없거나 절반 넘게 나오는 낱말은 고르는 데 쓸모가 없다
    weight = {}
    for k in kws:
        df = sum(k in ln for ln in low) + sum(k in b for b in bodies.values())
        if 0 < df <= n / 2:
            weight[k] = math.log(n / df) + 1
    weight = {k: w for k, w in weight.items()  # "면접을" 과 "면접" 이 둘 다 남으면 짧은 쪽 하나만 센다
              if not any(o != k and o in k and weight[o] <= w for o in weight)}
    if not weight:
        return ""
    scored: dict[str, tuple[float, str]] = {}
    hit_notes: set[str] = set()
    for ln, lw in zip(lines, low):
        if score := sum(w for k, w in weight.items() if k in lw):
            m = re.search(r"\[\[([^\]|]+)", ln)
            key = m.group(1) if m else ln
            scored[key] = (score + 1, ln.strip()[:MAX_LINE])  # 제목·요약에 나온 것이 본문에만 나온 것보다 앞
    for rel, body in bodies.items():
        hits = {k: body.count(k) for k in weight if k in body}
        if not hits:
            continue
        score = sum(weight[k] * min(1.0, 0.4 + 0.1 * c) for k, c in hits.items())
        note = "본문에 " + ", ".join(f"'{k}' {c}회" for k, c in hits.items())
        prev = scored.get(rel)
        scored[rel] = (max(score, prev[0] + 0.5 * score) if prev else score,
                       (prev[1] if prev else f"- [[{rel}]]") + f" ({note})")
        hit_notes.add(rel)
    top = sorted(scored.values(), key=lambda x: -x[0])[:limit]
    strong = max(weight.values()) + 1  # 제목·요약에 나왔거나 본문에 여러 번 나온 것이 하나는 있어야 한다
    if not top or (top[0][0] < strong and not re.search(r"\d{2,}회|[2-9]회", top[0][1])):
        return ""
    # 노트 후보에는 앞부분과 낱말이 나온 줄을 발췌해 붙인다 → 날짜·횟수 같은 것은 파일을 열지 않고 답할 수 있다
    out, budget = [], MAX_EXCERPT_TOTAL
    for _, line in top:
        out.append(line)
        m = re.match(r"- \[\[([^\]|]+)\]\]", line)
        rel = m.group(1) if m else None
        if rel in raw and (rel in hit_notes or any(k in rel.lower() for k in weight)) and budget > 0:
            ex = _excerpt(raw[rel], list(weight))
            if ex:
                out.append(ex[:budget])
                budget -= len(ex)
    return ("[관련 후보 — 시스템이 질문의 낱말(" + ", ".join(weight) + ")로 색인과 노트에서 미리 고른 것이다. "
            "내 노트·문서를 찾아야 하는 질문일 때만 쓰고, 일반 지식이나 잡담이면 무시한다. "
            "노트 아래 '>' 줄은 그 노트의 앞부분과 낱말이 나온 줄의 발췌다. 후보 목록과 발췌만으로 답할 수 있으면 "
            "파일을 열지 말고 바로 답한다. 더 필요하면 master_index 를 읽지 말고 후보 파일을 바로 열되, 여러 개면 "
            "한 번에 함께 연다. 여기에 없을 때만 master_index 를 읽는다]\n" + "\n".join(out))


def _excerpt(text: str, kws: list[str]) -> str:
    lines = [" ".join(ln.split()) for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not set(ln) <= set("-|: ")]
    if lines and lines[0] == "---":  # YAML 머리말은 건너뛴다
        end = next((i for i, ln in enumerate(lines[1:], 1) if ln == "---"), 0)
        lines = lines[end + 1:]
    head = lines[:EXCERPT_HEAD]
    hits = [ln for ln in lines[EXCERPT_HEAD:] if any(k in ln.lower() for k in kws)][:EXCERPT_HITS]
    return "\n".join(f"  > {ln[:EXCERPT_LINE]}" for ln in head + hits)
