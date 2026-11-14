"""새 메일 확인: 중요한 메일만 골라 알리고, 일정·할 일이 들어 있으면 [승인] 버튼으로 등록을 제안한다.

- Python 이 주기적으로 받은편지함의 새 메일을 가져온다 (처음 실행은 기준선만 기록)
- 메일 본문은 외부 텍스트 → 도구 없는 엔진이 JSON 으로만 분류·추출한다 (요약, 일정 제목·시각·장소, 할 일·기한)
- 캘린더·할 일에 실제로 넣는 것은 Slack [승인] 뒤에만 한다 (agent.actions 의 승인 흐름을 그대로 쓴다)
- 기준 학습: 사용자가 정한 메일 기준(<Vault>/_Memory/메일 기준.md)을 따른다. '알리지 않음' 은 AI 에게 묻지도 않고 넘기고,
  '항상 알림' 은 반드시 알리고, 그 밖의 줄은 분류 기준으로 AI 에게 준다. 알림마다 [이런 메일 알리지 않기] 버튼이 있다
- 소유자는 도구 없는 claude, 가족은 자기 agy 계정의 격리된 Gemini(아르곤)가 분류한다 (router.toolless).
  밤(QUIET_HOURS)에는 확인하지 않고 아침 첫 확인 때 한꺼번에 본다
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from agent import scheduler
from agent.actions import PendingStore, approval_blocks, proposal_from
from agent.agy_profile import NotLoggedIn
from agent.cli_runner import run_cli
from agent.context import KST, build_context
from agent.memory import MailRules
from agent.router import toolless
from agent.security import UNTRUSTED_SYSTEM_PROMPT, wrap_untrusted
from agent.tools.google_auth import NotAuthorized

log = logging.getLogger(__name__)

DEFAULT_MINUTES = 60
MIN_MINUTES = 15
MAX_PER_RUN = 5  # 한 번에 AI 에게 보이는 메일 수 (나머지는 다음 확인 때)
QUERY = "in:inbox newer_than:2d -category:promotions -category:social"

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "index": {"type": "integer", "description": "메일 번호 (mail #N 의 N)"},
                "important": {"type": "boolean"},
                "kind": {"type": "string", "enum": ["event", "todo", "info"]},
                "summary": {"type": "string", "description": "한국어 1~2문장 요약"},
                "event_title": {"type": "string", "description": "kind=event: 캘린더에 넣을 제목 (예: ○○ 2차 면접)"},
                "event_start": {"type": "string", "description": "kind=event: ISO 8601 (+09:00)"},
                "event_end": {"type": "string", "description": "kind=event: 메일에 있으면 ISO 8601 (+09:00)"},
                "event_location": {"type": "string"},
                "todo_title": {"type": "string", "description": "kind=todo: 해야 할 일 (예: 입사 서류 제출)"},
                "todo_due": {"type": "string", "description": "kind=todo: 기한 YYYY-MM-DD (없으면 비움)"},
            },
            "required": ["index", "important", "kind", "summary"],
        }},
    },
    "required": ["items"],
}

SYSTEM = (
    UNTRUSTED_SYSTEM_PROMPT + " You triage a Korean user's new emails for their personal assistant. "
    "For each mail return one item. important=true only if the user personally needs to know or act: a confirmed or "
    "proposed appointment (interview, meeting, reservation), a request with a deadline, a bill or payment due, or a "
    "personal message from a real person. Newsletters, promotions, automated notifications, receipts and security "
    "notices without required action are important=false. "
    "kind=event when the mail fixes a date and time the user should attend (fill event_* using the date table; all "
    "times KST); kind=todo when it asks the user to do something (fill todo_title, todo_due if a deadline is given); "
    "otherwise kind=info. Never invent dates or times that are not in the mail."
)


def _job_id(user: str | None) -> str:
    return scheduler._sys_id("mailtriage", user)


def ensure(sched: AsyncIOScheduler, user: str | None = None, minutes: int = DEFAULT_MINUTES) -> None:
    """새 메일 확인 잡을 (다시) 등록한다. minutes <= 0 이면 끈다."""
    jid = _job_id(user)
    if minutes <= 0:
        scheduler.cancel_job(sched, jid)
        return
    minutes = max(MIN_MINUTES, minutes)
    owner = user if user and user != scheduler._rt().users.owner.name else None
    sched.add_job(job_mail_triage, IntervalTrigger(minutes=minutes), id=jid, kwargs=scheduler._kw(owner),
                  name=f"새 메일 확인 {minutes}분마다", replace_existing=True,
                  next_run_time=datetime.now(KST) + timedelta(minutes=1))


async def job_mail_triage(user: str | None = None) -> None:
    rt = scheduler._rt()
    u = rt.user(user)
    if scheduler.is_quiet(datetime.now(KST)):
        return
    api = rt.api(user)
    try:
        mails = await asyncio.to_thread(api.list_mail, QUERY, 20)
    except (NotAuthorized, FileNotFoundError):
        return  # 연결 끊김(가족은 아직 연결 전일 수도)은 브리핑·헬스체크가 알린다
    db = rt.store.db
    db.executescript(scheduler.SEEN_SCHEMA)
    key = f"triage:{u.name}"
    seen = {r[0] for r in db.execute("SELECT msg_id FROM mail_watch_seen WHERE job_id=?", (key,))}

    def mark(ms) -> None:
        with db:
            db.executemany("INSERT OR IGNORE INTO mail_watch_seen VALUES (?, ?)", [(key, m.id) for m in ms])

    if not seen:  # 첫 실행: 지금 있는 메일은 기준선으로만 기록
        mark(mails)
        return
    rules = MailRules(u.vault)
    fresh = [m for m in mails if m.id not in seen][::-1]  # 오래된 것부터
    muted = [m for m in fresh if rules.verdict(m.sender, m.subject) == "mute"]
    mark(muted)  # 알리지 않기로 한 메일은 AI 에게 보이지도 않는다
    new = [m for m in fresh if m not in muted][:MAX_PER_RUN]
    if not new:
        return
    blocks = []
    for i, m in enumerate(new, 1):
        try:
            body = await asyncio.to_thread(api.mail_body, m.id)
        except Exception as e:  # 본문을 못 읽으면 미리보기로
            log.warning("mail body failed: %s", e)
            body = m.snippet
        blocks.append(wrap_untrusted(f"보낸 사람: {m.sender}\n제목: {m.subject}\n받은 때: {m.date}\n\n{body}", f"mail #{i}"))
    notes = rules.list()
    guide = ("[사용자가 정한 기준 — 아래 일반 기준보다 먼저 따른다]\n" + "\n".join(f"- {r}" for r in notes) + "\n\n") if notes else ""
    try:
        req, binary = toolless(
            u.settings(rt.settings, rt.users.shared),
            f"{build_context()}\n\n{guide}" + "\n\n".join(blocks) + f"\n\n위 메일 {len(new)}통을 분류하라.",
            system=SYSTEM, schema=SCHEMA, budget="0.10",
        )
    except NotLoggedIn:
        return  # 가족이 아직 agy 로그인 전: 표시하지 않았으므로 로그인 뒤에 다시 본다
    r = await run_cli(req, binary=binary)
    data = (r.raw or {}).get("structured_output") if r.ok else None
    if not isinstance(data, dict):
        log.warning("mail triage failed: %s", r.error)
        return  # 표시하지 않았으므로 다음 확인 때 다시 본다
    mark(new)
    for it in data.get("items") or []:
        idx = it.get("index")
        if not (isinstance(idx, int) and 1 <= idx <= len(new)):
            continue
        mail = new[idx - 1]
        if it.get("important") or rules.verdict(mail.sender, mail.subject) == "always":
            await _notify(user, u.name, mail, it)


async def _notify(user: str | None, owner: str, mail, it: dict) -> None:
    rt = scheduler._rt()
    channel = await scheduler._dm(user)
    summary = " ".join(str(it.get("summary") or "").split())[:500]
    text = f"📬 *{mail.subject}*\n{mail.sender}\n{summary}"
    pending, aid, extra = PendingStore(rt.store.db), None, []
    if p := proposal_from(it):
        kind, payload, title, lines = p
        aid = pending.add("triage", kind, payload, owner)
        extra = approval_blocks(aid, title, lines)
    if m := re.search(r"[\w.+-]+@[\w.-]+", mail.sender):  # 주소만 버튼 값으로 쓴다 (표시 이름은 외부 텍스트)
        extra.append({"type": "actions", "elements": [
            {"type": "button", "action_id": "triage_mute", "value": m.group(0),
             "text": {"type": "plain_text", "text": "이런 메일 알리지 않기"}}]})
    resp = await rt.client.chat_postMessage(channel=channel, text=text[:3000],
                                            blocks=[{"type": "markdown", "text": text}, *extra])
    thread_key = f"{channel}:{resp['ts']}"
    rt.store.mark_tainted(thread_key, "mail triage")  # 메일 내용이 섞인 메시지 → 이어지는 대화는 도구 없는 경로로
    if aid:
        pending.rekey(aid, thread_key)
