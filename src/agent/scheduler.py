"""예약 작업: 아침 브리핑, 시각·반복 알림, 메일 감시 (APScheduler + SQLite 잡스토어).

주기적 감시는 AI 가 아니라 Python 이 한다. AI(플래너)는 Slack 요청에서 미리 정한 템플릿의 파라미터(JSON)만
뽑고, 등록·실행은 여기서 한다. 백그라운드 루프에서 CLI 를 반복 호출하지 않으므로 계정 차단 위험이 없다.

템플릿:
- briefing (id=daily_briefing[:<이름>]): 매일 HH:MM — (소유자) 헬스체크 경고 + 오늘 일정 + 안 읽은 메일 요약
  (가족) 오늘 일정 + 안 읽은 메일 목록 (LLM 없음)
- reminder / repeat: 지정 시각 1회 / 반복 — "⏰ 알림: …"
- mail_watch: N분마다 Gmail 검색식의 새 메일을 발신자·제목만 알림 (LLM 미사용)
- routine: 지정 시각 1회 / 반복 — 요청문을 대화 대기열에 넣어 AI 가 매번 새로 처리한다 (대화와 같은 경로·같은 제한)
- 먼저 말 걸기 (id=sys:…, 목록·취소 대상이 아님): 5분마다 30분 안에 시작하는 일정 알림, 매일 저녁 오늘까지인 할 일 점검.
  둘 다 LLM 미사용이고 밤(QUIET_HOURS)에는 보내지 않는다

멀티 사용자: 각 잡은 kwargs["user"] 에 주인 이름을 갖고, 그 사람의 DM 으로 보낸다. user 가 없는 잡(멀티 사용자
이전에 만든 것 포함)은 소유자 것이다. 잡 함수는 피클 가능한 모듈 함수여야 해서, 실행에 필요한 객체는 RUNTIME 에 둔다.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from agent import health, weather
from agent.memory import Prefs
from agent.cli_runner import run_cli
from agent.config import Settings
from agent.context import KST
from agent.agy_profile import NotLoggedIn
from agent.router import ExternalContent, binary_for, build_request
from agent.sessions import Store
from agent import todos as todo_mod
from agent.tools import google
from agent.tools.google_auth import NotAuthorized
from agent.users import OWNER_GOOGLE_TOKEN, User, Users

log = logging.getLogger(__name__)

BRIEFING_ID = "daily_briefing"
DEFAULT_BRIEFING_TIME = "07:30"
MIN_WATCH_MINUTES = 5

SYSTEM_PREFIX = "sys:"  # 시스템 잡: 사용자의 예약 목록·취소 대상에서 뺀다
HEARTBEAT_MINUTES = 5
EVENT_LEAD_MINUTES = 30
DEFAULT_EVENING_TIME = "18:00"
QUIET_HOURS = (22, 7)  # 22:00~07:00 에는 먼저 말 걸지 않는다

NOTIFIED_SCHEMA = """
CREATE TABLE IF NOT EXISTS proactive_notified (key TEXT PRIMARY KEY, at REAL NOT NULL);
"""

SEEN_SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_watch_seen (job_id TEXT NOT NULL, msg_id TEXT NOT NULL, PRIMARY KEY (job_id, msg_id));
"""


@dataclass
class Runtime:
    settings: Settings
    client: Any  # Slack AsyncWebClient
    store: Store
    users: Users
    dm_channels: dict[str, str] = field(default_factory=dict)
    apis: dict[str, Any] = field(default_factory=dict)  # 사용자 이름 → Google 호출 (소유자는 google 모듈)
    sched: Any = None  # 이 런타임의 AsyncIOScheduler (주간 점검이 등록된 예약을 볼 때 쓴다)
    submit: Any = None  # async (channel, ts, text, user) — 정기 업무를 대화 대기열에 넣는다 (Agent.submit)

    def user(self, name: str | None) -> User:
        return self.users.by_name(name) or self.users.owner

    def api(self, name: str | None) -> Any:
        u = self.user(name)
        if u.name not in self.apis:
            self.apis[u.name] = google if u.is_owner else google.GoogleApi(u.google_token)
        return self.apis[u.name]


