"""주간 점검: 쓰면서 나아지는 부분 중 '봇이 먼저 제안하는' 두 가지 (매주 한 번, 소유자만).

- 습관 파악: 최근 4주 동안 사용자가 반복해서 한 요청을 찾아 정기 업무로 등록할지 묻는다
- 기억 정리: 기억(_Memory/기억.md)의 중복을 합치고 모순·오래된 것을 지우자고 제안한다

둘 다 도구 없는 claude 가 JSON 으로만 제안하고, 실제 반영은 Slack [승인] 뒤에만 한다 (agent.actions 의 승인 흐름).
입력은 사용자가 직접 한 말과 직접 승인한 기억뿐이다 — 메일 등 외부 텍스트가 섞인(오염된) 대화는 보지 않는다.
같은 제안은 한 번만 한다 (거절한 제안을 매주 되풀이하지 않게).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from agent import scheduler
from agent.actions import PendingStore, approval_blocks
from agent.agy_profile import NotLoggedIn
from agent.cli_runner import run_cli
from agent.context import KST, WEEKDAYS, build_context
from agent.memory import Memory
from agent.router import toolless

log = logging.getLogger(__name__)

WEEKLY = ("sun", 20, 0)  # 매주 일요일 20:00
LOOKBACK_DAYS = 28
MIN_TURNS = 12  # 이보다 적게 썼으면 습관을 찾지 않는다
MAX_TURNS = 300
MIN_MEMORIES = 5  # 이보다 적으면 정리할 게 없다

HABIT_SCHEMA = {
    "type": "object",
    "properties": {"habits": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": "비서에게 시킬 요청문 (시각·반복 표현 없이)"},
            "time": {"type": "string", "description": "HH:MM (24시간)"},
            "repeat": {"type": "string", "enum": list(scheduler.REPEATS)},
            "weekdays": {"type": "array", "items": {"type": "string", "enum": list(scheduler.WEEKDAY_KEYS)}},
            "day": {"type": "integer"},
            "evidence": {"type": "string", "description": "근거를 한국어 한 문장으로 (예: 월요일 아침마다 4번 물어봄)"},
        },
        "required": ["prompt", "time", "repeat", "evidence"],
    }}},
    "required": ["habits"],
}

HABIT_SYSTEM = (
    "You look at a Korean user's recent messages to their personal assistant (with weekday and time) and find requests "
    "they repeat on a regular rhythm: essentially the same request at least 3 times, at a similar time of day, daily or "
    "on the same weekdays. Propose at most 2 as scheduled routines. Do not propose anything already covered by "
    "[등록된 예약], one-off questions, or requests that only make sense interactively. Most weeks there is nothing: "
    "return an empty list rather than guessing."
)

TIDY_SCHEMA = {
    "type": "object",
    "properties": {"changes": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["remove", "merge", "stale"]},
            "ids": {"type": "array", "items": {"type": "integer"}, "description": "[기억] 목록의 번호들"},
            "text": {"type": "string", "description": "merge: 합친 한 문장"},
            "reason": {"type": "string", "description": "한국어 한 문장"},
        },
        "required": ["action", "ids", "reason"],
    }}},
    "required": ["changes"],
}

TIDY_SYSTEM = (
    "You tidy a personal assistant's long-term memory about a Korean user (numbered, with the date each was saved). "
    "merge: two or more items that say the same thing or belong in one sentence (give the merged sentence in text, "
    "keeping every fact). remove: an item made obsolete by a newer item that contradicts it (ids = the older one). "
    "stale: an item about a temporary situation saved more than 6 months ago that may no longer hold — these are only "
    "asked about, not removed. Do not touch items that are fine. If nothing needs tidying, return an empty list."
)


def ensure(sched: AsyncIOScheduler, user: str | None = None) -> None:
    dow, h, m = WEEKLY
    owner = user if user and user != scheduler._rt().users.owner.name else None
    sched.add_job(job_weekly, CronTrigger(day_of_week=dow, hour=h, minute=m, timezone=KST),
                  id=scheduler._sys_id("weekly", user), kwargs=scheduler._kw(owner),
                  name=f"주간 점검 (습관·기억 정리) 매주 일요일 {h:02d}:{m:02d}", replace_existing=True)


async def job_weekly(user: str | None = None) -> None:
    for step in (suggest_habits, tidy_memory):
        try:
            await step(user)
        except Exception:  # 한쪽이 실패해도 다른 쪽은 한다
            log.exception("weekly %s failed", step.__name__)


async def _ask(system: str, schema: dict, prompt: str, user: str | None = None) -> dict | None:
    """소유자는 도구 없는 claude, 가족은 자기 agy 계정의 격리된 Gemini(아르곤)에게 묻는다."""
    rt = scheduler._rt()
    try:
        req, binary = toolless(rt.user(user).settings(rt.settings, rt.users.shared), prompt,
                               system=system, schema=schema, budget="0.10")
    except NotLoggedIn:
        return None
    r = await run_cli(req, binary=binary)
    data = (r.raw or {}).get("structured_output") if r.ok else None
    if not isinstance(data, dict):
        log.warning("weekly review call failed: %s", r.error)
        return None
    return data


def _once(key: str) -> bool:
    return scheduler._notify_once(scheduler._rt().store.db, key)


def _digest(value) -> str:
    return hashlib.sha1(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


async def _propose(user: str | None, text: str, kind: str, payload: dict, title: str, lines: list[str]) -> None:
    """DM 으로 제안을 올린다. kind 가 있으면 [승인] 버튼을 붙인다."""
    rt = scheduler._rt()
    channel = await scheduler._dm(user)
    pending = PendingStore(rt.store.db)
    aid = pending.add("weekly", kind, payload, rt.user(user).name) if kind else None
    blocks = [{"type": "markdown", "text": text}, *(approval_blocks(aid, title, lines) if aid else [])]
    resp = await rt.client.chat_postMessage(channel=channel, text=text[:3000], blocks=blocks)
    if aid:
        pending.rekey(aid, f"{channel}:{resp['ts']}")


# ---- 습관 파악 ----
async def suggest_habits(user: str | None = None) -> int:
    """제안한 개수를 돌려준다."""
    rt = scheduler._rt()
    channel = await scheduler._dm(user)
    since = (datetime.now(KST) - timedelta(days=LOOKBACK_DAYS)).timestamp()
    rows = rt.store.db.execute(
        "SELECT text, ts FROM turns WHERE who='user' AND ts > ? AND thread_key LIKE ? "
        "AND thread_key NOT IN (SELECT thread_key FROM tainted_threads) ORDER BY ts DESC LIMIT ?",
        (since, f"{channel}:%", MAX_TURNS)).fetchall()
    if len(rows) < MIN_TURNS:
        return 0
    lines = []
    for text, ts in reversed(rows):
        at = datetime.fromtimestamp(ts, KST)
        lines.append(f"{at:%m/%d}({WEEKDAYS[at.weekday()]}) {at:%H:%M} | {' '.join(text.split())[:120]}")
    jobs = "\n".join(f"- {j.name}" for j in rt_jobs(user)) or "(없음)"
    data = await _ask(HABIT_SYSTEM, HABIT_SCHEMA,
                      f"{build_context()}\n\n[등록된 예약]\n{jobs}\n\n[최근 {LOOKBACK_DAYS}일 요청]\n" + "\n".join(lines), user)
    count = 0
    for h in (data or {}).get("habits", [])[:2]:
        prompt, hhmm, repeat = " ".join(str(h.get("prompt") or "").split())[:200], str(h.get("time") or ""), h.get("repeat")
        days = [d for d in scheduler.WEEKDAY_KEYS if d in (h.get("weekdays") or [])]
        day = h.get("day") if isinstance(h.get("day"), int) else None
        if (not prompt or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hhmm) or repeat not in scheduler.REPEATS
                or (repeat == "weekly" and not days) or (repeat == "monthly" and not (day and 1 <= day <= 31))):
            continue
        if not _once(f"habit:{rt.user(user).name}:{_digest([prompt, repeat, days, day])}"):
            continue
        label = scheduler.describe_repeat(repeat, days, day)
        show = [f"• 할 일: {prompt}", f"• 언제: {label} {hhmm}"]
        evidence = " ".join(str(h.get("evidence") or "").split())[:200]
        await _propose(user, f"🔁 *자주 하시는 요청이 있어요*\n{evidence}\n정기 업무로 등록해 둘까요?", "routine_add",
                       {"prompt": prompt, "hhmm": hhmm, "repeat": repeat, "weekdays": days, "day": day},
                       "정기 업무로 등록", show)
        count += 1
    return count


def rt_jobs(user: str | None) -> list:
    """그 사용자의 예약 (스케줄러가 돌고 있을 때만)."""
    sched = scheduler._rt().sched
    return scheduler.jobs_of(sched, scheduler._rt().user(user).name) if sched is not None else []


# ---- 기억 정리 ----
async def tidy_memory(user: str | None = None) -> bool:
    """제안을 올렸으면 True."""
    rt = scheduler._rt()
    memory = Memory(rt.user(user).vault)
    entries = memory.entries()
    if len(entries) < MIN_MEMORIES:
        return False
    listing = "\n".join(f"{n}. {t}" + (f" (저장 {d})" if d else "") for n, (t, d) in enumerate(entries, 1))
    data = await _ask(TIDY_SYSTEM, TIDY_SCHEMA, f"{build_context()}\n\n[기억]\n{listing}", user)
    valid = lambda ids: bool(ids) and all(isinstance(i, int) and 1 <= i <= len(entries) for i in ids)  # noqa: E731
    remove, merges, show, stale, used = [], [], [], [], set()
    for c in (data or {}).get("changes", []):
        ids, reason = c.get("ids") or [], " ".join(str(c.get("reason") or "").split())[:150]
        if not valid(ids) or used & set(ids):
            continue  # 없는 번호거나 다른 변경과 겹치면 건너뛴다
        names = ", ".join(f"`{i}` {entries[i - 1][0]}" for i in ids)
        if c.get("action") == "merge" and len(ids) >= 2 and str(c.get("text") or "").strip():
            text = " ".join(str(c["text"]).split())
            merges.append({"ids": ids, "text": text})
            show.append(f"• 합치기: {names} → *{text}*")
        elif c.get("action") == "remove":
            remove += ids
            show.append(f"• 지우기: {names} ({reason})")
        elif c.get("action") == "stale":
            stale.append(f"• {names} — {reason}")
            continue
        else:
            continue
        used |= set(ids)
    if not show and not stale:
        return False
    payload = {"expected": [t for t, _ in entries], "remove": remove, "merges": merges}
    if not _once(f"tidy:{rt.user(user).name}:{_digest([payload, stale])}"):
        return False
    text = "🧹 *기억 정리 제안*"
    if stale:
        text += "\n아직 맞는 내용인가요? (아니면 `기억 N번 잊어줘`)\n" + "\n".join(stale)
    if show:
        await _propose(user, text + "\n아래처럼 정리할까요?", "memory_tidy", payload, "기억 정리", show)
    else:
        await _propose(user, text, "", {}, "", [])
    return True
