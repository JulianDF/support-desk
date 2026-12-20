"""Settings read from environment variables (spec section 8).

`load_settings` refuses to start outside demo mode when the admin password is
unset or "admin", the secret key is unset or shorter than 32 characters, or the
team file is missing. In live mode session cookies are Secure (HTTPS only)
unless SUPPORT_DESK_SECURE_COOKIES=0 turns that off for plain-HTTP testing.

The mode is `demo` or `live`. With SUPPORT_DESK_MODE unset the app starts as
the keyless demo, but only when nothing that belongs to a live setup is
configured; otherwise it refuses to guess. Any other value is an error.
"""

from __future__ import annotations

import ipaddress
import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MODES = ("demo", "live")

# Variables that only make sense in live mode. If any is set while
# SUPPORT_DESK_MODE is unset, the app refuses to start instead of guessing.
LIVE_SETTINGS = (
    "SUPPORT_DESK_ADMIN_USER",
    "SUPPORT_DESK_ADMIN_PASSWORD",
    "SUPPORT_DESK_SECRET_KEY",
    "SUPPORT_DESK_TEAM_FILE",
    "SUPPORT_DESK_TICKETING",
    "SUPPORT_DESK_CRM",
    "JIRA_BASE_URL",
    "JIRA_EMAIL",
    "JIRA_API_TOKEN",
    "JIRA_WEBHOOK_SECRET",
    "HUBSPOT_ACCESS_TOKEN",
    "SUPPORT_DESK_LLM_PROVIDER",
    "KB_BACKEND",
    "KB_FOLDER",
    "KB_MCP_URL",
    "KB_MCP_COMMAND",
)

# DATABASE_URL values that do not count as live configuration: the one
# docker-compose.yml sets when POSTGRES_PASSWORD is left at its default.
DEFAULT_DATABASE_URLS = (
    "postgresql://support_desk:support-desk-local-only@db:5432/support_desk",
)


MIN_SECRET_KEY = 32

# Addresses whose X-Forwarded-For / X-Forwarded-Proto headers are believed when
# SUPPORT_DESK_TRUSTED_PROXIES is empty: a reverse proxy on the same machine.
DEFAULT_TRUSTED_PROXIES = "127.0.0.1,::1"

TRUE = ("1", "true", "yes", "on")
FALSE = ("0", "false", "no", "off")


class ConfigError(RuntimeError):
    """The configuration is unsafe or incomplete; the app must not start."""


def resolve_mode(env: Mapping[str, str]) -> str:
    """Return "demo" or "live" from SUPPORT_DESK_MODE; raise ConfigError when it is unclear."""
    raw = env.get("SUPPORT_DESK_MODE") or ""
    mode = raw.strip().lower()
    if mode in MODES:
        return mode
    if mode:
        raise ConfigError(f"SUPPORT_DESK_MODE must be 'demo' or 'live', not {raw.strip()!r}.")
    found = [k for k in LIVE_SETTINGS if (env.get(k) or "").strip()]
    database_url = (env.get("DATABASE_URL") or "").strip()
    if database_url and database_url not in DEFAULT_DATABASE_URLS:
        found.append("DATABASE_URL")
    if found:
        raise ConfigError(
            "SUPPORT_DESK_MODE is not set, but live settings are: " + ", ".join(found) + ". "
            "Set SUPPORT_DESK_MODE=live to run against your systems, or SUPPORT_DESK_MODE=demo "
            "(and remove these settings) for the demo."
        )
    return "demo"


def is_demo(env: Mapping[str, str]) -> bool:
    return resolve_mode(env) == "demo"


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in TRUE:
        return True
    if raw in FALSE:
        return False
    raise ConfigError(f"{name} must be 1 or 0 (true or false), not {raw!r}.")


def trusted_proxies(env: Mapping[str, str]) -> str:
    """The reverse proxy addresses (IPs or networks) whose forwarded headers are believed.

    "*" is refused: it would let any client choose its own address and get
    around the per-address login limits.
    """
    raw = (env.get("SUPPORT_DESK_TRUSTED_PROXIES") or "").strip()
    if not raw:
        return DEFAULT_TRUSTED_PROXIES
    out = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "*":
            raise ConfigError(
                "SUPPORT_DESK_TRUSTED_PROXIES must list the proxy's addresses or networks, not '*': "
                "with '*' every client could set its own address."
            )
        try:
            net = ipaddress.ip_network(part, strict=False)
        except ValueError as exc:
            raise ConfigError(
                f"SUPPORT_DESK_TRUSTED_PROXIES: {part!r} is not an IP address or network such as 172.18.0.0/16."
            ) from exc
        out.append(str(net.network_address) if net.num_addresses == 1 else str(net))
    return ",".join(out) or DEFAULT_TRUSTED_PROXIES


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
    trusted_proxies: str = DEFAULT_TRUSTED_PROXIES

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
        # Demo login is admin / admin and is shown on the login screen. A configured
        # admin login is never replaced silently.
        if (env.get("SUPPORT_DESK_ADMIN_PASSWORD") or "").strip() or (
            env.get("SUPPORT_DESK_ADMIN_USER") or ""
        ).strip():
            raise ConfigError(
                "Demo mode always logs in as admin / admin, but SUPPORT_DESK_ADMIN_USER or "
                "SUPPORT_DESK_ADMIN_PASSWORD is set. Remove them for the demo, or set "
                "SUPPORT_DESK_MODE=live."
            )
        user, password = "admin", "admin"
        secret = secret or secrets.token_urlsafe(32)
    else:
        problems = []
        if not password or password == "admin":
            problems.append("SUPPORT_DESK_ADMIN_PASSWORD must be set and must not be 'admin'.")
        if not secret:
            problems.append("SUPPORT_DESK_SECRET_KEY must be set.")
        elif len(secret) < MIN_SECRET_KEY:
            problems.append(
                f"SUPPORT_DESK_SECRET_KEY must be at least {MIN_SECRET_KEY} characters "
                "(for example the output of: python -c \"import secrets; print(secrets.token_urlsafe(48))\")."
            )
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
        # Secure by default in live mode; SUPPORT_DESK_SECURE_COOKIES=0 for plain-HTTP testing.
        # The demo runs on http://localhost, so it defaults to off.
        secure_cookies=_flag(env, "SUPPORT_DESK_SECURE_COOKIES", default=not demo),
        trusted_proxies=trusted_proxies(env),
    )
