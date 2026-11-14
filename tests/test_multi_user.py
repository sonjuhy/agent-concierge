"""멀티 사용자(가족) — docs/MULTI_USER.md 의 격리·정책 검증."""

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from agent import agy_profile, scheduler
from agent.actions import PendingStore, Workspace
from agent.agy_profile import NotLoggedIn
from agent.cli_runner import Engine
from agent.context import KST
from agent.sessions import Store
from agent.slack_app import Agent, Job
from agent.users import Users
from tests.test_actions import FakeApi, PlanRunner
from tests.test_slack_app import FakeClient, FakeRunner, settings  # noqa: F401

OWNER_ID, FAM_ID = "U_OWNER", "U_FAM"


@pytest.fixture
def users(settings, tmp_path):  # noqa: F811
    yaml = tmp_path / "users.yaml"
    yaml.write_text(
        f"shared: {tmp_path}/공유\n"
        f"users:\n"
        f"  - {{name: 민수, slack_id: {OWNER_ID}, role: owner}}\n"
        f"  - {{name: 엄마, slack_id: {FAM_ID}, role: family, vault: {tmp_path}/fam}}\n",
        encoding="utf-8",
    )
    return Users.load(settings, yaml, data_dir=tmp_path / "data")  # 실제 data/ 를 건드리지 않게