RUNTIME: Runtime | None = None


def _rt() -> Runtime:
    if RUNTIME is None:
        raise RuntimeError("scheduler runtime not initialized")
    return RUNTIME


def owner_of(job) -> str:
    """잡의 주인 이름 (kwargs 에 없으면 소유자)."""
    return job.kwargs.get("user") or _rt().users.owner.name


def jobs_of(sched: AsyncIOScheduler | None, user: str | None) -> list:
    """user 의 잡만. user=None 이면 전부 (1인 구성)."""
    if sched is None:
        return []
    jobs = [j for j in sched.get_jobs() if not j.id.startswith(SYSTEM_PREFIX)]
    return jobs if user is None else [j for j in jobs if owner_of(j) == user]


def _kw(user: str | None) -> dict:
    return {"user": user} if user else {}


async def _dm(user: str | None) -> str:
    rt = _rt()
    u = rt.user(user)
    if u.name not in rt.dm_channels:
        resp = await rt.client.conversations_open(users=u.slack_id)
        rt.dm_channels[u.name] = resp["channel"]["id"]
    return rt.dm_channels[u.name]


async def _post(text: str, tainted_reason: str | None = None, user: str | None = None,
                extra_blocks: list[dict] | None = None) -> None:
    rt = _rt()
    channel = await _dm(user)
    resp = await rt.client.chat_postMessage(channel=channel, text=text[:3000],
                                            blocks=[{"type": "markdown", "text": text[:11000]}, *(extra_blocks or [])])
    if tainted_reason:
        # 외부 텍스트(메일)가 섞인 메시지의 스레드에서 이어지는 대화는 도구 없는 경로로만
        rt.store.mark_tainted(f"{channel}:{resp['ts']}", tainted_reason)


# ---- 잡 함수 (APScheduler 가 호출) ----
async def job_briefing(user: str | None = None) -> None:
    rt = _rt()
    u = rt.user(user)
    api = rt.api(user)
    now = datetime.now(KST)
    parts = [f"## ☀️ {now:%m/%d}({google.WEEKDAYS[now.weekday()]}) 아침 브리핑"]

    checks, bad = [], []
    if u.is_owner:  # 서버 상태 점검은 관리자(소유자)에게만
        checks = await health.run_all(rt.settings, rt.users)
        bad = [c for c in checks if not c.ok]
        if bad:
            parts.append("### ⚠️ 점검 필요\n" + health.format_checks(bad))

    prefs = Prefs(u.vault)  # 사람별 설정: 빼기로 한 항목은 가져오지도 않는다
    if prefs.shows("날씨") and (forecast := await asyncio.to_thread(weather.section, weather_place(user))):
        parts.append(forecast)

    tainted = None
    try:
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if prefs.shows("일정"):
            events = await asyncio.to_thread(api.list_events, start, start + timedelta(days=1))
            parts.append("### 오늘 일정\n" + google.format_events(events, start, start + timedelta(days=1)))
        mails = await asyncio.to_thread(api.list_mail, "is:unread newer_than:1d", 15) if prefs.shows("메일") else None
        if mails is None:
            pass
        elif mails:  # 소유자: 도구 없는 claude / 가족: 자기 agy 계정의 격리된 Gemini(아르곤)가 요약
            listing = "\n".join(f"- {m.sender} | {m.subject} | {m.snippet}" for m in mails)
            summary = None
            try:
                mine = u.settings(rt.settings, rt.users.shared)
                _, req = build_request(mine, "지난 하루 동안 온 안 읽은 메일 중 중요해 보이는 것을 3줄 이내로 요약해줘.",
                                       external=[ExternalContent("gmail:briefing", listing)])
                r = await run_cli(req, binary=binary_for(mine, req))
                summary = r.text if r.ok else (f"요약 실패: {r.error}" if u.is_owner else None)
            except NotLoggedIn:
                pass
            # 가족은 요약이 안 되면(로그인 전·실패) 목록이라도 보여 준다
            parts.append(f"### 안 읽은 메일 {len(mails)}통\n"
                         + (summary or "\n".join(f"- {m.sender} — {m.subject}" for m in mails)))
            tainted = "briefing mail"
        else:
            parts.append("### 안 읽은 메일\n지난 하루 동안 없음")
    except NotAuthorized as e:
        parts.append(f"### Google\n연결 안 됨: {e}")

    if prefs.shows("할 일"):
        parts.append(todo_section(user))
    if prefs.shows("생일") and (birthdays := await birthday_section(api, now.date())):
        parts.append(birthdays)

    if u.is_owner:
        parts.append("### 시스템\n" + ("모두 정상" if not bad else f"{len(checks) - len(bad)}/{len(checks)} 정상"))
    await _post("\n\n".join(parts), tainted, user)


