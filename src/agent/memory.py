"""장기 기억: 사용자의 선호·사실을 Vault 의 평문 파일 하나에 두고 모든 대화에 싣는다.

<Vault>/_Memory/기억.md 에 한 줄에 하나씩("- ") 적는다. Obsidian 에서 직접 고쳐도 된다.
저장은 "기억해줘"(플래너) 또는 봇이 제안한 뒤 [기억하기] 버튼을 눌렀을 때만 한다 — 봇이 몰래 쌓지 않는다.
답하는 방식에 대한 교정("너무 길어")도 같은 경로로 지침이 된다. 줄 끝의 (YYYY-MM-DD) 는 저장한 날이다.

같은 폴더에 절차(Skills: 이름 붙은 작업 방식)와 메일 기준(MailRules: 새 메일 알림의 기준)도 둔다.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from agent.context import KST

DIR = "_Memory"
FILE = f"{DIR}/기억.md"
SKILLS_FILE = f"{DIR}/절차.md"
RULES_FILE = f"{DIR}/메일 기준.md"
PREFS_FILE = f"{DIR}/설정.md"
MAX_SKILL_NAME = 40
MAX_SKILL_CHARS = 1500
HEADER = (
    "# 기억\n\n"
    "> 봇이 모든 대화에서 참고하는 내용. 직접 고쳐도 된다. 한 줄에 하나씩 `- ` 로 적는다.\n\n"
)
MAX_ITEM_CHARS = 300
MAX_BLOCK_CHARS = 2000

# 자동 제안 1차 필터: 자기 자신·선호·습관을 말하는 문장만 AI 에게 물어본다 (매 대화마다 호출하지 않게)
HINT_RE = re.compile(
    r"나는|난\s|내가|나한테|내\s|저는|제가|우리\s|좋아해|좋아하|싫어|선호|알레르기|못\s*먹|안\s*먹"
    r"|항상|보통|주로|매번|앞으로|다음부터|습관|편해|불편"
    # 답하는 방식에 대한 교정 ("너무 길어", "표로 줘", "그렇게 말고")
    r"|너무\s*(?:길|짧|장황|어렵|딱딱)|짧게|길게|간단히|간결|자세히|말고|하지\s*마|표로|목록으로|존댓말|반말"
)
_DATE_RE = re.compile(r"\s*\((\d{4}-\d{2}-\d{2})\)\s*$")


def _today() -> str:
    return f"{datetime.now(KST):%Y-%m-%d}"


def _squash(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


class Memory:
    def __init__(self, vault: Path):
        self.path = Path(vault) / FILE

    def entries(self) -> list[tuple[str, str]]:
        """(내용, 저장한 날 YYYY-MM-DD 또는 빈 문자열). 직접 적은 줄에는 날짜가 없어도 된다."""
        if not self.path.is_file():
            return []
        out = []
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.startswith("- ") and ln[2:].strip():
                m = _DATE_RE.search(ln)
                out.append((_DATE_RE.sub("", ln[2:]).strip(), m.group(1) if m else ""))
        return out

    def list(self) -> list[str]:
        return [text for text, _ in self.entries()]

    def _write(self, entries: list[tuple[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(HEADER + "".join(f"- {t}" + (f" ({d})" if d else "") + "\n" for t, d in entries),
                       encoding="utf-8")
        tmp.replace(self.path)

    def add(self, text: str) -> bool:
        """이미 같은 내용이 있으면 False."""
        text = " ".join(text.split())[:MAX_ITEM_CHARS]
        entries = self.entries()
        if not text or text in [t for t, _ in entries]:
            return False
        self._write([*entries, (text, _today())])
        return True

    def delete(self, numbers: list[int]) -> list[str]:
        """1부터 세는 번호들을 지우고, 지운 내용을 돌려준다."""
        entries = self.entries()
        gone = [entries[n - 1][0] for n in sorted(set(numbers)) if 1 <= n <= len(entries)]
        if gone:
            self._write([e for n, e in enumerate(entries, 1) if n not in numbers])
        return gone

    def apply(self, expected: list[str], remove: list[int], merges: list[tuple[list[int], str]]) -> bool:
        """정리 제안을 적용한다: remove 번호는 지우고, merges 의 번호들은 한 줄로 합친다.
        제안을 만든 뒤 기억이 바뀌었으면(expected 와 다르면) 아무것도 하지 않고 False."""
        entries = self.entries()
        if [t for t, _ in entries] != expected:
            return False
        drop = set(remove) | {i for ids, _ in merges for i in ids}
        kept = [e for n, e in enumerate(entries, 1) if n not in drop]
        merged = [(" ".join(t.split())[:MAX_ITEM_CHARS], _today()) for _, t in merges if t.strip()]
        self._write(kept + merged)
        return True

    def block(self) -> str:
        """프롬프트에 싣는 글. 없으면 빈 문자열."""
        items = self.list()
        if not items:
            return ""
        body = "\n".join(f"- {i}" for i in items)[:MAX_BLOCK_CHARS]
        return f"[사용자에 대해 기억하는 것 — 답할 때 참고한다]\n{body}"


class Skills:
    """절차: 이름 붙은 작업 방식. 요청에 이름이 나오면 그 방식을 프롬프트에 싣는다.

    <Vault>/_Memory/절차.md 에 `## 이름` 아래 방식을 적는다. 직접 고쳐도 된다."""

    HEADER = "# 절차\n\n> `## 이름` 아래에 그 일을 하는 방식을 적는다. 요청에 이름이 나오면 봇이 이 방식대로 한다.\n"

    def __init__(self, vault: Path):
        self.path = Path(vault) / SKILLS_FILE

    def all(self) -> dict[str, str]:
        out: dict[str, str] = {}
        if not self.path.is_file():
            return out
        name = None
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.startswith("## "):
                name = ln[3:].strip()
                out[name] = ""
            elif name is not None:
                out[name] += ln + "\n"
        return {n: b.strip() for n, b in out.items() if n}

    def _write(self, skills: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(self.HEADER + "".join(f"\n## {n}\n{b}\n" for n, b in skills.items()), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, name: str, steps: str) -> str:
        """같은 이름이 있으면 바꾼다. 정리된 이름을 돌려준다 (못 쓰는 이름이면 빈 문자열)."""
        name = " ".join(re.sub(r"[#\[\]`]", "", name).split())[:MAX_SKILL_NAME]
        steps = "\n".join(ln for ln in steps.strip().splitlines() if not ln.startswith("## "))[:MAX_SKILL_CHARS]
        if len(name) < 2 or not steps:
            return ""
        self._write({**self.all(), name: steps})
        return name

    def delete(self, name: str) -> bool:
        skills = self.all()
        hit = next((n for n in skills if _squash(n) == _squash(name)), None)
        if hit is None:
            return False
        del skills[hit]
        self._write(skills)
        return True

    def match(self, text: str) -> list[tuple[str, str]]:
        """요청 문장에 이름이 들어 있는 절차들."""
        t = _squash(text)
        return [(n, b) for n, b in self.all().items() if len(_squash(n)) >= 2 and _squash(n) in t]

    def block(self, text: str) -> str:
        return "\n\n".join(f"[절차 '{n}' — 사용자가 정해 둔 방식이다. 아래 요청은 이 방식대로 처리한다]\n{b}"
                           for n, b in self.match(text))


class MailRules:
    """새 메일 확인(triage)의 기준. <Vault>/_Memory/메일 기준.md 에 한 줄씩 적는다. 직접 고쳐도 된다.

    - 알리지 않음: 발신 주소나 낱말 — 보낸 사람·제목에 들어 있으면 AI 에게 묻지도 않고 넘긴다
    - 항상 알림: 발신 주소나 낱말 — 들어 있으면 반드시 알린다
    - 그 밖의 줄: 분류하는 AI 에게 그대로 알려 주는 기준 (예: 채용 플랫폼 추천 메일은 중요하지 않다)"""

    HEADER = ("# 메일 기준\n\n> 새 메일 알림의 기준. `- 알리지 않음: …`, `- 항상 알림: …`, 또는 자유롭게 한 줄씩 적는다.\n\n")
    KINDS = {"mute": "알리지 않음", "always": "항상 알림"}

    def __init__(self, vault: Path):
        self.path = Path(vault) / RULES_FILE

    def list(self) -> list[str]:
        if not self.path.is_file():
            return []
        return [ln[2:].strip() for ln in self.path.read_text(encoding="utf-8").splitlines()
                if ln.startswith("- ") and ln[2:].strip()]

    def add(self, kind: str, text: str) -> str:
        """추가한 줄을 돌려준다 (이미 있거나 비었으면 빈 문자열)."""
        text = " ".join(text.split())[:200]
        line = f"{self.KINDS[kind]}: {text}" if kind in self.KINDS else text
        rules = self.list()
        if not text or line in rules:
            return ""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(self.HEADER + "".join(f"- {r}\n" for r in [*rules, line]), encoding="utf-8")
        tmp.replace(self.path)
        return line

    def _tokens(self, kind: str) -> list[str]:
        prefix = self.KINDS[kind] + ":"
        return [r[len(prefix):].strip().lower() for r in self.list() if r.startswith(prefix) and r[len(prefix):].strip()]

    def verdict(self, sender: str, subject: str) -> str | None:
        """'always' | 'mute' | None. 항상 알림이 알리지 않음보다 먼저다."""
        hay = f"{sender}\n{subject}".lower()
        for kind in ("always", "mute"):
            if any(tok in hay for tok in self._tokens(kind)):
                return kind
        return None


class Prefs:
    """사람별 설정: 무엇을 언제 받을지. <Vault>/_Memory/설정.md 에 `- 이름: 값` 으로 둔다. 직접 고쳐도 된다.

    적지 않은 항목은 기본값(모두 켬, 서버 기본 시각·지역)이다."""

    HEADER = ("# 설정\n\n> 봇이 나에게 무엇을 언제 보낼지. `- 이름: 값` 으로 적는다. 줄을 지우면 기본값으로 돌아간다.\n"
              "> 켬/끔: 아침 브리핑, 저녁 점검, 일정 전 알림 · 시각(HH:MM): 아침 브리핑 시각, 저녁 점검 시각\n"
              "> 브리핑 제외: 날씨, 일정, 메일, 할 일, 생일 중 빼고 싶은 것 · 날씨 지역: 도시 이름\n\n")
    SWITCHES = {"briefing": "아침 브리핑", "evening": "저녁 점검", "event_alert": "일정 전 알림"}
    TIMES = {"briefing": "아침 브리핑 시각", "evening": "저녁 점검 시각"}
    SECTIONS = ("날씨", "일정", "메일", "할 일", "생일")
    EXCLUDE, PLACE = "브리핑 제외", "날씨 지역"
    _TIME_RE = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")

    def __init__(self, vault: Path):
        self.path = Path(vault) / PREFS_FILE

    def _read(self) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        out = {}
        for ln in self.path.read_text(encoding="utf-8").splitlines():
            if ln.startswith("- ") and ":" in ln:
                k, v = ln[2:].split(":", 1)
                if k.strip() and v.strip():
                    out[k.strip()] = v.strip()
        return out

    def _set(self, key: str, value: str | None) -> None:
        data = self._read()
        if value:
            data[key] = " ".join(value.split())[:100]
        else:
            data.pop(key, None)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(self.HEADER + "".join(f"- {k}: {v}\n" for k, v in data.items()), encoding="utf-8")
        tmp.replace(self.path)

    def on(self, what: str) -> bool:
        return self._read().get(self.SWITCHES[what], "켬") not in ("끔", "꺼짐", "off", "OFF")

    def set_on(self, what: str, on: bool) -> None:
        self._set(self.SWITCHES[what], None if on else "끔")

    def time(self, what: str) -> str | None:
        """HH:MM 또는 None(기본 시각)."""
        m = self._TIME_RE.fullmatch(self._read().get(self.TIMES[what], ""))
        return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None

    def set_time(self, what: str, hhmm: str) -> None:
        self._set(self.TIMES[what], hhmm)

    def excluded(self) -> list[str]:
        raw = re.split(r"[,·/]", self._read().get(self.EXCLUDE, ""))
        return [s for s in self.SECTIONS if _squash(s) in {_squash(r) for r in raw}]

    def shows(self, section: str) -> bool:
        return section not in self.excluded()

    def set_section(self, section: str, show: bool) -> None:
        out = [s for s in self.excluded() if s != section] + ([] if show else [section])
        self._set(self.EXCLUDE, ", ".join(s for s in self.SECTIONS if s in out) or None)

    def place(self) -> str | None:
        return self._read().get(self.PLACE) or None

    def set_place(self, place: str | None) -> None:
        self._set(self.PLACE, place)


def format_list(items: list[str]) -> str:
    if not items:
        return "아직 기억해 둔 게 없어요. `나는 매운 걸 못 먹어, 기억해줘` 처럼 말해 주세요."
    lines = [f"*기억 {len(items)}개*"] + [f"`{n}` {i}" for n, i in enumerate(items, 1)]
    lines.append(f"\n_지우기: `기억 2번 잊어줘` · 직접 고치기: Vault 의 `{FILE}`_")
    return "\n".join(lines)


def wants_suggestion(text: str) -> bool:
    return 8 <= len(text) <= 500 and bool(HINT_RE.search(text))
