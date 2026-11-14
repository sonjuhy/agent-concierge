"""사용자 목록 (멀티 사용자). docs/MULTI_USER.md 참고.

data/users.yaml 이 없으면 기존 1인 구성(SLACK_ALLOWED_USER_ID + .env 의 Vault·agy 프로필·Google 토큰)으로 동작한다.

    shared: ~/Family/공유                  # 모두 읽고 쓰는 공용 폴더 (선택)
    users:
      - name: 나
        slack_id: U0XXXXXXXXX
        role: owner                         # owner: claude(--deep·메일 요약)·문서 색인·헬스체크
      - name: 가족A
        slack_id: U0XXXXXXX
        role: family                        # family: agy 만 사용, 메일은 목록만

owner 는 .env 의 Vault·agy 프로필·Google 토큰을 그대로 쓴다.
family 는 ~/Family/<이름>/ (폴더), data/users/<이름>/agy-home, data/users/<이름>/google_token.json 을 쓴다.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

import yaml

from agent.config import Settings

ROOT = Path(__file__).resolve().parents[2]
USERS_FILE = ROOT / "data" / "users.yaml"
FAMILY_ROOT = Path("~/Family").expanduser()
OWNER_GOOGLE_TOKEN = ROOT / "data" / "google_token.json"


@dataclass(frozen=True)
class User:
    name: str
    slack_id: str
    role: str  # owner | family
    vault: Path
    agy_home: Path
    google_token: Path

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    def settings(self, base: Settings, shared: Path | None = None) -> Settings:
        """이 사용자의 폴더·agy 프로필로 바꾼 설정 (라우터·agy 격리가 이 값을 쓴다)."""
        return replace(base, vault=self.vault, agy_home=self.agy_home,
                       agy_own_token=not self.is_owner, shared=shared)


@dataclass(frozen=True)
class Users:
    users: tuple[User, ...]
    shared: Path | None = None

    def by_slack(self, slack_id: str | None) -> User | None:
        return next((u for u in self.users if u.slack_id == slack_id), None)

    def by_name(self, name: str | None) -> User | None:
        return next((u for u in self.users if u.name == name), None)

    @property
    def owner(self) -> User:
        return next(u for u in self.users if u.is_owner)

    @classmethod
    def load(cls, base: Settings, path: Path = USERS_FILE, data_dir: Path = ROOT / "data") -> Users:
        """data_dir: 가족의 agy 프로필·Google 토큰을 둘 곳 (테스트는 임시 폴더)."""
        owner_id = os.environ.get("SLACK_ALLOWED_USER_ID", "")
        if not path.exists():
            return cls((User("owner", owner_id, "owner", base.vault, base.agy_home, OWNER_GOOGLE_TOKEN),))
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        users = []
        for u in data.get("users") or []:
            name, role = str(u["name"]), u.get("role", "family")
            if role == "owner":
                users.append(User(name, str(u.get("slack_id") or owner_id), "owner",
                                  base.vault, base.agy_home, OWNER_GOOGLE_TOKEN))
            else:
                home = data_dir / "users" / name
                vault = Path(u.get("vault") or FAMILY_ROOT / name).expanduser()
                users.append(User(name, str(u["slack_id"]), "family", vault,
                                  home / "agy-home", home / "google_token.json"))
        if sum(u.is_owner for u in users) != 1:
            raise ValueError("users.yaml 에 owner 가 정확히 한 명 있어야 합니다")
        if len({u.slack_id for u in users}) != len(users) or len({u.name for u in users}) != len(users):
            raise ValueError("users.yaml 의 name·slack_id 가 중복됩니다")
        for u in users:  # 검증을 통과한 뒤에만 가족 폴더를 만든다
            if not u.is_owner:
                u.vault.mkdir(parents=True, exist_ok=True)
        shared = data.get("shared")
        return cls(tuple(users), Path(shared).expanduser() if shared else None)


# ---- 가족 추가·삭제 (서버에서 실행하거나, 소유자가 봇 DM 에서 `가족 추가 이름 @멘션`) ----
#   uv run python -m agent.users list
#   uv run python -m agent.users add <이름> <Slack 멤버 ID>
#   uv run python -m agent.users remove <이름>
SLACK_ID_RE = r"[UW][A-Z0-9]{8,}"
OWNER_NAME = "owner"  # 1인 구성 때의 이름. 바꾸면 기존 할 일·예약이 다른 사람 것으로 보인다


def _read(path: Path) -> dict:
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def check_family(name: str, slack_id: str, path: Path = USERS_FILE) -> None:
    """추가할 수 없는 이름·ID 면 ValueError (파일은 건드리지 않는다)."""
    import re

    if not re.fullmatch(SLACK_ID_RE, slack_id):
        raise ValueError(f"Slack 멤버 ID 모양이 아닙니다 (예: U0ABC12345): {slack_id}")
    if not name or name == OWNER_NAME or name.startswith(".") or len(name) > 30 or re.search(r"[/\\\s<>@|:*`]", name):
        raise ValueError("이름은 띄어쓰기·기호 없이 30자 안으로 적어 주세요 (폴더 이름으로 씁니다)")
    owner_id = os.environ.get("SLACK_ALLOWED_USER_ID", "")
    users = _read(path).get("users") or [{"name": OWNER_NAME, "slack_id": owner_id}]
    if any(u["name"] == name or str(u.get("slack_id")) == slack_id for u in users):
        raise ValueError("이미 있는 이름이거나 이미 등록된 사람입니다")


def add_family(name: str, slack_id: str, path: Path = USERS_FILE, owner_id: str | None = None) -> None:
    """가족 한 명을 목록에 넣는다. 목록 파일이 없으면 지금의 1인 구성(소유자)을 먼저 적는다."""
    name, slack_id = name.strip(), slack_id.strip()
    check_family(name, slack_id, path)
    data = _read(path)
    users = data.setdefault("users", [])
    if not users:
        owner_id = owner_id if owner_id is not None else os.environ.get("SLACK_ALLOWED_USER_ID", "")
        if not owner_id:
            raise ValueError(".env 의 SLACK_ALLOWED_USER_ID 가 비어 있어 소유자를 적을 수 없습니다")
        users.append({"name": OWNER_NAME, "slack_id": owner_id, "role": "owner"})
    users.append({"name": name, "slack_id": slack_id, "role": "family"})
    _write(path, data)


def remove_family(name: str, path: Path = USERS_FILE) -> bool:
    """목록에서만 뺀다. 그 사람의 폴더·로그인 정보는 지우지 않는다."""
    data = _read(path)
    users = data.get("users") or []
    kept = [u for u in users if not (u["name"] == name and u.get("role", "family") != "owner")]
    if len(kept) == len(users):
        return False
    data["users"] = kept
    _write(path, data)
    return True


def _main(argv: list[str]) -> int:
    from agent.config import load_dotenv

    load_dotenv(ROOT / ".env")
    cmd = argv[0] if argv else "list"
    try:
        if cmd == "add" and len(argv) == 3:
            add_family(argv[1], argv[2])
            print(f"추가했습니다: {argv[1]}\n1) 봇 재시작: systemctl --user restart agent\n"
                  f"2) {argv[1]} 님이 Slack 에서 봇에게 DM 으로 `도움말` 을 보내고 안내대로 로그인")
        elif cmd == "remove" and len(argv) == 2:
            print("뺐습니다 (폴더·로그인 정보는 그대로). 봇을 재시작하세요." if remove_family(argv[1]) else "그런 가족이 없습니다.")
        elif cmd == "list":
            users = _read(USERS_FILE).get("users") or []
            print("\n".join(f"{u['name']}\t{u.get('role', 'family')}\t{u.get('slack_id')}" for u in users)
                  or "users.yaml 이 없습니다 (1인 구성).")
        else:
            print("사용법: python -m agent.users [list | add <이름> <Slack 멤버 ID> | remove <이름>]")
            return 2
    except ValueError as e:
        print(f"실패: {e}")
        return 1
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv[1:]))