BIRTHDAY_DAYS = 7


async def birthday_section(api: Any, today) -> str | None:
    """오늘부터 일주일 안의 연락처 생일. 연락처 권한이 없거나 실패하면 조용히 뺀다."""
    fetch = getattr(api, "list_contacts", None)
    if fetch is None:
        return None
    try:
        people = await asyncio.to_thread(fetch)
    except Exception as e:
        log.info("birthdays skipped: %s", str(e)[:120])
        return None
    soon = []
    for c in people:
        if not c.birthday:
            continue
        for offset in range(BIRTHDAY_DAYS + 1):
            d = today + timedelta(days=offset)
            if (d.month, d.day) == c.birthday:
                soon.append((offset, d, c.name))
    if not soon:
        return None
    lines = [("🎂 *오늘* " if off == 0 else f"- {d:%m/%d}({google.WEEKDAYS[d.weekday()]}) ") + name
             for off, d, name in sorted(soon)]
    return "### 생일\n" + "\n".join(lines)


def todo_section(user: str | None) -> str:
    """브리핑용: 지난 것·오늘까지인 할 일을 먼저, 나머지는 개수만. 없어도 섹션은 보인다."""
    items = todo_mod.TodoStore(_rt().store.db).list(_rt().user(user).name)
    if not items:
        return "### 할 일\n없음 (`내일까지 보고서 제출 할 일 추가해줘` 처럼 추가)"
    today = datetime.now(KST).date()
    urgent = [t for t in items if (d := t.due_date()) and d <= today]
    rest = len(items) - len(urgent)
    lines = [todo_mod.line(t, today) for t in urgent] or ["오늘까지인 할 일 없음"]
    if rest:
        lines.append(f"그 밖에 {rest}개 (`할 일 보여줘`)")
    return "### 할 일\n" + "\n".join(lines)


def todo_done_blocks(tid: int) -> list[dict]:
    return [{"type": "actions", "elements": [
        {"type": "button", "action_id": "todo_done", "value": str(tid), "style": "primary",
         "text": {"type": "plain_text", "text": "완료"}}]}]


async def job_todo_reminder(todo_id: int, user: str | None = None) -> None:
    """할 일 알림. 그사이 끝냈거나 지웠으면 보내지 않는다."""
    rt = _rt()
    t = todo_mod.TodoStore(rt.store.db).get(todo_id, rt.user(user).name)
    if t is None or t.done:
        return
    due = todo_mod.format_due(t.due)
    await _post(f"📝 할 일 알림: *{t.title}*" + (f" (기한 {due})" if due else "") + f" `#{t.id}`",
                user=user, extra_blocks=todo_done_blocks(t.id))


async def job_reminder(text: str, user: str | None = None) -> None:
    await _post(f"⏰ 알림: {text}", user=user)


async def job_routine(prompt: str, user: str | None = None) -> None:
    """정기 업무: 머리글을 DM 에 올리고, 그 스레드에서 요청을 일반 대화처럼 처리하게 넘긴다."""
    rt = _rt()
    channel = await _dm(user)
    resp = await rt.client.chat_postMessage(channel=channel, text=f"🗓️ 정기 업무: {prompt}")
    if rt.submit is None:
        log.warning("routine skipped (no submit): %s", prompt)
        return
    await rt.submit(channel, resp["ts"], prompt, rt.user(user).name)


