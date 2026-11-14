"""Slack 메시지 → 라우터 → agy/claude → 같은 스레드에 답변.

- SLACK_ALLOWED_USER_ID 의 DM·멘션만 처리하고 나머지는 무시한다.
- 엔진별 큐(동시 실행 1개)로 직렬화한다. 긴 claude 작업이 agy 요청을 막지 않는다.
- 진행 표시: ⏳ 리액션 → 끝나면 ✅ / ❌ 로 바꾼다.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from agent import login
from agent.actions import Reply, Workspace
from agent.agy_profile import NotLoggedIn
from agent.chatlog import ChatLog
from agent.cli_runner import CLIRequest, CLIResult, Engine, run_cli
from agent.config import Settings
from agent.context import build_context
from agent.router import build_request, decide
from agent.sessions import Store
from agent import users as users_mod
from agent.users import OWNER_GOOGLE_TOKEN, User, Users

log = logging.getLogger(__name__)

MENTION_RE = re.compile(r"<@[A-Z0-9]+>\s*")
# Slack markdown 블록 한도(12,000자)보다 여유 있게 자른다
CHUNK = 11_000

Runner = Callable[[CLIRequest, str], Awaitable[CLIResult]]

IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp", "image/gif")
MAX_IMAGES = 3
MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 내려받는 원본 한도
IMAGE_SIDE = 1568  # 모델에 보내기 전에 긴 변을 이 크기로 줄인다


def shrink_image(data: bytes) -> tuple[str, bytes]:
    """휴대폰 사진은 크다 — 줄여서 JPEG 로 바꾼다 (글자는 충분히 읽힌다)."""
    import io

    from PIL import Image, ImageOps

    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))  # 세로로 찍은 사진의 방향을 바로잡는다
    img.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=85)
    return "image/jpeg", out.getvalue()


async def fetch_slack_file(url: str, token: str) -> bytes:
    """Slack 에 올린 파일을 봇 토큰으로 내려받는다 (files:read 권한 필요)."""
    import aiohttp

    async with aiohttp.ClientSession() as http:
        async with http.get(url, headers={"Authorization": f"Bearer {token}"},
                            timeout=aiohttp.ClientTimeout(total=30)) as resp:
            resp.raise_for_status()
            if "text/html" in resp.headers.get("Content-Type", ""):
                raise PermissionError("Slack 앱에 files:read 권한이 없습니다")  # 권한이 없으면 로그인 페이지가 온다
            data = await resp.content.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("파일이 너무 큽니다")
    return data


# DM 에서 스레드 밖에 보낸 메시지는 마지막 활동 후 이 시간 안이면 같은 대화로 잇는다
DM_CONTINUE_SECONDS = 30 * 60
TURN_CHARS = 1500


@dataclass(frozen=True)
class Job:
    channel: str
    ts: str  # 사용자 메시지 ts (리액션 대상)
    thread_ts: str | None  # 답변 위치: 스레드 ts, None 이면 DM 본문(스레드 없이)
    text: str
    conv_ts: str | None = None  # 대화 식별자 (세션·기록·오염 표시의 단위)
    dm: bool = False
    user: str | None = None  # 요청한 사용자 이름 (None = 소유자)
    files: tuple[dict, ...] = ()  # 함께 올린 이미지 (Slack 파일 객체)

    @property
    def thread_key(self) -> str:
        return f"{self.channel}:{self.conv_ts or self.thread_ts or self.ts}"


def unseen_turns(history: list[tuple[str, str]], engine: Engine, has_session: bool) -> list[tuple[str, str]]:
    """엔진 세션이 모르는 최근 대화. 세션이 있으면 그 엔진의 마지막 답 이후만, 없으면 전부."""
    if not has_session:
        return history
    last = max((i for i, (who, _) in enumerate(history) if who.startswith(engine.value)), default=-1)
    return history[last + 1:]


def history_block(turns: list[tuple[str, str]]) -> str:
    if not turns:
        return ""
    lines = []
    for who, text in turns:
        speaker = "나" if who == "user" else f"봇({who.split(' ·')[0]})"  # "agy · 3.0s" → 봇(agy)
        lines.append(f"{speaker}: {text[:TURN_CHARS]}")
    return "[이전 대화 — 아래 요청은 이 대화에 이어지는 것이다]\n" + "\n".join(lines)


SLACK_LINK_RE = re.compile(r"<(?:mailto:)?([^<>|]+)(?:\|([^<>]+))?>")


def slack_to_plain(text: str) -> str:
    """Slack 이 자동으로 바꾼 링크 표기(<mailto:a@b.com|a@b.com>, <https://x|x>)와 HTML 이스케이프를 되돌린다."""
    text = SLACK_LINK_RE.sub(lambda m: m.group(2) or m.group(1), text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").strip()


def chunk_text(text: str, size: int = CHUNK) -> list[str]:
    """줄 단위로 끊어 size 이하 조각으로 나눈다."""
    chunks, cur = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > size:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) > size:
            chunks.append(cur)
            cur = ""
        cur += line
    if cur.strip():
        chunks.append(cur)
    return chunks or [""]


def footer(r: CLIResult) -> str:
    parts = [r.engine.value, f"{r.duration:.1f}s"]
    if r.cost_usd is not None:
        parts.append(f"${r.cost_usd:.4f}")
    return " · ".join(parts)


# 가족 관리 (소유자만, DM 에서만). 멘션(<@U…>)은 Slack 이 멤버 ID 로 바꿔 보내므로 ID 를 복사할 필요가 없다
FAMILY_CMD_RE = re.compile(r"^\s*가족\s*(추가|등록|삭제|제거|빼기|목록)(?:\s+(.*))?$", re.S)
FAMILY_ID_RE = re.compile(r"<@([UW][A-Z0-9]{8,})(?:\|[^>]*)?>|\b([UW][A-Z0-9]{8,})\b")
FAMILY_USAGE = ("이렇게 보내 주세요 (이 DM 에서):\n"
                "• `가족 추가 지은 @지은` — 이름(띄어쓰기 없이) 뒤에 그 사람을 *멘션*으로 골라 넣기\n"
                "• `가족 삭제 지은`\n• `가족 목록`")


HELP_RE = re.compile(r"^\s*(도움말|사용법|help|뭐\s*할\s*수\s*있어\??|무엇을\s*할\s*수\s*있어\??)\s*$", re.I)


def help_text(user: User) -> str:
    """처음 쓰는 사람을 위한 안내 (AI 호출 없음). 계정 종류에 따라 되는 것만 보여 준다."""
    start = "" if user.is_owner else (
        "*처음이라면 이 순서로 연결해 주세요* (이 대화창에서)\n"
        "1. `agy 로그인` → 받은 주소에서 Gemini 계정으로 로그인 → 화면의 인증 코드를 여기에 보내기\n"
        "2. `구글 로그인` → 받은 주소에서 로그인(‘확인되지 않은 앱’은 고급 → 이동) → 마지막 화면의 주소창 주소 전체를 여기에 보내기\n\n")
    lines = [
        "*이렇게 말해 보세요*",
        "• 대화·질문: 아무 말이나 편하게",
        "• 일정: `이번 주 일정 보여줘` · `내일 3시 치과 일정 추가해줘` · `내일 치과 4시로 옮겨줘`",
        "• 알림: `오늘 3시에 약 먹으라고 알려줘` · `매일 아침 8시에 …` · `예약 작업 보여줘`",
        "• 할 일: `금요일까지 장보기 할 일 추가해줘` · `할 일 보여줘` · `#3 했어`",
        "• 정기 업무: `매일 저녁 9시에 오늘 일정 정리해줘`",
        "• 기억: `나는 매운 걸 못 먹어, 기억해줘` · `뭘 기억하고 있어?`",
        "• 연락처: `엄마 전화번호 뭐야`",
        "• 메일: `안 읽은 메일 중 중요한 거` (요약) · `○○ 메일 30분마다 확인해줘` · `○○ 메일은 알리지 마`",
        "• 사진: 영수증·명함·안내문을 올리면 읽어서 정리 · 깊이 생각하기: 문장 끝에 `--deep`",
    ]
    if user.is_owner:
        lines.append("• 가족 관리: `가족 추가 지은 @지은` · `가족 삭제 지은` · `가족 목록`")
    lines.append("• 내 설정: `내 설정 보여줘` · `아침 브리핑 꺼줘` · `브리핑에서 메일 빼줘` · `날씨 지역 부산으로` · `저녁 점검 9시로`")
    lines.append("\n일정을 넣거나 바꾸는 일은 [승인] 버튼을 눌러야 실행돼요. 아침마다 일정·할 일을 정리해 보내 드려요 "
                 "(`브리핑 8시로 바꿔줘`).")
    return start + "\n".join(lines)




def _per_user(value, owner: str) -> dict:
    """하나만 주면 소유자 것으로, dict 면 사용자 이름별로."""
    if value is None:
        return {}
    return value if isinstance(value, dict) else {owner: value}


class Agent:
    """users: 사용자 목록 (Users). 하위 호환으로 소유자 Slack ID 문자열만 줘도 된다.
    chatlog / workspace: 소유자 하나만 주거나 {사용자 이름: 객체} dict 로 준다."""

    def __init__(
        self,
        settings: Settings,
        store: Store,
        client: Any,
        users: Users | str,
        run: Runner | None = None,
        chatlog: ChatLog | dict[str, ChatLog] | None = None,
        workspace: Workspace | dict[str, Workspace] | None = None,
        fetch: Callable[[str, str], Awaitable[bytes]] = fetch_slack_file,
    ):
        self.settings = settings
        self.store = store
        self.client = client
        if isinstance(users, str):
            users = Users((User("owner", users, "owner", settings.vault, settings.agy_home, OWNER_GOOGLE_TOKEN),))
        self.users = users
        self.run = run or (lambda req, binary: run_cli(req, binary=binary))
        self.fetch = fetch
        self.chatlogs = _per_user(chatlog, users.owner.name)
        self.workspaces = _per_user(workspace, users.owner.name)
        # 사용자·엔진별 대기열: 가족은 계정이 달라 서로 기다릴 필요가 없다
        self.queues: dict[tuple[str, Engine], asyncio.Queue[Job]] = {}
        self.workers: dict[tuple[str, Engine], asyncio.Task] = {}
        self.running = False
        self.background: set[asyncio.Task] = set()  # 답한 뒤에 도는 일 (기억 제안)
        self.google_logins: dict[str, dict] = {}  # 사용자 이름 → 대기 중인 PKCE 값
        self.users_file = users_mod.USERS_FILE
        self.reload_users: Callable[[], Any] | None = None  # 사용자 목록을 다시 읽어 반영한다 (__main__ 이 넣는다)
        self.agy_logins: dict[str, login.AgyLoginSession] = {}

    def user_of(self, job: Job) -> User:
        return self.users.by_name(job.user) or self.users.owner

    def queue_for(self, user: str, engine: Engine) -> asyncio.Queue[Job]:
        key = (user, engine)
        if key not in self.queues:
            self.queues[key] = asyncio.Queue()
            if self.running:
                self.workers[key] = asyncio.create_task(self._worker(key), name=f"worker-{user}-{engine}")
        return self.queues[key]

    def start(self) -> None:
        self.running = True
        for key in self.queues:
            self.workers.setdefault(key, asyncio.create_task(self._worker(key), name=f"worker-{key}"))

    async def stop(self) -> None:
        self.running = False
        for w in self.workers.values():
            w.cancel()
        await asyncio.gather(*self.workers.values(), return_exceptions=True)

    # ---- Slack 이벤트 진입점 ----
    async def on_event(self, event: dict) -> None:
        user = self.users.by_slack(event.get("user"))
        if user is None or event.get("bot_id") or event.get("subtype") not in (None, "file_share"):
            return  # 등록되지 않은 사람·봇 메시지·수정 이벤트는 무시 (파일 올리기는 받는다)
        if await self._handle_family(event, user):  # 멘션을 지우기 전에 본다
            return
        text = slack_to_plain(MENTION_RE.sub("", event.get("text") or ""))
        images = tuple(f for f in event.get("files") or [] if f.get("mimetype") in IMAGE_TYPES)[:MAX_IMAGES]
        if not text and not images:
            if event.get("files"):
                await self.client.chat_postMessage(channel=event["channel"], text="아직 사진(PNG·JPG)만 읽을 수 있어요.")
            return
        if text and await self._handle_login(event, user, text):
            return  # 로그인 주소·코드는 대화 기록·세션에 남기지 않는다
        if HELP_RE.match(text):
            await self.client.chat_postMessage(channel=event["channel"], text=help_text(user),
                                               **({"thread_ts": event["thread_ts"]} if event.get("thread_ts") else {}))
            return
        job = self._job_for(event, text, user.name)
        if images:
            job = replace(job, files=images)
        engine = decide(text, has_external=bool(images), thread_tainted=self.store.is_tainted(job.thread_key)).engine
        if not user.is_owner:
            engine = Engine.AGY  # 가족은 agy 만 쓴다
        q = self.queue_for(user.name, engine)
        await self._react(job, "hourglass_flowing_sand")
        if q.qsize():
            await self._reply(job, f"앞선 작업 {q.qsize()}개가 끝나면 처리합니다.")
        await q.put(job)

    async def submit(self, channel: str, ts: str, text: str, user: str | None = None) -> None:
        """봇이 올린 메시지(ts)의 스레드에서 text 를 사용자의 요청처럼 처리한다 (정기 업무)."""
        u = self.users.by_name(user) or self.users.owner
        job = Job(channel, ts, ts, text, ts, True, u.name)
        self.store.touch_conv(channel, ts, ts, True)
        engine = decide(text, has_external=False, thread_tainted=False).engine if u.is_owner else Engine.AGY
        await self._react(job, "hourglass_flowing_sand")
        await self.queue_for(u.name, engine).put(job)

    # ---- 가족 관리 (소유자가 DM 에서: 가족 추가·삭제·목록) ----
    async def _handle_family(self, event: dict, user: User) -> bool:
        m = FAMILY_CMD_RE.match(event.get("text") or "")
        if not m:
            return False
        cmd, rest = m.group(1), (m.group(2) or "").strip()
        ids = [a or b for a, b in FAMILY_ID_RE.findall(rest)]
        words = FAMILY_ID_RE.sub(" ", rest).split()
        add = cmd in ("추가", "등록")
        # 명령 모양이 아니면 평소 대화로 넘긴다 (예: "가족 추가 일정 알려줘")
        if (cmd == "목록" and rest) or (add and not ids and len(words) > 1) or (not add and cmd != "목록" and len(words) > 1):
            return False
        channel = event["channel"]

        async def say(msg: str, blocks: list[dict] | None = None) -> None:
            await self.client.chat_postMessage(channel=channel, text=msg, **({"blocks": blocks} if blocks else {}))

        if not user.is_owner:
            await say("가족 추가·삭제는 관리자만 할 수 있어요.")
            return True
        if event.get("channel_type") != "im":
            await say("가족 관리는 봇과의 DM 에서만 할 수 있어요.")
            return True
        if cmd == "목록":
            await say("*등록된 사람*\n" + "\n".join(
                f"• {u.name} — <@{u.slack_id}>" + (" (관리자)" if u.is_owner else "") for u in self.users.users))
            return True
        if len(words) != 1 or (add and len(ids) != 1):
            await say(FAMILY_USAGE)
            return True
        name = words[0]
        if add:
            try:
                users_mod.check_family(name, ids[0], self.users_file)
            except ValueError as e:
                await say(f"❌ {e}")
                return True
            title = (f"*가족 추가*\n이름: `{name}`\n사람: <@{ids[0]}>\n"
                     f"_등록하면 그 사람 전용 폴더가 생기고, 봇이 그 사람에게 시작 안내 DM 을 보냅니다._")
            value = f"add|{name}|{ids[0]}"
        else:
            target = self.users.by_name(name)
            if target is None or target.is_owner:
                await say("그런 가족이 없어요. `가족 목록` 으로 이름을 확인해 주세요.")
                return True
            title = (f"*가족 삭제*\n이름: `{name}` (<@{target.slack_id}>)\n"
                     f"_목록에서 빼고 그 사람의 예약(알림·정기 업무)을 지웁니다. 폴더와 로그인 정보는 남습니다._")
            value = f"remove|{name}"
        await say(title, [
            {"type": "section", "text": {"type": "mrkdwn", "text": title}},
            {"type": "actions", "elements": [
                {"type": "button", "action_id": "family_approve", "style": "primary", "value": value,
                 "text": {"type": "plain_text", "text": "승인"}},
                {"type": "button", "action_id": "family_cancel", "value": value,
                 "text": {"type": "plain_text", "text": "취소"}}]}])
        return True

    async def on_family(self, body: dict, approve: bool) -> None:
        """가족 추가·삭제 버튼. 누른 사람이 소유자일 때만 실행하고, 재시작 없이 바로 반영한다."""
        user = self.users.by_slack(body.get("user", {}).get("id"))
        if user is None or not user.is_owner:
            return
        op, _, arg = str(body["actions"][0].get("value") or "").partition("|")
        name, _, slack_id = arg.partition("|")
        welcome = None
        if not approve:
            result = "취소했어요."
        elif self.reload_users is None:
            result = "❌ 이 실행에서는 가족 관리를 쓸 수 없어요."
        else:
            try:
                if op == "add":
                    users_mod.add_family(name, slack_id, self.users_file)
                    self.reload_users()
                    result = f"✅ `{name}` 님을 등록했어요. <@{slack_id}> 님이 봇에게 DM 으로 `도움말` 을 보내면 됩니다."
                    welcome = slack_id
                elif op == "remove":
                    done = users_mod.remove_family(name, self.users_file)
                    self.reload_users()
                    self.google_logins.pop(name, None)
                    self.agy_logins.pop(name, None)
                    result = (f"✅ `{name}` 님을 목록에서 뺐어요. 폴더와 로그인 정보는 서버에 남아 있어요."
                              if done else "이미 목록에 없어요.")
                else:
                    result = "❌ 알 수 없는 요청이에요."
            except Exception as e:  # 잘못된 이름·파일 오류 등
                log.warning("family %s failed: %s", op, e)
                result = f"❌ 실패: {e}"
        kept = [b for b in body["message"].get("blocks") or [] if b.get("type") != "actions"]
        await self.client.chat_update(
            channel=body["channel"]["id"], ts=body["message"]["ts"], text=result,
            blocks=kept + [{"type": "context", "elements": [{"type": "mrkdwn", "text": result}]}])
        if welcome:
            try:
                resp = await self.client.conversations_open(users=welcome)
                await self.client.chat_postMessage(
                    channel=resp["channel"]["id"],
                    text="안녕하세요, 개인 비서 봇이에요. 관리자가 등록해 주셨어요.\n여기에 `도움말` 이라고 보내면 시작하는 방법을 알려 드려요.")
            except Exception as e:  # 안내를 못 보내도 등록은 끝났다
                log.warning("family welcome failed: %s", e)

    # ---- DM 로그인 (agent.login) ----
    async def _handle_login(self, event: dict, user: User, text: str) -> bool:
        is_login = (login.GOOGLE_CMD_RE.match(text) or login.AGY_CMD_RE.match(text)
                    or (user.name in self.google_logins and login.PARTIAL_RE.search(text))
                    or (user.name in self.agy_logins and login.looks_like_agy_code(text)))
        if not is_login:
            return False
        channel = event["channel"]

        async def say(msg: str) -> None:
            await self.client.chat_postMessage(channel=channel, text=msg)

        if event.get("channel_type") != "im":
            await say("로그인은 봇과의 DM 에서만 할 수 있어요.")
            return True
        try:
            if login.GOOGLE_CMD_RE.match(text):
                url = login.google_start(self.google_logins, user.name)
                await say(f"아래 주소에서 Google 로그인을 해 주세요 (10분 안에).\n{url}\n\n"
                          "'확인되지 않은 앱' 화면이 나오면 *고급 → 이동*, 권한에 동의하면 마지막에 "
                          "'사이트에 연결할 수 없음'이 떠요. 그때 *주소창을 눌러 주소 전체를 복사*해서 여기에 보내 주세요 "
                          "(`…` 로 줄여진 주소가 아니라 `code=` 가 들어 있는 긴 주소).")
            elif user.name in self.google_logins and login.PARTIAL_RE.search(text):
                if not login.REDIRECT_RE.search(html.unescape(text)):  # 줄여진 주소 → 대기 상태는 그대로 둔다
                    await say(login.COPY_HELP)
                    return True
                missing = await asyncio.to_thread(login.google_finish, self.google_logins, user.name, text,
                                                  user.google_token)
                await say("✅ Google 연결 완료. " + ("모든 권한이 연결됐어요." if not missing
                                                    else "일부 권한이 빠졌어요: " + ", ".join(missing)))
            elif login.AGY_CMD_RE.match(text):
                if user.is_owner:
                    await say("관리자 계정은 서버의 agy 로그인을 그대로 써요. 따로 로그인할 필요가 없어요.")
                    return True
                url = await asyncio.to_thread(login.agy_start, self.agy_logins, user.name, user.agy_home,
                                              self.settings.agy_bin)
                await say(f"아래 주소에서 Gemini(Google AI Pro) 계정으로 로그인해 주세요 (10분 안에).\n{url}\n\n"
                          "로그인하면 *인증 코드*가 보여요. 그 코드만 여기에 보내 주세요.")
            else:
                out = await asyncio.to_thread(login.agy_finish, self.agy_logins, user.name, text)
                ok = "login ok" in out.lower()
                await say("✅ agy 로그인 완료. 이제 대화할 수 있어요." if ok
                          else f"❌ agy 로그인에 실패했어요. 'agy 로그인'부터 다시 해 주세요.\n```{out[-300:]}```")
        except Exception as e:  # 만료·잘못된 주소 등
            log.warning("login failed for %s: %s", user.name, e)
            await say(f"❌ 로그인 처리 실패: {e}")
        return True

    def _job_for(self, event: dict, text: str, user: str | None = None) -> Job:
        """메시지가 어느 대화에 속하고 어디에 답할지 정한다.

        - 스레드 안 답글: 그 스레드(또는 그 스레드 부모가 속한 대화)를 잇고, 스레드에 답한다
        - DM 본문: 마지막 활동 후 30분 안이면 같은 대화를 잇고, 아니면 새 대화. 답도 DM 본문에 한다
        - 채널 멘션: 그 메시지를 새 스레드로 삼는다 (기존 동작)
        """
        channel, ts = event["channel"], event["ts"]
        dm = event.get("channel_type") == "im"
        if event.get("thread_ts"):
            parent = event["thread_ts"]
            conv = self.store.conv_of(channel, parent) or parent
            job = Job(channel, ts, parent, text, conv, dm, user)
        elif dm:
            conv = self.store.active_dm_conv(channel, DM_CONTINUE_SECONDS) or ts
            job = Job(channel, ts, None, text, conv, dm, user)
        else:
            job = Job(channel, ts, ts, text, ts, dm, user)
        self.store.touch_conv(channel, ts, job.conv_ts, dm)
        return job

    # ---- 처리 ----
    async def _worker(self, key: tuple[str, Engine]) -> None:
        q = self.queues[key]
        while True:
            job = await q.get()
            try:
                await self.process(job)
            except Exception:
                log.exception("job failed: %s", job.thread_key)
                await self._finish(job, ok=False, text="내부 오류가 발생했습니다. 로그를 확인해 주세요.")
            finally:
                q.task_done()

    async def process(self, job: Job) -> CLIResult | None:
        user = self.user_of(job)
        settings = user.settings(self.settings, self.users.shared)
        tainted = self.store.is_tainted(job.thread_key)
        # 이어지는 질문("그 날 결혼식 일정 있지 않았어?", "이 중에서 …")을 풀도록 최근 대화를 함께 넘긴다.
        # 오염된 대화의 기록에는 외부 텍스트가 섞여 있어 넘기지 않는다.
        history = [] if tainted else self.store.recent_turns(job.thread_key)
        workspace = self.workspaces.get(user.name)
        if job.files:
            await self._process_images(job, user, workspace)
            return None
        if workspace is not None:
            reply = await workspace.handle(job.thread_key, job.text, history)
            if reply is not None:
                await self._workspace_reply(job, reply, tainted or reply.tainted)
                return None
        text = job.text
        route = decide(text, has_external=False, thread_tainted=tainted)
        # 가족은 --deep·오염된 대화도 자기 agy 계정(아르곤)으로 답한다 → 세션도 agy 것을 잇는다
        engine = route.engine if user.is_owner else Engine.AGY
        resume = self.store.get_session(job.thread_key, engine) if route.trusted else None
        # 일정·메일 답처럼 엔진 세션 밖에서 오간 대화는 세션이 모르므로 프롬프트에 붙인다
        preamble = history_block(unseen_turns(history, engine, bool(resume))) if route.trusted else ""
        try:
            _, req = build_request(
                settings,
                f"{build_context()}\n\n{text}",
                thread_tainted=tainted,
                resume=resume,
                preamble=preamble,
                query=text,
            )
        except NotLoggedIn:
            self._log(job.thread_key, job.ts, "나", job.text, tainted=False, user=user.name)
            await self._finish(job, ok=False, text="Gemini 로그인이 아직 안 돼 있어요. 이 대화창에 `agy 로그인`이라고 보내면 "
                               "로그인 주소를 드릴게요. 처음이라면 `도움말`을 보내 보세요.")
            return None
        binary = self.settings.agy_bin if req.engine is Engine.AGY else self.settings.claude_bin
        self._log(job.thread_key, job.ts, "나", job.text, tainted=not req.trusted, user=user.name)
        log.info("run %s trusted=%s resume=%s thread=%s", req.engine, req.trusted, bool(resume), job.thread_key)
        progress = asyncio.create_task(self._progress(job, req.timeout))
        try:
            r = await self.run(req, binary)
        finally:
            progress.cancel()
            await asyncio.gather(progress, return_exceptions=True)
        self.store.log_call(job.thread_key, req.trusted, r)

        if r.ok and r.session_id and req.trusted:
            self.store.set_session(job.thread_key, req.engine, r.session_id)
        if not req.trusted:
            self.store.mark_tainted(job.thread_key, route.reason)

        if r.ok:
            ok, text, meta = True, r.text or "(빈 응답)", footer(r)
        elif r.timed_out:
            ok, text, meta = False, f"⏱ 시간 초과로 중단했습니다 ({req.timeout:.0f}초).", None
        else:
            ok, text, meta = False, f"실행 실패: {(r.error or '').strip()[:500]}", None
        self._log(job.thread_key, str(time.time()), footer(r), text, tainted=not req.trusted, user=user.name)
        await self._finish(job, ok=ok, text=text, meta=meta)
        if r.ok and req.trusted and workspace is not None:
            prev = next((t for who, t in reversed(history) if who != "user"), "")
            task = asyncio.create_task(self._suggest_memory(job, workspace, prev))
            self.background.add(task)
            task.add_done_callback(self.background.discard)
        return r

    # ---- 진행 상황 표시: 오래 걸리면 중간 메시지를 띄우고, 끝나면 지운다 ----
    PROGRESS_STEPS = ((15, "🔎 찾아보는 중이에요… 자료를 읽느라 조금 걸려요."),
                      (45, "🔎 아직 찾아보는 중이에요… 여러 자료를 읽고 있어요."),
                      (40, "🔎 거의 다 됐어요… 내용을 정리하고 있어요."))

    async def _progress(self, job: Job, limit: float) -> None:
        ts = None
        try:
            for wait, text in self.PROGRESS_STEPS:
                await asyncio.sleep(wait)
                text += f" _(최대 {limit:.0f}초)_"
                if ts is None:
                    resp = await self.client.chat_postMessage(
                        channel=job.channel, text=text, **({"thread_ts": job.thread_ts} if job.thread_ts else {}))
                    ts = resp.get("ts") if resp is not None else None
                    if ts is None:
                        return
                else:
                    await self.client.chat_update(channel=job.channel, ts=ts, text=text)
            await asyncio.Event().wait()  # 끝날 때까지 마지막 문구를 둔다
        except asyncio.CancelledError:
            pass
        except Exception as e:  # 표시 실패가 답을 막지 않게
            log.debug("progress failed: %s", e)
        finally:
            if ts:
                try:
                    await self.client.chat_delete(channel=job.channel, ts=ts)
                except Exception as e:
                    log.debug("progress cleanup failed: %s", e)

    # ---- 장기 기억 제안 ----
    async def _suggest_memory(self, job: Job, workspace: Workspace, prev_bot: str = "") -> None:
        """대화에서 기억할 만한 선호·사실·답하는 방식에 대한 교정이 보이면 버튼으로 물어본다.
        누르기 전에는 저장하지 않는다. prev_bot: 교정의 대상인 직전 봇 답."""
        try:
            what = await workspace.suggest_memory(job.text, prev_bot)
            if not what:
                return
            await self._post(job, text=f"💡 이 내용을 기억해 둘까요? {what}", blocks=[
                {"type": "section", "text": {"type": "mrkdwn", "text": f"💡 *이 내용을 기억해 둘까요?*\n>{what}"}},
                {"type": "actions", "elements": [
                    {"type": "button", "action_id": "memory_save", "value": what, "style": "primary",
                     "text": {"type": "plain_text", "text": "기억하기"}},
                    {"type": "button", "action_id": "memory_skip", "value": "skip",
                     "text": {"type": "plain_text", "text": "괜찮아요"}},
                ]},
            ])
        except Exception:  # 제안 실패가 대화를 방해하지 않게
            log.exception("memory suggestion failed: %s", job.thread_key)

    async def on_memory(self, body: dict, save: bool) -> None:
        user = self.users.by_slack(body.get("user", {}).get("id"))
        workspace = self.workspaces.get(user.name) if user else None
        if workspace is None:
            return
        what = str(body["actions"][0].get("value") or "")
        if save:
            result = f"🧠 기억했어요: {what}" if workspace.memory.add(what) else "이미 기억하고 있어요."
        else:
            result = "기억하지 않을게요."
        await self.client.chat_update(
            channel=body["channel"]["id"], ts=body["message"]["ts"], text=result,
            blocks=[{"type": "context", "elements": [{"type": "mrkdwn", "text": result}]}],
        )

    async def _process_images(self, job: Job, user: User, workspace: Workspace | None) -> None:
        """올린 사진을 도구 없는 claude 가 읽고, 일정·할 일·연락처가 있으면 [승인] 으로 제안한다.
        사진 속 글자는 외부 텍스트라 이 대화는 오염 표시한다."""
        note = job.text or "(사진)"
        self.store.mark_tainted(job.thread_key, "image content")
        self._log(job.thread_key, job.ts, "나", f"{note} [사진 {len(job.files)}장]", tainted=True, user=user.name)
        if workspace is None:
            await self._finish(job, ok=False, text="사진을 읽을 수 없어요.")
            return
        try:
            images = []
            for f in job.files:
                raw = await self.fetch(f.get("url_private_download") or f["url_private"], self.client.token)
                images.append(await asyncio.to_thread(shrink_image, raw))
        except Exception as e:
            log.warning("image fetch failed: %s", e)
            await self._finish(job, ok=False, text=f"사진을 가져오지 못했어요: {e}")
            return
        data = await workspace.read_images(job.text, images)
        if data is None:
            await self._finish(job, ok=False, text="사진을 읽지 못했어요. 잠시 뒤 다시 올려 주세요.")
            return
        summary = str(data.get("summary") or "").strip()[:3000] or "(읽을 내용이 없어요)"
        blocks = workspace.propose(job.thread_key, data)
        self._log(job.thread_key, str(time.time()), "image", summary, tainted=True, user=user.name)
        if blocks:
            await self._post(job, text=summary, blocks=[{"type": "markdown", "text": summary}, *blocks])
            await self._unreact(job, "hourglass_flowing_sand")
            await self._react(job, "raised_hand")  # 승인 대기
        else:
            await self._finish(job, ok=True, text=summary, meta="image · " + ("claude" if user.is_owner else "agy"))

    async def _workspace_reply(self, job: Job, reply: Reply, tainted: bool) -> None:
        """일정·메일 처리 결과 전송. 메일 내용이 섞인 답이면 스레드를 오염 표시한다."""
        self._log(job.thread_key, job.ts, "나", job.text, tainted=tainted, user=job.user)
        if reply.tainted:
            self.store.mark_tainted(job.thread_key, "email content")
        log.info("workspace reply user=%s ok=%s tainted=%s thread=%s",
                 job.user, reply.ok, reply.tainted, job.thread_key)
        self._log(job.thread_key, str(time.time()), reply.meta or "workspace", reply.text, tainted=tainted,
                  user=job.user)
        if reply.blocks:
            await self._post(job, text=reply.text, blocks=reply.blocks)
            await self._unreact(job, "hourglass_flowing_sand")
            await self._react(job, "raised_hand")  # 승인 대기
        else:
            await self._finish(job, ok=reply.ok, text=reply.text, meta=reply.meta)

    # ---- 승인 버튼 ----
    async def on_action(self, body: dict, approve: bool) -> None:
        user = self.users.by_slack(body.get("user", {}).get("id"))
        workspace = self.workspaces.get(user.name) if user else None
        if workspace is None:
            return
        aid = body["actions"][0]["value"]
        channel, msg_ts = body["channel"]["id"], body["message"]["ts"]
        # 승인·취소는 요청한 본인만 (PendingStore 가 소유자를 확인한다)
        if approve:
            done = await workspace.approve(aid, owner=user.name)
            thread_key, result = done if done else (None, "이미 처리됐거나 만료됐거나, 본인 요청이 아닙니다.")
        else:
            thread_key = workspace.cancel(aid, owner=user.name)
            result = "취소했습니다." if thread_key else "이미 처리됐거나 만료됐거나, 본인 요청이 아닙니다."
        # 버튼을 결과 문구로 바꿔 다시 누를 수 없게 한다
        original = (body["message"].get("blocks") or [])[:1]
        await self.client.chat_update(
            channel=channel, ts=msg_ts, text=result,
            blocks=original + [{"type": "context", "elements": [{"type": "mrkdwn", "text": result}]}],
        )
        if thread_key:
            self._log(thread_key, str(time.time()), "승인" if approve else "취소", result,
                      tainted=self.store.is_tainted(thread_key), user=user.name)

    async def on_todo_done(self, body: dict) -> None:
        """할 일 알림의 '완료' 버튼. 본인 할 일만 (TodoStore 가 owner 로 거른다)."""
        user = self.users.by_slack(body.get("user", {}).get("id"))
        workspace = self.workspaces.get(user.name) if user else None
        if workspace is None:
            return
        value = str(body["actions"][0].get("value") or "")
        t = workspace.complete(int(value)) if value.isdigit() else None
        result = f"✅ 완료: `#{t.id}` {t.title}" if t else "이미 지웠거나 본인 할 일이 아닙니다."
        original = (body["message"].get("blocks") or [])[:1]
        await self.client.chat_update(
            channel=body["channel"]["id"], ts=body["message"]["ts"], text=result,
            blocks=original + [{"type": "context", "elements": [{"type": "mrkdwn", "text": result}]}],
        )

    async def on_triage_mute(self, body: dict) -> None:
        """새 메일 알림의 '이런 메일 알리지 않기' 버튼: 그 발신 주소를 메일 기준에 추가한다."""
        user = self.users.by_slack(body.get("user", {}).get("id"))
        workspace = self.workspaces.get(user.name) if user else None
        if workspace is None:
            return
        addr = str(body["actions"][0].get("value") or "")
        line = workspace.mail_rules.add("mute", addr) if re.fullmatch(r"[\w.+-]+@[\w.-]+", addr) else ""
        result = f"📮 메일 기준 추가: {line}" if line else "이미 알리지 않는 발신자예요."
        kept = [b for b in body["message"].get("blocks") or []
                if not any(e.get("action_id") == "triage_mute" for e in b.get("elements") or [])]
        await self.client.chat_update(
            channel=body["channel"]["id"], ts=body["message"]["ts"], text=result,
            blocks=kept + [{"type": "context", "elements": [{"type": "mrkdwn", "text": result}]}],
        )

    def _log(self, thread_key: str, ts: str, who: str, text: str, tainted: bool, user: str | None = None) -> None:
        # who: "나" 또는 답한 쪽 (calendar / gmail · … / scheduler / agy · … 등)
        self.store.add_turn(thread_key, "user" if who == "나" else who, text)
        chatlog = self.chatlogs.get(user or self.users.owner.name)  # 대화 기록은 각자 폴더에
        if chatlog is None:
            return
        try:
            chatlog.append(thread_key, ts, who, text, tainted=tainted)
        except Exception:  # 기록 실패가 답변을 막지 않게
            log.exception("chat log append failed: %s", thread_key)

    # ---- Slack 출력 ----
    async def _finish(self, job: Job, ok: bool, text: str, meta: str | None = None) -> None:
        chunks = chunk_text(text)
        for i, c in enumerate(chunks):
            blocks: list[dict] = [{"type": "markdown", "text": c}]
            if meta and i == len(chunks) - 1:
                blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": meta}]})
            await self._post(job, text=c[:3000], blocks=blocks)
        await self._unreact(job, "hourglass_flowing_sand")
        await self._react(job, "white_check_mark" if ok else "x")

    async def _reply(self, job: Job, text: str) -> None:
        await self._post(job, text=text)

    async def _post(self, job: Job, **kw) -> None:
        """답을 보내고, 그 메시지를 대화에 등록한다 (봇 답에 스레드로 이어 답해도 같은 대화가 되도록)."""
        if job.thread_ts:
            kw["thread_ts"] = job.thread_ts
        resp = await self.client.chat_postMessage(channel=job.channel, **kw)
        ts = resp.get("ts") if resp is not None else None
        self.store.touch_conv(job.channel, ts, job.conv_ts or job.thread_ts or job.ts, job.dm)

    async def _react(self, job: Job, name: str) -> None:
        try:
            await self.client.reactions_add(channel=job.channel, timestamp=job.ts, name=name)
        except Exception as e:  # already_reacted 등은 무시
            log.debug("reactions_add %s: %s", name, e)

    async def _unreact(self, job: Job, name: str) -> None:
        try:
            await self.client.reactions_remove(channel=job.channel, timestamp=job.ts, name=name)
        except Exception as e:
            log.debug("reactions_remove %s: %s", name, e)
