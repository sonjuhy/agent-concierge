"""_Indexes/master_index.md 와 _Indexes/문서/<프로젝트>.md 생성 (순수 Python, 토큰 0).

AI 는 문서·노트를 찾을 때 master_index 를 먼저 읽고 필요한 파일만 연다 (점진적 탐색).
master_index 는 대화 내내 따라다니므로 가볍게 둔다: 문서는 프로젝트별 건수·유형·태그만 싣고,
문서별 요약 목록은 프로젝트마다 따로 둔 파일(_Indexes/문서/<프로젝트>.md)에 둔다.
- 문서: _Extracted 의 섀도우 마크다운 YAML 헤더(요약·태그·유형)를 프로젝트별로 묶는다.
- 노트: 사용자 노트는 폴더별 제목 목록만 싣는다 (본문은 필요할 때 연다).
- 엔터티: 프로젝트 계층과 조직·인물 목록만 싣고, 관계·관련 문서는 _Entities/ 노트에 둔다 (indexer.entities).
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import frontmatter

from agent.chatlog import LOG_DIR, UNTRUSTED_DIR
from agent.context import KST
from indexer import entities
from indexer.ontology import Ontology

SKIP_DIRS = {".obsidian", ".git", ".trash", ".makemd", ".space", ".claude", ".stfolder", "_Extracted", "_Indexes", "_Assets", "_Memory", entities.DIR, LOG_DIR}


def _docs(vault: Path) -> dict[str, list[tuple[str, dict]]]:
    by_project: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for md in sorted((vault / "_Extracted").rglob("*.md")):
        try:
            meta = frontmatter.load(md).metadata
        except Exception:
            continue
        by_project[str(meta.get("project") or "기타")].append((md.relative_to(vault).as_posix(), meta))
    return by_project


def _notes(vault: Path) -> dict[str, list[str]]:
    by_folder: dict[str, list[str]] = defaultdict(list)
    for md in sorted(vault.rglob("*.md")):
        rel = md.relative_to(vault)
        if any(p in SKIP_DIRS for p in rel.parts):
            continue
        folder = rel.parts[0] if len(rel.parts) > 1 else "(루트)"
        by_folder[folder].append(rel.as_posix())
    return by_folder


def _chats(vault: Path) -> dict[str, list[str]]:
    """월별 대화 기록 목록 (최근 달이 위). 오염된 스레드(_untrusted)는 AI 가 읽지 않으므로 싣지 않는다."""
    by_month: dict[str, list[str]] = defaultdict(list)
    root = vault / LOG_DIR
    if not root.is_dir():
        return by_month
    for md in sorted(root.rglob("*.md"), reverse=True):
        rel = md.relative_to(root)
        if rel.parts[0] == UNTRUSTED_DIR or len(rel.parts) < 3:
            continue
        by_month[f"{rel.parts[0]}-{rel.parts[1]}"].append(md.relative_to(vault).as_posix())
    return by_month


def load_ontology(vault: Path) -> Ontology | None:
    path = vault / "_Indexes" / "ontology_schema.yaml"
    return Ontology.load(path) if path.is_file() else None


DOCS_DIR = "문서"  # _Indexes/문서/<프로젝트>.md


def _doc_line(rel: str, m: dict) -> str:
    tags = " ".join(f"#{t}" for t in m.get("tags") or [])
    name = Path(str(m.get("source_file") or rel)).name
    who = m.get("author")
    kind = f"{m.get('doc_type', '기타')} · 작성: {who}" if who and who not in ("타인", "불명") else m.get("doc_type", "기타")
    return f"- [[{rel}|{name}]] ({kind}) {m.get('summary', '')} {tags}".rstrip()


def _section_name(project: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", project).strip() or "기타"


def doc_sections(vault: Path, onto: Ontology | None = None) -> dict[str, str]:
    """프로젝트별 문서 목록 파일: {"문서/<프로젝트>.md": 내용}. 문서마다 유형·요약·태그 한 줄."""
    out = {}
    for project, items in _docs(vault).items():
        up = " > ".join(onto.ancestors(project)[::-1]) if onto is not None else ""
        head = [f"# 문서 — {project}" + (f" (상위: {up})" if up else ""), "",
                "> 자동 생성 파일. 문서 원본(PDF 등)은 열지 말고 아래 `_Extracted` 요약본을 연다.", ""]
        out[f"{DOCS_DIR}/{_section_name(project)}.md"] = "\n".join(head + [_doc_line(rel, m) for rel, m in items]) + "\n"
    return out


def _top(counter: Counter, n: int) -> str:
    return ", ".join(f"{k} {v}" for k, v in counter.most_common(n))


def build(vault: Path, onto: Ontology | None = None) -> str:
    docs = _docs(vault)
    notes = _notes(vault)
    chats = _chats(vault)
    n_docs = sum(len(v) for v in docs.values())
    n_notes = sum(len(v) for v in notes.values())
    n_chats = sum(len(v) for v in chats.values())
    out = [
        "---",
        "type: index",
        f"updated: {datetime.now(KST):%Y-%m-%d %H:%M}",
        f"documents: {n_docs}",
        f"notes: {n_notes}",
        f"chats: {n_chats}",
        "---",
        "# Master Index",
        "",
        "> 자동 생성 파일 — 직접 수정하지 마세요 (`python -m indexer` 가 덮어씀).",
        "> AI: 먼저 이 목록에서 대상을 고른 뒤 해당 파일만 연다. 문서는 프로젝트의 목록 파일을 열어 고르고, "
        "원본(PDF 등)이 아니라 `_Extracted` 요약본을 연다.",
        "",
    ]
    if onto is not None:
        out += [*entities.index_section(onto), ""]
    out += [f"## 문서 ({n_docs})", "", "> 문서별 요약은 프로젝트의 목록 파일에 있다. 필요한 프로젝트 것만 연다.", ""]
    for project in sorted(docs):
        up = " > ".join(onto.ancestors(project)[::-1]) if onto is not None else ""
        kinds = Counter(str(m.get("doc_type") or "기타") for _, m in docs[project])
        tags = Counter(t for _, m in docs[project] for t in m.get("tags") or [])
        out.append(f"- [[_Indexes/{DOCS_DIR}/{_section_name(project)}|{project}]]" + (f" (상위: {up})" if up else "")
                   + f" — {len(docs[project])}건 · {_top(kinds, 6)}" + (f" · 주제: {_top(tags, 8)}" if tags else ""))
    out += ["", f"## 노트 ({n_notes})"]
    for folder in sorted(notes):
        out += ["", f"### {folder}"]
        out += [f"- [[{rel[:-3]}]]" for rel in notes[folder]]
    # 파일 이름이 "YYYY-MM-DD_HHMM_<첫 질문>" 이라 제목만으로 날짜·주제를 고를 수 있다
    out += ["", f"## 대화 기록 ({n_chats})"]
    for month in sorted(chats, reverse=True):
        out += ["", f"### {month}"]
        out += [f"- [[{rel[:-3]}|{Path(rel).stem}]]" for rel in chats[month]]
    return "\n".join(out) + "\n"


def _put(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write(vault: Path) -> Path:
    """엔터티 노트, 프로젝트별 문서 목록, master_index.md 를 다시 만든다."""
    onto = load_ontology(vault)
    if onto is not None:
        entities.write(vault, onto)
    root = vault / "_Indexes"
    sections = doc_sections(vault, onto)
    for rel, text in sections.items():
        _put(root / rel, text)
    if (root / DOCS_DIR).is_dir():  # 없어진 프로젝트의 목록 파일 정리
        for old in (root / DOCS_DIR).glob("*.md"):
            if f"{DOCS_DIR}/{old.name}" not in sections:
                old.unlink()
    path = root / "master_index.md"
    _put(path, build(vault, onto))
    return path