def is_quiet(now: datetime) -> bool:
    start, end = QUIET_HOURS
    return now.hour >= start or now.hour < end


def _notify_once(db: sqlite3.Connection, key: str) -> bool:
    """처음 보는 key 면 기록하고 True. 일주일 지난 기록은 지운다."""
    db.executescript(NOTIFIED_SCHEMA)
    now = datetime.now(KST).timestamp()
    with db:
        db.execute("DELETE FROM proactive_notified WHERE at < ?", (now - 7 * 86400,))
        cur = db.execute("INSERT OR IGNORE INTO proactive_notified VALUES (?, ?)", (key, now))
    return cur.rowcount == 1


async def job_heartbeat(user: str | None = None) -> None:
    """곧 시작하는 일정을 한 번씩 알린다 (LLM 미사용)."""
    rt = _rt()
    now = datetime.now(KST)
    if is_quiet(now):
        return
    try:
        events = await asyncio.to_thread(rt.api(user).list_events, now, now + timedelta(minutes=EVENT_LEAD_MINUTES))
    except NotAuthorized:
        return  # 연결 끊김은 브리핑·헬스체크가 알린다
    name = rt.user(user).name
    for ev in events:
        if ev.all_day or ev.start is None or ev.start <= now:
            continue  # 이미 시작한 일정은 알리지 않는다
        if not _notify_once(rt.store.db, f"{name}:event:{ev.id or ev.summary}:{ev.start.isoformat()}"):
            continue
        mins = max(1, round((ev.start - now).total_seconds() / 60))
        where = f" @ {ev.location}" if ev.location else ""
        span = f"{ev.start:%H:%M}" + (f"–{ev.end:%H:%M}" if ev.end else "")
        await _post(f"📅 {mins}분 뒤 일정: *{ev.summary}* ({span}){where}", user=user)


async def job_evening(user: str | None = None) -> None:
    """저녁 점검: 지났거나 오늘까지인 할 일이 남아 있을 때만 한 번 알린다."""
    rt = _rt()
    today = datetime.now(KST).date()
    items = todo_mod.TodoStore(rt.store.db).list(rt.user(user).name)
    urgent = [t for t in items if (d := t.due_date()) and d <= today]
    if not urgent:
        return
    lines = [todo_mod.line(t, today) for t in urgent]
    await _post(f"📌 오늘까지인 할 일이 {len(urgent)}개 남았어요\n" + "\n".join(lines)
                + "\n_끝냈으면 `#번호 했어`, 미루려면 `#번호 내일까지로 바꿔줘`_", user=user)


async def job_mail_watch(query: str, label: str, user: str | None = None) -> None:
    rt = _rt()
    db: sqlite3.Connection = rt.store.db
    db.executescript(SEEN_SCHEMA)
    job_id = _watch_id(query, user)
    mails = await asyncio.to_thread(rt.api(user).list_mail, query, 20)
    seen = {r[0] for r in db.execute("SELECT msg_id FROM mail_watch_seen WHERE job_id=?", (job_id,))}
    first_run = not seen
    new = [m for m in mails if m.id not in seen]
    with db:
        db.executemany("INSERT OR IGNORE INTO mail_watch_seen VALUES (?, ?)", [(job_id, m.id) for m in mails])
    if first_run or not new:  # 첫 실행은 기존 메일을 기준선으로만 기록
        return
    lines = "\n".join(f"- {m.sender} — {m.subject}" for m in new)
    await _post(f"📬 새 메일 ({label}) {len(new)}통\n{lines}", tainted_reason="mail watch", user=user)


