"""
Settings, read once from the environment (and a .env file, for local runs).

Everything that differs between a laptop and the cluster comes from environment
variables, so the same container image runs in both places. Secrets are never
written anywhere by Arlo; they are only read from the environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

# The repository root: src/arlo/settings.py -> ../../
REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    """Load the nearest .env (current folder, then the repo root). Shell variables win."""
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover
        return
    for candidate in (Path.cwd() / ".env", REPO_ROOT / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            return


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value == "":
        return default
    return value.strip().lower() not in ("0", "false", "no", "off")


def normalise_arango_url(url: str) -> str:
    """
    The server's base URL, scheme://host:port.

    A URL copied from the browser (".../ui/login", ".../_db/x/_admin/aardvark/...")
    points at the web UI, which answers every request with its HTML login page;
    the APIs live at the root. So paths into the UI or a database are dropped.
    """
    from urllib.parse import urlsplit

    url = url.split(" #")[0].strip().rstrip("/")  # an inline comment some env-file readers keep
    if not url:
        return url
    parts = urlsplit(url)
    path = parts.path
    for marker in ("/ui", "/_db/", "/_admin/"):
        index = path.find(marker)
        if index >= 0 and (marker.endswith("/") or path[index + len(marker):][:1] in ("", "/")):
            path = path[:index]
            break
    return f"{parts.scheme}://{parts.netloc}{path}".rstrip("/")


def _in_container(url: str) -> str:
    """In Docker, localhost is the container itself: reach the host's port-forward instead."""
    if not Path("/.dockerenv").exists():
        return url
    for local in ("://127.0.0.1", "://localhost"):
        url = url.replace(local, "://host.docker.internal", 1)
    return url


def _path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    return Path(value).expanduser().resolve() if value else default


