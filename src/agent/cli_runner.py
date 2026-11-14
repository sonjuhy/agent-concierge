"""agy / claude -p 를 서브프로세스로 실행하는 공통 래퍼.

- 각 호출은 새 프로세스 그룹에서 실행하고, 타임아웃 시 그룹 전체를 SIGKILL 한다.
- 두 CLI 모두 --output-format json 결과를 CLIResult 하나로 정규화한다.
- trusted=False 이면 도구/MCP 를 끄고 빈 임시 디렉터리에서 실행한다 (외부 텍스트 처리용).
  claude 는 도구 자체를 끈다. agy 는 isolated=True (agy_profile.prepare_isolated 의 격리 래퍼)일 때만 허용한다.

실측 출력 형식 (2026-10-22):
  agy    -> {"conversation_id", "status": "SUCCESS"|"ERROR", "response", "error"?, "usage", ...}
  claude -> {"session_id", "is_error", "result", "subtype", "total_cost_usd", "usage", ...}
"""

from __future__ import annotations

import asyncio
import base64
import enum
import json
import logging
import os
import signal
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

# Linux 단일 인자 최대 길이(MAX_ARG_STRLEN=128KiB). agy 는 프롬프트를 argv 로만 받는다.
AGY_MAX_PROMPT_BYTES = 120 * 1024


class Engine(enum.StrEnum):
    AGY = "agy"
    CLAUDE = "claude"


@dataclass
class CLIResult:
    engine: Engine
    ok: bool
    text: str = ""
    session_id: str | None = None
    error: str | None = None
    timed_out: bool = False
    returncode: int | None = None
    duration: float = 0.0
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None
    raw: dict[str, Any] | None = None


@dataclass
class CLIRequest:
    engine: Engine
    prompt: str
    model: str | None = None
    resume: str | None = None  # agy: conversation_id, claude: session_id
    system_prompt: str | None = None  # claude 전용 (--append-system-prompt)
    trusted: bool = True
    cwd: str | None = None
    timeout: float = 120.0
    extra_args: list[str] = field(default_factory=list)
    wrapper: list[str] = field(default_factory=list)  # 예: bwrap 인자 (agy_profile.bwrap_prefix)
    env: dict[str, str] = field(default_factory=dict)
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (media type, 바이트). agy 는 격리 실행에서만
    isolated: bool = False  # agy 전용: 격리 래퍼로 실행 (가족의 외부 텍스트 처리)


def build_command(req: CLIRequest, binary: str) -> tuple[list[str], bytes | None]:
    """실행할 argv 와 stdin 입력을 만든다."""
    if req.engine is Engine.AGY:
        if not req.trusted and not (req.isolated and req.wrapper):
            # 실측(2026-10-22): agy -p 는 승인 없이 도구를 실행하고 --sandbox 로도 파일 쓰기가 막히지 않는다.
            raise ValueError("agy cannot run untrusted content without the isolated wrapper; use claude")
        if req.images and req.trusted:
            raise ValueError("agy reads images only in isolated runs")
        prompt = f"{req.system_prompt}\n\n{req.prompt}" if req.system_prompt else req.prompt
        if len(prompt.encode()) > AGY_MAX_PROMPT_BYTES:
            raise ValueError(f"agy prompt exceeds {AGY_MAX_PROMPT_BYTES} bytes")
        cmd = [binary, "--output-format", "json"]
        if req.model:
            cmd += ["--model", req.model]
        if req.resume:
            cmd += ["--conversation", req.resume]
        cmd += req.extra_args
        # -p 바로 뒤에 프롬프트를 붙여야 다른 플래그를 프롬프트로 오인하지 않는다.
        cmd += ["--print", prompt]
        return cmd, None

    cmd = [binary, "-p", "--output-format", "json"]
    if req.model:
        cmd += ["--model", req.model]
    if req.resume:
        cmd += ["--resume", req.resume]
    if req.system_prompt:
        cmd += ["--append-system-prompt", req.system_prompt]
    if not req.trusted:
        cmd += ["--tools", "", "--strict-mcp-config"]
    cmd += req.extra_args
    if req.images:
        # 이미지는 stream-json 입력으로만 넣을 수 있다 (도구 없이도 모델이 직접 본다). 출력도 stream-json 이어야 한다
        cmd[cmd.index("--output-format") + 1] = "stream-json"
        cmd += ["--verbose", "--input-format", "stream-json"]
        content = [{"type": "image", "source": {"type": "base64", "media_type": mime,
                                                "data": base64.b64encode(data).decode()}} for mime, data in req.images]
        message = {"type": "user", "message": {"role": "user", "content": [*content, {"type": "text", "text": req.prompt}]}}
        return cmd, (json.dumps(message, ensure_ascii=False) + "\n").encode()
    # claude 는 stdin 프롬프트를 지원하므로 길이 제한을 피한다.
    return cmd, req.prompt.encode()