# ---- 등록·조회 ----
def create(settings: Settings, client: Any, store: Store, users: Users | str,
           jobs_db: Path | None = None) -> AsyncIOScheduler:
    """jobs_db 를 주면 SQLite 에 예약을 저장해 재시작 후에도 유지한다 (테스트는 메모리).
    users: 사용자 목록 (하위 호환으로 소유자 Slack ID 문자열도 받는다)."""
    global RUNTIME
    if isinstance(users, str):
        users = Users((User("owner", users, "owner", settings.vault, settings.agy_home, OWNER_GOOGLE_TOKEN),))
    RUNTIME = Runtime(settings, client, store, users)
    jobstores = {"default": SQLAlchemyJobStore(url=f"sqlite:///{jobs_db}")} if jobs_db else {}
    RUNTIME.sched = AsyncIOScheduler(jobstores=jobstores, timezone=KST,
                                     job_defaults={"coalesce": True, "misfire_grace_time": 3600})
    return RUNTIME.sched


def _briefing_id(user: str | None) -> str:
    if user is None or user == _rt().users.owner.name:
        return BRIEFING_ID  # 소유자 브리핑 id 는 멀티 사용자 이전과 같다
    return f"{BRIEFING_ID}:{user}"


def ensure_briefing(sched: AsyncIOScheduler, hhmm: str = DEFAULT_BRIEFING_TIME, user: str | None = None) -> None:
    if sched.get_job(_briefing_id(user)) is None:
        set_briefing(sched, hhmm, user)


def set_briefing(sched: AsyncIOScheduler, hhmm: str, user: str | None = None) -> str:
    h, m = (int(x) for x in hhmm.split(":"))
    owner = user if user and user != _rt().users.owner.name else None
    sched.add_job(job_briefing, CronTrigger(hour=h, minute=m, timezone=KST), id=_briefing_id(user),
                  kwargs=_kw(owner), name=f"아침 브리핑 매일 {h:02d}:{m:02d}", replace_existing=True)
    return f"아침 브리핑을 매일 {h:02d}:{m:02d}에 보내드릴게요."


def weather_place(user: str | None = None) -> str:
    return Prefs(_rt().user(user).vault).place() or os.environ.get("AGENT_WEATHER_PLACE", "")


def apply_prefs(sched: AsyncIOScheduler, user: str | None = None) -> None:
    """이 사람의 설정(<Vault>/_Memory/설정.md)대로 브리핑·일정 전 알림·저녁 점검 잡을 맞춘다.

    시작할 때, 가족을 추가·삭제했을 때, 설정을 바꿨을 때 부른다. 꺼 둔 것은 재시작 뒤에도 꺼진 채로 남는다."""
    u = _rt().user(user)
    prefs = Prefs(u.vault)
    name = None if u.is_owner else u.name
    if not prefs.on("briefing"):
        cancel_job(sched, _briefing_id(u.name))
    elif t := prefs.time("briefing"):
        job = sched.get_job(_briefing_id(u.name))
        if job is None or f"매일 {t}" not in job.name:
            set_briefing(sched, t, u.name)
    else:  # 시각을 정한 적이 없으면 지금 등록된 것(또는 서버 기본)을 그대로 둔다
        ensure_briefing(sched, (os.environ.get("AGENT_BRIEFING_TIME") if u.is_owner else None)
                        or DEFAULT_BRIEFING_TIME, u.name)
    if prefs.on("event_alert"):
        sched.add_job(job_heartbeat, IntervalTrigger(minutes=HEARTBEAT_MINUTES), id=_sys_id("heartbeat", u.name),
                      kwargs=_kw(name), name="일정 시작 전 알림", replace_existing=True)
    else:
        cancel_job(sched, _sys_id("heartbeat", u.name))
    if prefs.on("evening"):
        h, m = (int(x) for x in evening_time(u.name).split(":"))
        sched.add_job(job_evening, CronTrigger(hour=h, minute=m, timezone=KST), id=_sys_id("evening", u.name),
                      kwargs=_kw(name), name=f"저녁 할 일 점검 매일 {h:02d}:{m:02d}", replace_existing=True)
    else:
        cancel_job(sched, _sys_id("evening", u.name))


def evening_time(user: str | None = None) -> str:
    return (Prefs(_rt().user(user).vault).time("evening") or os.environ.get("AGENT_EVENING_TIME")
            or DEFAULT_EVENING_TIME)


