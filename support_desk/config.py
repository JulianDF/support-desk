"""Settings read from environment variables (spec section 8).

`load_settings` refuses to start outside demo mode when the admin password is
unset or "admin", the secret key is unset, or the team file is missing.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Variables whose presence means a ticketing system is configured.
TICKETING_CREDENTIALS = ("JIRA_BASE_URL", "JIRA_API_TOKEN")


class ConfigError(RuntimeError):
    """The configuration is unsafe or incomplete; the app must not start."""


def is_demo(env: Mapping[str, str]) -> bool:
    """Demo when SUPPORT_DESK_MODE=demo, or when it is unset and no ticketing credentials are set."""
    mode = (env.get("SUPPORT_DESK_MODE") or "").strip().lower()
    if mode == "demo":
        return True
    if mode:
        return False
    return not any((env.get(k) or "").strip() for k in TICKETING_CREDENTIALS)


def _database_url(env: Mapping[str, str], data_dir: Path) -> str:
    url = (env.get("DATABASE_URL") or "").strip()
    if not url:
        return f"sqlite:///{data_dir / 'support-desk.db'}"
    # Accept plain Postgres URLs and use the psycopg 3 driver.
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


@dataclass(frozen=True)
class Settings:
    demo: bool
    env: Mapping[str, str] = field(repr=False)
    database_url: str
    data_dir: Path
    team_file: Path | None
    admin_user: str
    admin_password: str = field(repr=False)
    secret_key: str = field(repr=False)
    brand_dir: Path
    default_brand_dir: Path
    static_dir: Path
    host: str = "0.0.0.0"
    port: int = 8000
    secure_cookies: bool = False
    session_max_age: int = 12 * 3600

    @property
    def mode(self) -> str:
        return "demo" if self.demo else "live"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = dict(os.environ if env is None else env)
    demo = is_demo(env)
    data_dir = Path(env.get("SUPPORT_DESK_DATA_DIR") or "data")
    team = (env.get("SUPPORT_DESK_TEAM_FILE") or "").strip()
    team_file = Path(team) if team else None
    user = (env.get("SUPPORT_DESK_ADMIN_USER") or "").strip() or "admin"
    password = env.get("SUPPORT_DESK_ADMIN_PASSWORD") or ""
    secret = env.get("SUPPORT_DESK_SECRET_KEY") or ""

    if demo:
        # Demo login is admin / admin and is shown on the login screen.
        user, password = "admin", "admin"
        secret = secret or secrets.token_urlsafe(32)
    else:
        problems = []
        if not password or password == "admin":
            problems.append("SUPPORT_DESK_ADMIN_PASSWORD must be set and must not be 'admin'.")
        if not secret:
            problems.append("SUPPORT_DESK_SECRET_KEY must be set.")
        if team_file is None:
            problems.append("SUPPORT_DESK_TEAM_FILE must point at the team and routing file.")
        elif not team_file.is_file():
            problems.append(f"Team file not found: {team_file}")
        if problems:
            raise ConfigError("Refusing to start outside demo mode: " + " ".join(problems))

    try:
        port = int(env.get("SUPPORT_DESK_PORT") or 8000)
    except ValueError as exc:
        raise ConfigError("SUPPORT_DESK_PORT must be a number.") from exc

    return Settings(
        demo=demo,
        env=env,
        database_url=_database_url(env, data_dir),
        data_dir=data_dir,
        team_file=team_file,
        admin_user=user,
        admin_password=password,
        secret_key=secret,
        brand_dir=Path(env.get("SUPPORT_DESK_BRAND_DIR") or data_dir / "brand"),
        default_brand_dir=Path(env.get("SUPPORT_DESK_DEFAULT_BRAND_DIR") or ROOT / "brand" / "default"),
        static_dir=Path(__file__).resolve().parent / "web" / "static",
        host=env.get("SUPPORT_DESK_HOST") or "0.0.0.0",
        port=port,
        secure_cookies=(env.get("SUPPORT_DESK_SECURE_COOKIES") or "").lower() in ("1", "true", "yes"),
    )