def parse_output(engine: Engine, stdout: bytes) -> CLIResult:
    text = stdout.decode("utf-8", errors="replace").strip()
    if engine is Engine.CLAUDE and "\n" in text:  # stream-json: 마지막 result 줄이 json 출력과 같은 모양이다
        text = next((ln for ln in reversed(text.splitlines()) if '"type":"result"' in ln.replace(" ", "")), text)
    try:
        data = json.loads(text or "null")
    except json.JSONDecodeError as e:
        return CLIResult(engine, ok=False, error=f"invalid JSON output: {e}")
    if not isinstance(data, dict):
        return CLIResult(engine, ok=False, error="empty or non-object JSON output")

    if engine is Engine.AGY:
        ok = data.get("status") == "SUCCESS"
        return CLIResult(
            engine,
            ok=ok,
            text=(data.get("response") or "").strip(),
            session_id=data.get("conversation_id") or None,
            error=None if ok else (data.get("error") or f"status={data.get('status')}"),
            usage=data.get("usage") or {},
            raw=data,
        )

    ok = not data.get("is_error") and data.get("subtype") == "success"
    return CLIResult(
        engine,
        ok=ok,
        text=(data.get("result") or "").strip(),
        session_id=data.get("session_id") or None,
        error=None if ok else (data.get("result") or f"subtype={data.get('subtype')}"),
        usage=data.get("usage") or {},
        cost_usd=data.get("total_cost_usd"),
        raw=data,
    )


def _kill_group(proc: asyncio.subprocess.Process) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


IMAGE_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
SANDBOX = "@SANDBOX@"  # agy_profile.SANDBOX 와 같다: 격리 래퍼 안의 작업 폴더 자리
WORK = "/tmp/work"


def stage_isolated(req: CLIRequest, sandbox: str) -> CLIRequest:
    """격리된 agy 실행 준비: 사진을 작업 폴더에 두고(모델이 read_file 로 본다), 래퍼의 작업 폴더 자리를 채운다.
    프롬프트가 argv 한도를 넘으면 그것도 파일로 둔다."""
    prompt, names = req.prompt, []
    for i, (mime, data) in enumerate(req.images, 1):
        names.append(f"image{i}.{IMAGE_EXT.get(mime, 'jpg')}")
        with open(os.path.join(sandbox, names[-1]), "wb") as f:
            f.write(data)
    if len(f"{req.system_prompt or ''}\n\n{prompt}".encode()) > AGY_MAX_PROMPT_BYTES:
        with open(os.path.join(sandbox, "request.txt"), "w", encoding="utf-8") as f:
            f.write(prompt)
        prompt = f"요청과 자료가 길어 파일에 담았다. read_file 로 {WORK}/request.txt 를 한 번 읽고 그 안의 요청을 처리하라."
    if names:
        prompt += ("\n\n[첨부 사진] read_file 로 아래 파일만 한 번에 열어 본다 (다른 파일·도구는 쓰지 않는다):\n"
                   + "\n".join(f"- {WORK}/{n}" for n in names))
    os.chmod(sandbox, 0o755)
    return CLIRequest(**{**req.__dict__, "prompt": prompt, "images": [],
                         "wrapper": [sandbox if a == SANDBOX else a for a in req.wrapper]})


async def run_cli(req: CLIRequest, binary: str | None = None) -> CLIResult:
    binary = binary or req.engine.value
    started = time.monotonic()
    env = {**os.environ, "TZ": os.environ.get("TZ", "Asia/Seoul"), **req.env}
    with tempfile.TemporaryDirectory(prefix="agent-untrusted-") as sandbox:
        try:
            if req.engine is Engine.AGY and req.isolated:
                req = stage_isolated(req, sandbox)
            cmd, stdin = build_command(req, binary)
        except ValueError as e:
            return CLIResult(req.engine, ok=False, error=str(e))
        cmd = [*req.wrapper, *cmd]
        cwd = req.cwd if req.trusted else sandbox
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,  # 자식까지 한 번에 죽이기 위한 별도 프로세스 그룹
            )
        except FileNotFoundError:
            return CLIResult(req.engine, ok=False, error=f"binary not found: {binary}")

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(stdin), timeout=req.timeout)
        except (TimeoutError, asyncio.CancelledError) as e:
            _kill_group(proc)
            await proc.wait()
            if isinstance(e, asyncio.CancelledError):
                raise
            log.warning("%s timed out after %.0fs", req.engine, req.timeout)
            return CLIResult(
                req.engine,
                ok=False,
                error=f"timeout after {req.timeout:.0f}s",
                timed_out=True,
                returncode=proc.returncode,
                duration=time.monotonic() - started,
            )
        finally:
            # 정상 종료 후에도 남은 손자 프로세스가 있으면 정리
            _kill_group(proc)

    result = parse_output(req.engine, stdout)
    result.returncode = proc.returncode
    result.duration = time.monotonic() - started
    if proc.returncode != 0 and result.ok:
        result.ok = False
        result.error = f"exit code {proc.returncode}"
    if not result.ok and stderr:
        tail = stderr.decode("utf-8", errors="replace").strip()[-500:]
        result.error = f"{result.error}\n{tail}" if result.error else tail
    return result