def briefing_time(sched: AsyncIOScheduler, user: str | None = None) -> str | None:
    """지금 등록된 아침 브리핑 시각 HH:MM (꺼져 있으면 None)."""
    job = sched.get_job(_briefing_id(_rt().user(user).name))
    m = re.search(r"(\d{2}:\d{2})", job.name) if job else None
    return m.group(1) if m else None


def prune(sched: AsyncIOScheduler) -> int:
    """시작할 때 한 번: 시스템 잡은 모두 지우고(곧 다시 등록된다), 목록에서 빠진 사용자의 예약도 지운다.

    사용자 이름이 바뀌거나 가족을 뺐을 때 옛 잡이 남아 알림이 두 번 가거나 엉뚱한 사람에게 가는 것을 막는다."""
    names = {u.name for u in _rt().users.users}
    gone = [j.id for j in sched.get_jobs()
            if j.id.startswith(SYSTEM_PREFIX) or (j.kwargs.get("user") and j.kwargs["user"] not in names)]
    for jid in gone:
        sched.remove_job(jid)
    return len(gone)


def _sys_id(kind: str, user: str | None) -> str:
    return f"{SYSTEM_PREFIX}{kind}:{user or _rt().users.owner.name}"


def ensure_proactive(sched: AsyncIOScheduler, user: str | None = None, evening: str = DEFAULT_EVENING_TIME) -> None:
    """먼저 말 걸기 잡을 (다시) 등록한다. 시작할 때마다 불러 설정 변경이 반영되게 한다."""
    owner = user if user and user != _rt().users.owner.name else None
    sched.add_job(job_heartbeat, IntervalTrigger(minutes=HEARTBEAT_MINUTES), id=_sys_id("heartbeat", user),
                  kwargs=_kw(owner), name="일정 시작 전 알림", replace_existing=True)
    h, m = (int(x) for x in evening.split(":"))
    sched.add_job(job_evening, CronTrigger(hour=h, minute=m, timezone=KST), id=_sys_id("evening", user),
                  kwargs=_kw(owner), name=f"저녁 할 일 점검 매일 {h:02d}:{m:02d}", replace_existing=True)


def add_reminder(sched: AsyncIOScheduler, when: datetime, text: str, user: str | None = None) -> str:
    if when <= datetime.now(KST):
        raise ValueError("이미 지난 시각입니다.")
    jid = f"reminder:{uuid.uuid4().hex[:8]}"
    sched.add_job(job_reminder, DateTrigger(run_date=when), args=[text], kwargs=_kw(user), id=jid,
                  name=f"{when:%m/%d %H:%M} 알림: {text[:40]}")
    return jid


def add_todo_reminder(sched: AsyncIOScheduler, when: datetime, todo_id: int, title: str,
                      user: str | None = None) -> str:
    if when <= datetime.now(KST):
        raise ValueError("이미 지난 시각입니다.")
    jid = f"todo:{todo_id}:{uuid.uuid4().hex[:6]}"
    sched.add_job(job_todo_reminder, DateTrigger(run_date=when), args=[todo_id], kwargs=_kw(user), id=jid,
                  name=f"{when:%m/%d %H:%M} 할 일 알림: {title[:40]}")
    return jid


def cancel_job(sched: AsyncIOScheduler | None, job_id: str | None) -> None:
    if sched is not None and job_id and sched.get_job(job_id):
        sched.remove_job(job_id)


REPEATS = ("daily", "weekdays", "weekends", "weekly", "monthly")
WEEKDAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def describe_repeat(repeat: str, weekdays: list[str] | None = None, day: int | None = None) -> str:
    if repeat == "daily":
        return "매일"
    if repeat == "weekdays":
        return "평일"
    if repeat == "weekends":
        return "주말"
    if repeat == "weekly":
        return "매주 " + "·".join(google.WEEKDAYS[WEEKDAY_KEYS.index(d)] for d in weekdays or []) + "요일"
    return f"매월 {day}일"


