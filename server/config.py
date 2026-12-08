"""Runtime configuration loaded from environment variables (and optional .env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = value.strip().strip("\"'")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    root: Path
    bind_host: str
    bind_port: int
    data_dir: Path
    runs_dir: Path
    assets_cache_dir: Path
    dsh_base_url: str
    dsh_cookie_file: Path
    dsh_login_token: str
    dsh_server_cwd_root: str
    text_backend: str
    direct_provider: str
    ark_api_key: str
    ark_base_url: str
    tos_bucket: str
    tos_region: str
    tos_endpoint: str
    max_concurrent_runs: int
    stage_wait_seconds: int
    video_timeout_seconds: int
    video_poll_seconds: int
    mock_ai: bool
    basic_auth_user: str
    basic_auth_password: str
    cors_origins: tuple[str, ...]


def load_settings() -> Settings:
    _load_dotenv(ROOT / ".env")

    data_dir = Path(os.environ.get("DATA_DIR") or (ROOT / "data")).expanduser().resolve()
    runs_dir = Path(os.environ.get("RUNS_DIR") or (data_dir / "runs")).expanduser().resolve()
    assets_cache_dir = Path(
        os.environ.get("ASSETS_CACHE_DIR") or (data_dir / "assets-cache")
    ).expanduser().resolve()
    dsh_cookie_file = Path(
        os.environ.get("DSH_COOKIE_FILE") or (data_dir / "dsh" / "cookies.txt")
    ).expanduser().resolve()

    cors_raw = os.environ.get("CORS_ORIGINS", "")
    cors_origins = tuple(item.strip() for item in cors_raw.split(",") if item.strip())

    return Settings(
        root=ROOT,
        bind_host=os.environ.get("BIND_HOST", "0.0.0.0"),
        bind_port=int(os.environ.get("BIND_PORT", "8100")),
        data_dir=data_dir,
        runs_dir=runs_dir,
        assets_cache_dir=assets_cache_dir,
        dsh_base_url=(os.environ.get("DSH_BASE_URL") or "http://127.0.0.1:63646/").rstrip("/") + "/",
        dsh_cookie_file=dsh_cookie_file,
        dsh_login_token=(os.environ.get("DSH_LOGIN_TOKEN") or os.environ.get("DSH_LOGIN_LINK") or "").strip(),
        dsh_server_cwd_root=(os.environ.get("DSH_SERVER_CWD_ROOT") or "").strip(),
        text_backend=(os.environ.get("TEXT_BACKEND") or "direct").strip().lower(),
        direct_provider=(os.environ.get("DIRECT_PROVIDER") or "google").strip().lower(),
        ark_api_key=(os.environ.get("ARK_API_KEY") or "").strip(),
        ark_base_url=(os.environ.get("ARK_BASE_URL") or "").strip(),
        tos_bucket=(os.environ.get("TOS_BUCKET") or "").strip(),
        tos_region=(os.environ.get("TOS_REGION") or "cn-beijing").strip(),
        tos_endpoint=(os.environ.get("TOS_ENDPOINT") or "https://tos-cn-beijing.volces.com").strip(),
        max_concurrent_runs=max(1, int(os.environ.get("MAX_CONCURRENT_RUNS", "2"))),
        stage_wait_seconds=max(60, int(os.environ.get("STAGE_WAIT_SECONDS", "600"))),
        video_timeout_seconds=max(60, int(os.environ.get("VIDEO_TIMEOUT_SECONDS", "900"))),
        video_poll_seconds=max(5, int(os.environ.get("VIDEO_POLL_SECONDS", "15"))),
        mock_ai=_env_bool("MOCK_AI", False),
        basic_auth_user=(os.environ.get("APP_BASIC_AUTH_USER") or "").strip(),
        basic_auth_password=(os.environ.get("APP_BASIC_AUTH_PASSWORD") or "").strip(),
        cors_origins=cors_origins,
    )