@dataclass(frozen=True)
class Settings:
    # --- Arango Contextual Data Platform -------------------------------------
    arango_url: str
    arango_username: str
    arango_password: str
    verify_tls: bool

    # The database Arlo keeps everything in, and the AI Suite project inside it.
    # The project name is also the prefix of every collection AutoGraph creates
    # (arlokb_Chunks, arlokb_Entities, ...). Arlo's own collections are arlo_*.
    db_name: str
    project: str

    # --- LLMs --------------------------------------------------------------------
    openai_api_key: str
    chat_model: str
    embedding_model: str
    # The model used to extract the feature timeline from release notes.
    timeline_model: str

    # --- Local paths ---------------------------------------------------------------
    data_dir: Path
    sources_file: Path

    # --- Query service ---------------------------------------------------------------
    api_url: str  # where the MCP server and CLI reach the query service
    public_url: str  # how people reach Arlo's web UI (links to internal documents in citations)

    # --- Optional connector credentials -----------------------------------------------
    github_token: str = ""
    atlassian_base_url: str = ""
    atlassian_email: str = ""
    atlassian_api_token: str = ""
    google_service_account_file: str = ""

    # Retriever search mode used when a question does not name one: local | unified | global.
    # local scored best on the smoke and spot-check questions (2026-11-17); unified is ~3x faster.
    query_mode: str = "local"

    # How a question is understood before searching (intent, product, version scope; understand.py):
    # "decisions" = OpenAI's Decisions API (choice questions, ~1 s, ~$0.00003 a question), falling
    # back to the rules when it fails; "rules" = text patterns only (no model call).
    understanding: str = "decisions"
    decision_model: str = "gpt-6-luna"

    # Keep the corpus folder (manifest, page files) in the database too, so a sync in an
    # ephemeral container restores it first and saves it after collecting (state.py).
    corpus_in_db: bool = True

    # Weekly sync inside `arlo serve` (scheduler.py), cron syntax in UTC; "" = off.
    # The image sets "0 8 * * 6" (Saturday 08:00) for the platform's Container Manager.
    sync_schedule: str = ""

    # An administrator login, only for what Arlo's own user may not do: creating the database
    # and Arlo's user (`arlo setup-user`), `arlo teardown`, deploying to the Container Manager.
    # Everything else runs as ARANGO_USERNAME (arlo_user: read/write on the Arlo database only).
    admin_username: str = ""
    admin_password: str = ""

    # Where `arlo backup` writes (a folder per backup)
    backup_dir: Path = REPO_ROOT / "backups"

    extra: dict = field(default_factory=dict)

    # Derived paths -------------------------------------------------------------
    @property
    def corpus_dir(self) -> Path:
        return self.data_dir / "corpus"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def dropbox_dir(self) -> Path:
        return self.data_dir / "dropbox"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def manifest_file(self) -> Path:
        return self.corpus_dir / "manifest.json"

    @property
    def curated_links_file(self) -> Path:
        return self.data_dir / "curated_links.json"

    def require_platform(self) -> None:
        missing = [
            name
            for name, value in (
                ("ARANGO_URL", self.arango_url),
                ("ARANGO_USERNAME", self.arango_username),
                ("ARANGO_PASSWORD", self.arango_password),
            )
            if not value
        ]
        if missing:
            raise SystemExit(f"Missing settings: {', '.join(missing)}. Put them in .env (see .env.example).")

    def require_openai(self) -> None:
        if not self.openai_api_key:
            raise SystemExit("Missing OPENAI_API_KEY. Put it in .env (see .env.example).")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    _load_dotenv()
    env = os.environ.get
    data_dir = _path("ARLO_DATA_DIR", REPO_ROOT / "data")
    settings = Settings(
        arango_url=_in_container(normalise_arango_url(env("ARANGO_URL", ""))),
        arango_username=env("ARANGO_USERNAME", ""),
        arango_password=env("ARANGO_PASSWORD", ""),
        admin_username=env("ARANGO_ADMIN_USERNAME", ""),
        admin_password=env("ARANGO_ADMIN_PASSWORD", ""),
        verify_tls=_bool("ARANGO_VERIFY_TLS", True),
        db_name=env("ARLO_DB_NAME", "arlo"),
        project=env("ARLO_PROJECT", "arlokb"),
        openai_api_key=env("OPENAI_API_KEY", ""),
        chat_model=env("ARLO_CHAT_MODEL", "gpt-5.4-mini"),
        embedding_model=env("ARLO_EMBEDDING_MODEL", "text-embedding-3-small"),
        timeline_model=env("ARLO_TIMELINE_MODEL", env("ARLO_CHAT_MODEL", "gpt-5.4-mini")),
        data_dir=data_dir,
        sources_file=_path("ARLO_SOURCES_FILE", REPO_ROOT / "config" / "sources.yaml"),
        api_url=env("ARLO_API_URL", "http://127.0.0.1:8080").rstrip("/"),
        public_url=env("ARLO_PUBLIC_URL", "http://127.0.0.1:8080").rstrip("/"),
        github_token=env("GITHUB_TOKEN", ""),
        atlassian_base_url=env("ATLASSIAN_BASE_URL", "").rstrip("/"),
        atlassian_email=env("ATLASSIAN_EMAIL", ""),
        atlassian_api_token=env("ATLASSIAN_API_TOKEN", ""),
        google_service_account_file=env("GOOGLE_SERVICE_ACCOUNT_FILE", ""),
        backup_dir=_path("ARLO_BACKUP_DIR", REPO_ROOT / "backups"),
        query_mode=env("ARLO_QUERY_MODE", "local") or "local",
        understanding=(env("ARLO_UNDERSTANDING", "decisions") or "decisions").lower(),
        decision_model=env("ARLO_DECISION_MODEL", "gpt-6-luna") or "gpt-6-luna",
        corpus_in_db=_bool("ARLO_CORPUS_IN_DB", True),
        sync_schedule=env("ARLO_SYNC_SCHEDULE", ""),
    )
    if not settings.verify_tls:
        try:
            import urllib3

            urllib3.disable_warnings()
        except ImportError:  # pragma: no cover
            pass
    return settings