def _repeat_trigger(hhmm: str, repeat: str, weekdays: list[str] | None, day: int | None) -> tuple[CronTrigger, str]:
    """repeat: daily | weekdays | weekends | weekly(weekdays 필요) | monthly(day 필요). (트리거, "매일 08:00") 을 돌려준다."""
    h, m = (int(x) for x in hhmm.split(":"))
    if repeat not in REPEATS:
        raise ValueError(f"알 수 없는 반복: {repeat}")
    days = [d for d in WEEKDAY_KEYS if d in (weekdays or [])]  # 요일 순서로 정리
    if repeat == "weekly" and not days:
        raise ValueError("어느 요일에 알릴지 알려 주세요.")
    if repeat == "monthly" and not (day and 1 <= day <= 31):
        raise ValueError("매월 며칠에 알릴지 알려 주세요.")
    dow = {"weekdays": "mon-fri", "weekends": "sat,sun", "weekly": ",".join(days)}.get(repeat)
    trigger = CronTrigger(hour=h, minute=m, day_of_week=dow, day=day if repeat == "monthly" else None, timezone=KST)
    return trigger, f"{describe_repeat(repeat, days, day)} {h:02d}:{m:02d}"


def add_recurring(sched: AsyncIOScheduler, hhmm: str, repeat: str, text: str,
                  weekdays: list[str] | None = None, day: int | None = None, user: str | None = None) -> str:
    """반복 알림 (고정 문구)."""
    trigger, label = _repeat_trigger(hhmm, repeat, weekdays, day)
    jid = f"repeat:{uuid.uuid4().hex[:8]}"
    sched.add_job(job_reminder, trigger, args=[text], kwargs=_kw(user), id=jid, name=f"{label} 알림: {text[:40]}")
    return jid


def add_routine(sched: AsyncIOScheduler, when: datetime, repeat: str, prompt: str,
                weekdays: list[str] | None = None, day: int | None = None, user: str | None = None) -> str:
    """정기 업무. repeat=none 이면 when 에 한 번, 아니면 when 의 시각에 반복."""
    jid = f"routine:{uuid.uuid4().hex[:8]}"
    if repeat == "none":
        if when <= datetime.now(KST):
            raise ValueError("이미 지난 시각입니다.")
        trigger, label = DateTrigger(run_date=when), f"{when:%m/%d %H:%M}"
    else:
        trigger, label = _repeat_trigger(f"{when:%H:%M}", repeat, weekdays, day)
    sched.add_job(job_routine, trigger, args=[prompt], kwargs=_kw(user), id=jid,
                  name=f"{label} 정기 업무: {prompt[:40]}")
    return jid


def _watch_id(query: str, user: str | None) -> str:
    if user is None or user == _rt().users.owner.name:
        return f"mailwatch:{query}"
    return f"mailwatch:{user}:{query}"


def add_mail_watch(sched: AsyncIOScheduler, query: str, minutes: int, label: str, user: str | None = None) -> str:
    minutes = max(MIN_WATCH_MINUTES, minutes)
    jid = _watch_id(query, user)
    sched.add_job(job_mail_watch, IntervalTrigger(minutes=minutes), args=[query, label], kwargs=_kw(user), id=jid,
                  name=f"메일 감시 {minutes}분마다: {label}", replace_existing=True,
                  next_run_time=datetime.now(KST))
    return jid


def list_jobs(sched: AsyncIOScheduler, user: str | None = None) -> str:
    jobs = jobs_of(sched, user)
    if not jobs:
        return "등록된 예약 작업이 없습니다."
    lines = ["*예약 작업*"]
    for j in jobs:
        nxt = f"{j.next_run_time.astimezone(KST):%m/%d %H:%M}" if j.next_run_time else "-"
        lines.append(f"- `{j.id}` {j.name} (다음 {nxt})")
    return "\n".join(lines)


def remove(sched: AsyncIOScheduler, job_id: str, user: str | None = None) -> bool:
    """본인 잡만 지울 수 있다 (user=None 이면 1인 구성)."""
    job = sched.get_job(job_id)
    if job is None or job.id.startswith(SYSTEM_PREFIX) or (user is not None and owner_of(job) != user):
        return False
    sched.remove_job(job_id)
    return True
