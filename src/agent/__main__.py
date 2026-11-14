"""코어 데몬 실행: uv run python -m agent"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from agent import learning, scheduler, triage
from agent.actions import PendingStore, Workspace
from agent.chatlog import ChatLog
from agent.cli_runner import run_cli
from agent.config import Settings, load_dotenv
from agent.sessions import Store
from agent.slack_app import Agent
from agent.tools import google
from agent.users import Users

ROOT = Path(__file__).resolve().parents[2]


async def main() -> None:
    load_dotenv(ROOT / ".env")
    logging.basicConfig(
        level=os.environ.get("AGENT_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = Settings.from_env()
    store = Store(ROOT / "data" / "agent.db")
    app = AsyncApp(token=os.environ["SLACK_BOT_TOKEN"])
    users = Users.load(settings)  # data/users.yaml 이 없으면 1인 구성 (docs/MULTI_USER.md)
    sched = scheduler.create(settings, app.client, store, users, jobs_db=ROOT / "data" / "jobs.db")
    sched.start()
    run = lambda req, b: run_cli(req, binary=b)  # noqa: E731
    pending = PendingStore(store.db)
    workspaces, chatlogs = {}, {}

    def apply_users(us: Users) -> None:
        """사용자 목록대로 예약·작업 공간을 맞춘다. 시작할 때와, 봇 DM 에서 가족을 추가·삭제했을 때 부른다."""
        rt = scheduler.RUNTIME
        rt.users = us
        rt.dm_channels.clear()
        rt.apis.clear()
        scheduler.prune(sched)  # 옛 시스템 잡·빠진 사용자의 예약 정리 (아래에서 다시 등록)
        for gone in set(workspaces) - {u.name for u in us.users}:
            workspaces.pop(gone, None)
            chatlogs.pop(gone, None)
        for u in us.users:
            scheduler.apply_prefs(sched, u.name)  # 브리핑·일정 전 알림·저녁 점검을 각자 설정대로
            # 새 메일 확인·주간 점검: 소유자는 도구 없는 claude, 가족은 자기 agy 계정의 격리된 Gemini(아르곤)
            triage.ensure(sched, u.name, int(os.environ.get("AGENT_MAIL_TRIAGE_MINUTES") or triage.DEFAULT_MINUTES))
            learning.ensure(sched, u.name)  # 주간 점검: 습관 파악·기억 정리 제안
            if u.name in workspaces:
                continue
            # 소유자: claude 플래너 / 가족: 각자 agy 로 요청 해석. 메일 요약은 둘 다 (가족은 격리된 agy)
            workspaces[u.name] = Workspace(
                u.settings(settings, us.shared), pending, run=run, sched=sched, owner=u.name,
                api=google if u.is_owner else google.GoogleApi(u.google_token),
                planner="claude" if u.is_owner else "agy",
            )
            chatlogs[u.name] = ChatLog(u.vault, store.db)

    apply_users(users)
    agent = Agent(settings, store, app.client, users, run=run, chatlog=chatlogs, workspace=workspaces)

    def reload_users() -> None:
        us = Users.load(settings)
        apply_users(us)
        agent.users = us
        logging.getLogger(__name__).info("users reloaded: %s", ", ".join(u.name for u in us.users))

    agent.reload_users = reload_users
    scheduler.RUNTIME.submit = agent.submit  # 정기 업무는 대화 대기열로 들어간다

    @app.action("pending_approve")
    async def on_approve(ack, body):
        await ack()
        await agent.on_action(body, approve=True)

    @app.action("pending_cancel")
    async def on_cancel(ack, body):
        await ack()
        await agent.on_action(body, approve=False)

    @app.action("todo_done")
    async def on_todo_done(ack, body):
        await ack()
        await agent.on_todo_done(body)

    @app.action("memory_save")
    async def on_memory_save(ack, body):
        await ack()
        await agent.on_memory(body, save=True)

    @app.action("memory_skip")
    async def on_memory_skip(ack, body):
        await ack()
        await agent.on_memory(body, save=False)

    @app.action("triage_mute")
    async def on_triage_mute(ack, body):
        await ack()
        await agent.on_triage_mute(body)

    @app.action("family_approve")
    async def on_family_approve(ack, body):
        await ack()
        await agent.on_family(body, approve=True)

    @app.action("family_cancel")
    async def on_family_cancel(ack, body):
        await ack()
        await agent.on_family(body, approve=False)

    @app.event("message")
    async def on_message(event):
        if event.get("channel_type") == "im":
            await agent.on_event(event)

    @app.event("app_mention")
    async def on_mention(event):
        await agent.on_event(event)

    agent.start()
    handler = AsyncSocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    logging.getLogger(__name__).info("agent started (users=%s, bwrap=%s)",
                                     ", ".join(f"{u.name}({u.role})" for u in users.users), settings.agy_bwrap)
    try:
        await handler.start_async()
    finally:
        sched.shutdown(wait=False)
        await agent.stop()


if __name__ == "__main__":
    asyncio.run(main())