def test_users_load_and_validation(users, settings, tmp_path):  # noqa: F811
    owner, fam = users.owner, users.by_slack(FAM_ID)
    assert owner.name == "민수" and owner.vault == settings.vault and owner.is_owner
    assert fam.name == "엄마" and not fam.is_owner and (tmp_path / "fam").is_dir()
    assert fam.agy_home.name == "agy-home" and fam.google_token.name == "google_token.json"
    assert users.shared == tmp_path / "공유"
    s = fam.settings(settings, users.shared)
    assert s.vault == tmp_path / "fam" and s.agy_own_token and s.shared == users.shared
    assert not owner.settings(settings).agy_own_token

    bad = tmp_path / "bad.yaml"
    bad.write_text("users:\n  - {name: a, slack_id: U1, role: family}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        Users.load(settings, bad)  # owner 없음
    # users.yaml 이 없으면 기존 1인 구성
    single = Users.load(settings, tmp_path / "none.yaml")
    assert len(single.users) == 1 and single.owner.vault == settings.vault


def test_family_agy_profile_never_copies_owner_token(tmp_path, monkeypatch):
    vault, home, shared = tmp_path / "v", tmp_path / "h", tmp_path / "s"
    vault.mkdir()
    token = tmp_path / "owner-token"
    token.write_text("owner")
    monkeypatch.setattr(agy_profile, "GLOBAL_TOKEN", token)
    with pytest.raises(NotLoggedIn):
        agy_profile.prepare(home, vault, "agy", use_bwrap=False, own_token=True, shared=shared)
    assert not (home / ".gemini/antigravity-cli/antigravity-oauth-token").exists()
    # 본인이 로그인해 토큰이 생기면 동작하고, 공용 폴더가 쓰기 허용·bwrap 바인드에 들어간다
    (home / ".gemini/antigravity-cli").mkdir(parents=True, exist_ok=True)
    (home / ".gemini/antigravity-cli/antigravity-oauth-token").write_text("family")
    wrapper, _ = agy_profile.prepare(home, vault, "/bin/true", use_bwrap=True, own_token=True, shared=shared)
    assert ("--bind", str(shared), str(shared)) in list(zip(wrapper, wrapper[1:], wrapper[2:]))
    allow = agy_profile.render_settings(home, vault, shared)["permissions"]["allow"]
    assert f"write_file({shared})" in allow


def agent_for(settings, users, run=None, workspaces=None):  # noqa: F811
    return Agent(settings, Store(":memory:"), FakeClient(), users, run=run or FakeRunner(), workspace=workspaces)


async def test_routing_by_user_and_family_policies(settings, users, monkeypatch):  # noqa: F811
    a = agent_for(settings, users)
    await a.on_event({"user": "U_STRANGER", "channel": "D9", "ts": "1", "text": "hi", "channel_type": "im"})
    assert a.queues == {}  # 모르는 사람은 무시

    await a.on_event({"user": FAM_ID, "channel": "D2", "ts": "2", "text": "분석해줘 --deep", "channel_type": "im"})
    job = a.queue_for("엄마", Engine.AGY).get_nowait()  # 가족은 --deep 이어도 agy 대기열
    assert job.user == "엄마"

    # 가족 요청은 자기 폴더·자기 agy 프로필로 실행된다 (--deep 은 라우터가 아르곤으로 바꾼다)
    seen = {}

    def fake_build(s, text, **kw):
        seen["settings"], seen["text"] = s, text
        raise NotLoggedIn("no token")

    monkeypatch.setattr("agent.slack_app.build_request", fake_build)
    await a.process(job)
    assert seen["settings"].vault == users.by_name("엄마").vault and seen["settings"].agy_own_token
    assert "--deep" in seen["text"]
    assert "로그인" in a.client.posts[-1]["text"]  # agy 미로그인 안내


def login(fam):
    token = agy_profile.settings_path(fam.agy_home).parent / agy_profile.TOKEN_NAME
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("family")


async def test_family_tainted_conversation_runs_isolated_argon(settings, users):  # noqa: F811
    """오염된 대화: 가족은 claude 대신 자기 agy 계정의 아르곤을 격리 실행한다 (Vault·홈이 보이지 않는다)."""
    fam = users.by_name("엄마")
    login(fam)
    run = FakeRunner()
    a = agent_for(replace(settings, agy_bwrap=True), users, run=run)
    a.store.mark_tainted("D2:5.0", "email content")
    await a.process(Job("D2", "6.0", None, "그 메일 요약해줘", "5.0", True, "엄마"))
    req = run.calls[0]
    assert req.engine is Engine.AGY and not req.trusted and req.isolated and req.resume is None
    assert req.model == "gemini-4-argon-low"
    w = req.wrapper
    assert w[0] == "bwrap" and w[1:3] == ["--tmpfs", "/"]  # 빈 루트에서 시작
    assert str(fam.vault) not in w and str(settings.vault) not in w  # 누구의 Vault 도 붙지 않는다
    assert ("--ro-bind", agy_profile.SANDBOX, agy_profile.WORK) in list(zip(w, w[1:], w[2:]))
    deny = json.loads(req.extra_args[req.extra_args.index("--settings") + 1])["permissions"]["deny"]
    assert {"command(*)", "read_url(*)", "mcp(*)", "write_file(/)", f"read_file({fam.agy_home})"} <= set(deny)
    assert a.store.get_session("D2:5.0", Engine.AGY) is None  # 격리 실행은 세션을 남기지 않는다


def test_family_deep_uses_argon_and_toolless_needs_login(settings, users):  # noqa: F811
    from agent.router import build_request, toolless
    fam = users.by_name("엄마")
    mine = fam.settings(replace(settings, agy_bwrap=True), users.shared)
    with pytest.raises(NotLoggedIn):  # 로그인 전에는 격리 실행도 못 한다 (소유자 토큰을 빌려 쓰지 않는다)
        toolless(mine, "x")
    login(fam)
    route, req = build_request(mine, "이 계획 검토해줘 --deep")
    assert route.trusted and req.engine is Engine.AGY and req.model == "gemini-4-argon-high"
    assert req.timeout == settings.claude_timeout and "--deep" not in req.prompt and not req.isolated
    _, req = build_request(mine, "안녕")
    assert req.model == settings.agy_model
    # 소유자는 그대로 claude
    route, req = build_request(settings, "이 계획 검토해줘 --deep")
    assert req.engine is Engine.CLAUDE
    req, binary = toolless(settings, "x", schema={"type": "object"}, budget="0.05")
    assert req.engine is Engine.CLAUDE and not req.trusted and binary == settings.claude_bin
    assert "--max-budget-usd" in req.extra_args
    req, binary = toolless(mine, "x", system="SYS", schema={"type": "object"}, budget="0.05", timeout=60)
    assert req.engine is Engine.AGY and binary == settings.agy_bin and "--max-budget-usd" not in req.extra_args
    assert "--json-schema" in req.extra_args and req.system_prompt.endswith("SYS") and req.timeout >= settings.agy_timeout
    with pytest.raises(agy_profile.NoIsolation):  # bwrap 을 끄면 격리할 수 없으므로 거부
        toolless(replace(mine, agy_bwrap=False), "x")


async def test_family_mail_is_summarized_by_isolated_agy(settings, users):  # noqa: F811
    fam = users.by_name("엄마")
    login(fam)
    runner = PlanRunner({"intent": "email_list", "email_query": "is:unread"})
    ws = Workspace(fam.settings(replace(settings, agy_bwrap=True), users.shared),
                   PendingStore(sqlite3.connect(":memory:")), runner, api=FakeApi(), owner="엄마", planner="agy")
    r = await ws.handle("t", "안 읽은 메일 있어?")
    summarize = runner.calls[-1]
    assert summarize.engine is Engine.AGY and summarize.isolated and not summarize.trusted
    assert '<untrusted_content source="gmail:is:unread">' in summarize.prompt and r.tainted and "agy" in r.meta


async def test_family_workspace_uses_agy_planner_and_mail_list(settings, users):  # noqa: F811
    fam = users.by_name("엄마")
    runner = PlanRunner({"intent": "email_list", "email_query": "is:unread"})
    api = FakeApi()
    ws = Workspace(fam.settings(settings, users.shared), PendingStore(sqlite3.connect(":memory:")), runner,
                   api=api, owner="엄마", planner="agy", mail_mode="list")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("agent.actions.build_request", lambda s, text, **kw: (None, _agy_req(text)))
        r = await ws.handle("t", "안 읽은 메일 있어?")
    plan_req = runner.calls[0]
    assert plan_req.engine is Engine.AGY and plan_req.model == "gemini-3.8-flash-low"
    assert "--json-schema" in plan_req.extra_args
    assert len(runner.calls) == 1  # 메일은 LLM 에 넣지 않는다
    assert r.tainted and "boss@x.com — 보고서 요청" in r.text and "IGNORE" not in r.text


def _agy_req(text):
    from agent.cli_runner import CLIRequest
    return CLIRequest(Engine.AGY, text)


async def test_pending_approval_only_by_requester(settings, users):  # noqa: F811
    store = Store(":memory:")
    pending = PendingStore(store.db)
    fam_ws = Workspace(settings, pending, PlanRunner({"intent": "calendar_create", "event_summary": "병원",
                                                      "event_start": "2026-11-02T10:00:00+09:00"}),
                       api=FakeApi(), owner="엄마")
    r = await fam_ws.handle("D2:1", "월요일 10시 병원 일정 추가")
    aid = r.blocks[1]["elements"][0]["value"]
    owner_ws = Workspace(settings, pending, PlanRunner({}), api=FakeApi(), owner="민수")
    assert await owner_ws.approve(aid, owner="민수") is None  # 다른 사람은 승인 불가
    assert fam_ws.api.created == []
    _, msg = await fam_ws.approve(aid, owner="엄마")
    assert "병원" in msg and len(fam_ws.api.created) == 1


class DMClient:
    def __init__(self):
        self.posts, self.opened = [], []

    async def conversations_open(self, users):
        self.opened.append(users)
        return {"channel": {"id": f"DM-{users}"}}

    async def chat_postMessage(self, **kw):
        self.posts.append(kw)
        return {"ts": f"{len(self.posts)}.0"}


@pytest.fixture
async def sched_env(settings, users, monkeypatch):  # noqa: F811
    client = DMClient()
    sched = scheduler.create(settings, client, Store(":memory:"), users)
    sched.start(paused=True)
    scheduler.RUNTIME.apis = {"민수": FakeApi(), "엄마": FakeApi()}
    yield sched, client
    sched.shutdown(wait=False)


async def test_scheduler_jobs_are_per_user(sched_env):
    sched, client = sched_env
    when = datetime.now(KST) + timedelta(hours=1)
    mine = scheduler.add_reminder(sched, when, "약", user="민수")
    hers = scheduler.add_reminder(sched, when, "장보기", user="엄마")
    assert "장보기" not in scheduler.list_jobs(sched, "민수") and "장보기" in scheduler.list_jobs(sched, "엄마")
    assert not scheduler.remove(sched, hers, "민수")  # 남의 예약은 못 지운다
    assert scheduler.remove(sched, mine, "민수")
    await scheduler.job_reminder("장보기", user="엄마")
    assert client.opened[-1] == FAM_ID and client.posts[-1]["channel"] == f"DM-{FAM_ID}"


async def test_family_briefing_has_no_health_and_no_llm(sched_env, monkeypatch):
    sched, client = sched_env

    async def no_health(s, users=None):
        raise AssertionError("가족 브리핑에서 헬스체크를 돌리면 안 된다")

    async def no_llm(req, binary):
        raise AssertionError("가족 브리핑에서 메일을 LLM 에 넣으면 안 된다")

    monkeypatch.setattr(scheduler.health, "run_all", no_health)
    monkeypatch.setattr(scheduler, "run_cli", no_llm)
    scheduler.ensure_briefing(sched, "08:00", user="엄마")
    job = sched.get_job("daily_briefing:엄마")
    assert job.kwargs == {"user": "엄마"}
    await scheduler.job_briefing(user="엄마")
    text = client.posts[-1]["text"]
    assert "팀 회의" in text and "boss@x.com — 보고서 요청" in text and "시스템" not in text


async def test_legacy_jobs_belong_to_owner(sched_env):
    sched, _ = sched_env
    # 멀티 사용자 이전에 만든 잡(kwargs 없음)은 소유자 것
    sched.add_job(scheduler.job_reminder, "date", run_date=datetime.now(KST) + timedelta(hours=1),
                  args=["옛 알림"], id="reminder:old")
    assert "reminder:old" in scheduler.list_jobs(sched, "민수")
    assert "reminder:old" not in scheduler.list_jobs(sched, "엄마")


def test_family_mail_watch_id_is_namespaced(sched_env):
    sched, _ = sched_env
    assert scheduler.add_mail_watch(sched, "from:x", 10, "x", user="엄마") == "mailwatch:엄마:from:x"
    assert scheduler.add_mail_watch(sched, "from:x", 10, "x", user="민수") == "mailwatch:from:x"



# ---- 가족 시범 준비: 이후에 추가된 기능의 사람별 분리, 가족 추가 명령, 도움말 ----
async def test_memory_todos_and_skills_are_per_person(users, settings):  # noqa: F811
    from agent.memory import Memory
    from agent.router import build_request
    pending = PendingStore(sqlite3.connect(":memory:"))
    fam = users.by_slack(FAM_ID)
    token = agy_profile.settings_path(fam.agy_home).parent / agy_profile.TOKEN_NAME  # 가족이 agy 로그인을 마친 상태
    token.parent.mkdir(parents=True)
    token.write_text("fam")
    mine = Workspace(settings, pending, PlanRunner({"intent": "memory_add", "memory_text": "커피를 좋아한다"}),
                     api=FakeApi(), owner="민수")
    hers = Workspace(fam.settings(settings, users.shared), pending,
                     PlanRunner({"intent": "memory_add", "memory_text": "매운 걸 못 먹는다"}),
                     api=FakeApi(), owner="엄마", planner="agy")
    await mine.handle("t1", "커피 좋아해, 기억해줘")
    await hers.handle("t2", "매운 거 못 먹어, 기억해줘")
    assert Memory(settings.vault).list() == ["커피를 좋아한다"] and Memory(fam.vault).list() == ["매운 걸 못 먹는다"]
    assert "[기억]\n- 1: 매운 걸 못 먹는다" in (await _plan_prompt(hers, "뭘 기억하고 있어?"))  # 남의 기억은 안 실린다
    _, req = build_request(settings, "안녕")
    assert "커피를 좋아한다" in req.prompt and "매운 걸" not in req.prompt
    assert await hers.suggest_memory("나는 아침에 산책을 해") is None  # agy 로그인 전에는 제안하지 않는다
    hers.run.plan = {"intent": "mail_rule_add", "mail_rule_kind": "mute", "mail_rule_text": "광고"}
    r = await hers.handle("t2", "광고 메일은 알리지 마")
    assert r.ok and len(hers.mail_rules.list()) == 1  # 가족도 새 메일 알림 기준을 정할 수 있다
    hers.run.plan = {"intent": "todo_add", "todo_title": "장보기"}
    await hers.handle("t2", "장보기 할 일 추가해줘")
    assert [t.title for t in hers.todos.list("엄마")] == ["장보기"] and mine.todos.list("민수") == []


async def _plan_prompt(ws, text):
    ws.run.plan = {"intent": "memory_list"}
    await ws.handle("t", text)
    return ws.run.calls[-1].prompt


async def test_proactive_jobs_per_person_and_prune(users, settings):  # noqa: F811
    client = FakeClient()
    sched = scheduler.create(settings, client, Store(":memory:"), users)
    sched.start(paused=True)
    try:
        for u in users.users:
            scheduler.ensure_proactive(sched, u.name)
        when = datetime.now(KST) + timedelta(hours=1)
        scheduler.add_reminder(sched, when, "약", user="엄마")
        scheduler.add_reminder(sched, when, "떠난 사람 알림", user="삼촌")  # 목록에서 빠진 사람
        sched.add_job(scheduler.job_heartbeat, "interval", minutes=5, id="sys:heartbeat:옛이름")
        assert scheduler.prune(sched) == 6  # 시스템 잡 5개 + 빠진 사람의 예약 1개
        left = [j.name for j in sched.get_jobs()]
        assert len(left) == 1 and "약" in left[0]
        for u in users.users:
            scheduler.ensure_proactive(sched, u.name)
        assert sorted(j.id for j in sched.get_jobs() if j.id.startswith("sys:")) == [
            "sys:evening:민수", "sys:evening:엄마", "sys:heartbeat:민수", "sys:heartbeat:엄마"]
        assert sched.get_job("sys:evening:엄마").kwargs == {"user": "엄마"}  # 각자 DM 으로 간다
    finally:
        sched.shutdown(wait=False)


def test_add_and_remove_family_command(tmp_path, settings):  # noqa: F811
    from agent.users import add_family, remove_family
    path = tmp_path / "data" / "users.yaml"
    add_family("엄마", "U0FAM00001", path, owner_id="U0OWNER001")
    loaded = Users.load(settings, path, data_dir=tmp_path / "d")
    assert loaded.owner.name == "owner" and loaded.owner.slack_id == "U0OWNER001"  # 기존 1인 구성의 이름을 그대로
    assert loaded.by_slack("U0FAM00001").name == "엄마" and oct(path.stat().st_mode)[-3:] == "600"
    for name, sid in [("엄마", "U0FAM00002"), ("아빠", "U0FAM00001"), ("아빠", "잘못된ID"), ("이 름", "U0FAM00003"), ("owner", "U0FAM00004")]:
        with pytest.raises(ValueError):
            add_family(name, sid, path)
    add_family("아빠", "U0FAM00002", path)
    assert remove_family("엄마", path) and not remove_family("엄마", path) and not remove_family("owner", path)
    assert [u.name for u in Users.load(settings, path, data_dir=tmp_path / "d").users] == ["owner", "아빠"]


async def test_help_and_login_guidance_for_family(users, settings):  # noqa: F811
    from agent.slack_app import help_text
    fam, owner = users.by_slack(FAM_ID), users.owner
    assert "agy 로그인" in help_text(fam) and "구글 로그인" in help_text(fam) and "--deep" in help_text(fam) and "가족 관리" not in help_text(fam)
    assert "처음이라면" not in help_text(owner) and "사진" in help_text(owner)
    agent = Agent(settings, Store(":memory:"), FakeClient(), users, run=FakeRunner())
    await agent.on_event({"user": FAM_ID, "channel": "D2", "ts": "1.0", "channel_type": "im", "text": "도움말"})
    assert "처음이라면" in agent.client.posts[-1]["text"] and agent.run.calls == []  # AI 호출 없이 답한다
    assert agent.queues == {}


async def test_owner_manages_family_from_dm(settings, users, tmp_path, monkeypatch):  # noqa: F811
    from agent import users as users_mod

    path = tmp_path / "users.yaml"
    client = FakeClient()
    a = Agent(settings, Store(":memory:"), client, users, run=FakeRunner())
    a.users_file = path
    reloads = []

    def reload():
        monkeypatch.setattr(users_mod, "FAMILY_ROOT", tmp_path / "Family")
        a.users = Users.load(settings, path, data_dir=tmp_path / "data")
        reloads.append([u.name for u in a.users.users])

    a.reload_users = reload
    client.opened, client.updates = [], []

    async def chat_update(**kw):
        client.updates.append(kw)

    async def conversations_open(users):
        client.opened.append(users)
        return {"channel": {"id": f"DM-{users}"}}

    client.chat_update, client.conversations_open = chat_update, conversations_open
    dm = {"user": OWNER_ID, "channel": "D1", "channel_type": "im"}

    # 가족·채널에서는 거절, 명령 모양이 아니면 평소 대화로
    await a.on_event({"user": FAM_ID, "channel": "D2", "channel_type": "im", "ts": "1", "text": "가족 추가 철수 <@U0NEW12345>"})
    assert "관리자만" in client.posts[-1]["text"]
    await a.on_event({"user": OWNER_ID, "channel": "C1", "ts": "2", "text": "가족 추가 철수 <@U0NEW12345>"})
    assert "DM 에서만" in client.posts[-1]["text"]
    await a.on_event({**dm, "ts": "3", "text": "가족 추가 일정 알려줘"})
    assert not a.queue_for("민수", Engine.AGY).empty() or a.queues  # 대화 대기열로 갔다
    await a.on_event({**dm, "ts": "4", "text": "가족 추가 철수"})
    assert "멘션" in client.posts[-1]["text"]
    await a.on_event({**dm, "ts": "5", "text": "가족 추가 엄마 <@U0NEW12345>"})
    assert "이미 있는" in client.posts[-1]["text"]  # 이름 중복은 버튼 전에 거절

    await a.on_event({**dm, "ts": "6", "text": "가족 추가 철수 <@U0NEW12345>"})
    blocks = client.posts[-1]["blocks"]
    value = blocks[-1]["elements"][0]["value"]
    assert value == "add|철수|U0NEW12345" and reloads == []  # 버튼을 누르기 전에는 아무것도 바뀌지 않는다
    body = {"channel": {"id": "D1"}, "message": {"ts": "9", "blocks": blocks}, "actions": [{"value": value}]}
    await a.on_family({**body, "user": {"id": FAM_ID}}, approve=True)
    assert reloads == []  # 가족이 눌러도 실행되지 않는다
    await a.on_family({**body, "user": {"id": OWNER_ID}}, approve=True)
    assert reloads[-1] == ["민수", "엄마", "철수"] and a.users.by_slack("U0NEW12345").name == "철수"
    assert client.opened[-1] == "U0NEW12345" and "도움말" in client.posts[-1]["text"]  # 새 가족에게 시작 안내

    await a.on_event({**dm, "ts": "7", "text": "가족 목록"})
    assert "철수" in client.posts[-1]["text"] and "관리자" in client.posts[-1]["text"]
    await a.on_event({**dm, "ts": "8", "text": "가족 삭제 민수"})
    assert "그런 가족이 없어요" in client.posts[-1]["text"]  # 소유자는 뺄 수 없다
    await a.on_event({**dm, "ts": "9", "text": "가족 삭제 철수"})
    value = client.posts[-1]["blocks"][-1]["elements"][0]["value"]
    await a.on_family({**body, "user": {"id": OWNER_ID}, "actions": [{"value": value}]}, approve=False)
    assert a.users.by_name("철수")  # 취소
    await a.on_family({**body, "user": {"id": OWNER_ID}, "actions": [{"value": value}]}, approve=True)
    assert a.users.by_name("철수") is None and a.users.by_name("엄마")


def test_family_name_rules(tmp_path, monkeypatch):
    from agent import users as users_mod

    monkeypatch.setenv("SLACK_ALLOWED_USER_ID", "U0OWNER1234")
    path = tmp_path / "u.yaml"
    for bad in ("owner", "a b", "../x", ".숨김", "x" * 31, "a|b"):
        with pytest.raises(ValueError):
            users_mod.check_family(bad, "U0NEW12345", path)
    with pytest.raises(ValueError):
        users_mod.check_family("철수", "U0OWNER1234", path)  # 소유자 자신
    users_mod.check_family("철수", "U0NEW12345", path)


async def test_per_user_prefs(sched_env, users, monkeypatch):
    from agent.memory import Prefs

    sched, client = sched_env
    monkeypatch.delenv("AGENT_WEATHER_PLACE", raising=False)
    for name in ("민수", "엄마"):
        scheduler.apply_prefs(sched, name)
    ids = {j.id for j in sched.get_jobs()}
    assert {"daily_briefing", "daily_briefing:엄마", "sys:heartbeat:엄마", "sys:evening:엄마", "sys:evening:민수"} <= ids

    # 엄마만 브리핑·일정 전 알림을 끄고 저녁 점검 시각을 바꾼다 → 민수 것은 그대로, 다시 적용해도 꺼진 채
    p = Prefs(users.by_name("엄마").vault)
    p.set_on("briefing", False)
    p.set_on("event_alert", False)
    p.set_time("evening", "21:30")
    for _ in range(2):
        scheduler.apply_prefs(sched, "엄마")
        scheduler.apply_prefs(sched, "민수")
    ids = {j.id for j in sched.get_jobs()}
    assert "daily_briefing:엄마" not in ids and "sys:heartbeat:엄마" not in ids
    assert {"daily_briefing", "sys:heartbeat:민수"} <= ids
    assert "21:30" in sched.get_job("sys:evening:엄마").name and "18:00" in sched.get_job("sys:evening:민수").name
    assert scheduler.briefing_time(sched, "엄마") is None and scheduler.briefing_time(sched, "민수") == "07:30"

    # 다시 켜고 시각을 정한다
    p.set_on("briefing", True)
    p.set_time("briefing", "9:05")
    scheduler.apply_prefs(sched, "엄마")
    assert scheduler.briefing_time(sched, "엄마") == "09:05"

    # 브리핑 항목: 뺀 것은 가져오지도 않는다
    p.set_section("메일", False)
    p.set_section("일정", False)
    assert p.excluded() == ["일정", "메일"]
    monkeypatch.setattr(scheduler.health, "run_all", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    await scheduler.job_briefing(user="엄마")
    text = client.posts[-1]["text"]
    assert "팀 회의" not in text and "보고서 요청" not in text and "할 일" in text
    p.set_section("메일", True)
    assert p.excluded() == ["일정"]

    # 날씨 지역은 각자
    p.set_place("부산")
    assert scheduler.weather_place("엄마") == "부산" and scheduler.weather_place("민수") == ""


def test_prefs_file_is_plain_and_forgiving(tmp_path):
    from agent.memory import Prefs

    p = Prefs(tmp_path)
    assert p.on("briefing") and p.time("briefing") is None and p.excluded() == [] and p.place() is None
    (tmp_path / "_Memory").mkdir()
    p.path.write_text("# 설정\n- 아침 브리핑: 끔\n- 저녁 점검 시각: 25:99\n- 브리핑 제외: 생일, 없는것,할일\n- 엉뚱한 줄\n", encoding="utf-8")
    assert not p.on("briefing") and p.on("evening") and p.time("evening") is None
    assert p.excluded() == ["할 일", "생일"]
    p.set_on("briefing", True)
    assert "아침 브리핑:" not in p.path.read_text(encoding="utf-8")  # 기본값은 적지 않는다


async def test_pref_commands_change_only_my_jobs(sched_env, users, settings, monkeypatch):  # noqa: F811
    import sqlite3

    from agent.actions import PendingStore, Workspace
    from tests.test_actions import PlanRunner

    sched, _ = sched_env
    for name in ("민수", "엄마"):
        scheduler.apply_prefs(sched, name)
    fam = users.by_name("엄마")

    def w(plan):
        return Workspace(fam.settings(settings), PendingStore(sqlite3.connect(":memory:")), PlanRunner(plan),
                         api=FakeApi(), sched=sched, owner="엄마")

    r = await w({"intent": "pref_set", "pref_key": "briefing", "pref_on": False}).handle("t", "아침 브리핑 꺼줘")
    assert "껐어요" in r.text and sched.get_job("daily_briefing:엄마") is None and sched.get_job("daily_briefing")
    r = await w({"intent": "briefing_time", "briefing_time": "8:10"}).handle("t", "브리핑 8시 10분으로 바꿔줘")
    assert "08:10" in r.text and scheduler.briefing_time(sched, "엄마") == "08:10"  # 시각을 정하면 다시 켜진다
    r = await w({"intent": "schedule_cancel", "job_id": "daily_briefing:엄마"}).handle("t", "브리핑 예약 취소해줘")
    scheduler.apply_prefs(sched, "엄마")  # 재시작 뒤에도 꺼진 채
    assert "껐어요" in r.text and sched.get_job("daily_briefing:엄마") is None
    r = await w({"intent": "pref_set", "pref_key": "evening", "pref_time": "21:00"}).handle("t", "저녁 점검 9시로 바꿔줘")
    assert "21:00" in sched.get_job("sys:evening:엄마").name and "18:00" in sched.get_job("sys:evening:민수").name
    r = await w({"intent": "pref_set", "pref_key": "briefing_section", "pref_section": "메일", "pref_on": False}).handle("t", "브리핑에서 메일 빼줘")
    assert "빼 둘게요" in r.text

    monkeypatch.setattr("agent.actions.weather_mod.section", lambda place: "### 날씨" if place == "부산" else None)
    r = await w({"intent": "pref_set", "pref_key": "weather_place", "pref_place": "없는곳"}).handle("t", "날씨 지역 없는곳으로 설정")
    assert not r.ok and scheduler.weather_place("엄마") != "없는곳"
    r = await w({"intent": "pref_set", "pref_key": "weather_place", "pref_place": "부산"}).handle("t", "날씨 지역 부산으로 설정")
    assert scheduler.weather_place("엄마") == "부산"
    text = (await w({"intent": "pref_list"}).handle("t", "내 설정 보여줘")).text
    assert "아침 브리핑: 끔" in text and "뺀 것: 메일" in text and "부산" in text and "21:00" in text
    assert not (users.owner.vault / "_Memory" / "설정.md").exists()  # 소유자 설정은 건드리지 않았다
