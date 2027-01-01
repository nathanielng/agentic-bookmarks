"""Configuration from environment variables (optionally loaded from a .env file)."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

APP_SUPPORT_DIR = Path.home() / "Library" / "Application Support" / "bmk"
LOG_DIR = Path.home() / "Library" / "Logs" / "bmk"

CLOUDTABS_CANDIDATES = [
    Path.home() / "Library/Containers/com.apple.Safari/Data/Library/Safari/CloudTabs.db",
    Path.home() / "Library/Safari/CloudTabs.db",
]


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name: str) -> list[str]:
    value = os.getenv(name, "")
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass
class Config:
    db_path: Path = field(default_factory=lambda: Path(os.getenv("BMK_DB_PATH", APP_SUPPORT_DIR / "bookmarks.db")).expanduser())
    cloudtabs_path: Path | None = field(
        default_factory=lambda: Path(os.environ["BMK_CLOUDTABS_PATH"]).expanduser() if os.getenv("BMK_CLOUDTABS_PATH") else None
    )
    cloudtabs_devices: list[str] = field(default_factory=lambda: _env_list("BMK_CLOUDTABS_DEVICES"))
    cloudtabs_exclude_devices: list[str] = field(default_factory=lambda: _env_list("BMK_CLOUDTABS_EXCLUDE_DEVICES"))
    cloudtabs_auto_trash: bool = field(default_factory=lambda: _env_bool("BMK_CLOUDTABS_AUTO_TRASH", True))
    resurrect_on_new_save: bool = field(default_factory=lambda: _env_bool("BMK_RESURRECT_ON_NEW_SAVE", False))
    display_tz: str = field(default_factory=lambda: os.getenv("BMK_DISPLAY_TZ", "Asia/Singapore"))
    poll_interval: int = field(default_factory=lambda: int(os.getenv("BMK_POLL_INTERVAL", "1800")))
    # With cloud sync the background job wakes this often, to apply the cloud's changes; a full scan and sync
    # still happens every poll_interval.
    check_interval: int = field(default_factory=lambda: int(os.getenv("BMK_CHECK_INTERVAL", "120")))
    port: int = field(default_factory=lambda: int(os.getenv("BMK_PORT", "8765")))
    # "cloud" serves a copy of a published snapshot and records changes for the Mac (PLAN06); needs
    # BMK_SYNC_BUCKET, BMK_TOKEN and the sign-in settings. BMK_ALLOWED_HOSTS adds host names the web app answers to.
    mode: str = field(default_factory=lambda: os.getenv("BMK_MODE", "local").strip().lower())
    allowed_hosts: list[str] = field(default_factory=lambda: _env_list("BMK_ALLOWED_HOSTS"))
    cloud_token: str | None = field(default_factory=lambda: os.getenv("BMK_TOKEN") or None)
    # Cloud sign-in. "off" is for trying cloud mode on this Mac: it then answers to localhost only.
    auth: str = field(default_factory=lambda: os.getenv("BMK_AUTH", "cognito").strip().lower())
    public_url: str | None = field(default_factory=lambda: os.getenv("BMK_PUBLIC_URL") or None)
    cognito_domain: str | None = field(default_factory=lambda: os.getenv("BMK_COGNITO_DOMAIN") or None)
    cognito_user_pool_id: str | None = field(default_factory=lambda: os.getenv("BMK_COGNITO_USER_POOL_ID") or None)
    cognito_client_id: str | None = field(default_factory=lambda: os.getenv("BMK_COGNITO_CLIENT_ID") or None)
    auth_user: str | None = field(default_factory=lambda: os.getenv("BMK_AUTH_USER") or None)  # sub or email
    # Enrichment (CG3): fetch pages for titles, summaries and text. Off means nothing is fetched.
    enrich: bool = field(default_factory=lambda: _env_bool("BMK_ENRICH", True))
    # Seconds of enrichment after each `bmk ingest` (and so after each background scan); 0 disables it.
    process_budget: int = field(default_factory=lambda: int(os.getenv("BMK_PROCESS_BUDGET", "300")))
    fetch_concurrency: int = field(default_factory=lambda: int(os.getenv("BMK_FETCH_CONCURRENCY", "8")))
    # Local AI (CG6). Models are read from the Hugging Face cache; `bmk ai download` fetches them.
    # The LLM proposes the category list; the decision model (Jev-style) assigns categories.
    llm_model: str = field(default_factory=lambda: os.getenv("BMK_LLM_MODEL", "mlx-community/Qwen3.8-27B-4bit"))
    decider_repo: str = field(default_factory=lambda: os.getenv("BMK_DECIDER_REPO", "alibiserikbay/JevK5-GGUF"))
    decider_file: str = field(default_factory=lambda: os.getenv("BMK_DECIDER_FILE", "jevk5-9b-v0.3.3-Q5_K_M.gguf"))
    # Calibration temperatures belong to the model file (JevK5-GGUF card); change them with the file.
    decider_temperature: float = field(default_factory=lambda: float(os.getenv("BMK_DECIDER_TEMPERATURE", "1.316")))
    decider_knockout_temperature: float = field(default_factory=lambda: float(os.getenv("BMK_DECIDER_KNOCKOUT_TEMPERATURE", "1.05")))
    # An already running llama-server with the decision model; otherwise one is started on demand.
    decider_url: str | None = field(default_factory=lambda: os.getenv("BMK_DECIDER_URL") or None)
    decider_port: int = field(default_factory=lambda: int(os.getenv("BMK_DECIDER_PORT", "8091")))
    llama_server: str = field(default_factory=lambda: os.getenv("BMK_LLAMA_SERVER", "llama-server"))
    # Classification: proposals at or above this confidence are approved and applied automatically (revertible,
    # shown as AI-set); the rest wait for a person. 0 turns it off (everything is reviewed).
    auto_approve_min: float = field(default_factory=lambda: float(os.getenv("BMK_AUTO_APPROVE_MIN", "0.9")))
    # MCP: read and propose tools are always on; single-item writes (add, edit, keep, star, trash) need this.
    mcp_allow_writes: bool = field(default_factory=lambda: _env_bool("BMK_MCP_ALLOW_WRITES", False))

    # Which model categorises: "local" (the decision model on this Mac) or "bedrock" (a model on Amazon
    # Bedrock; bookmark text leaves the Mac). Bedrock confidence is uncalibrated, so auto-approval starts off.
    categorizer: str = field(default_factory=lambda: os.getenv("BMK_CATEGORIZER", "local").strip().lower())
    bedrock_model: str = field(default_factory=lambda: os.getenv("BMK_BEDROCK_MODEL", "qwen.qwen3-32b-v1:0"))
    bedrock_region: str = field(default_factory=lambda: os.getenv("BMK_BEDROCK_REGION", "us-east-1"))
    bedrock_profile: str | None = field(default_factory=lambda: os.getenv("BMK_BEDROCK_PROFILE") or None)
    bedrock_auto_approve_min: float = field(default_factory=lambda: float(os.getenv("BMK_BEDROCK_AUTO_APPROVE_MIN", "0")))
    # Cloud sync (PLAN06): an S3 bucket (name or s3://bucket/prefix), or file:///folder. Unset = no sync.
    sync_bucket: str | None = field(default_factory=lambda: os.getenv("BMK_SYNC_BUCKET") or None)
    sync_profile: str | None = field(default_factory=lambda: os.getenv("BMK_SYNC_PROFILE") or None)
    sync_region: str | None = field(default_factory=lambda: os.getenv("BMK_SYNC_REGION") or None)
    # Let `bmk sync` categorise new bookmarks. Off: existing categories are synced, nothing is classified.
    sync_categorize: bool = field(default_factory=lambda: _env_bool("BMK_SYNC_CATEGORIZE", False))

    @property
    def sync_state_path(self) -> Path:
        """When the last snapshot was published, next to the database."""
        return self.db_path.parent / "sync_state.json"

    @property
    def token_path(self) -> Path:
        """API write token, kept next to the database (0600)."""
        return self.db_path.parent / "token"

    @property
    def categories_path(self) -> Path:
        """Your category list as JSON, kept next to the database (outside the repo) and rewritten on every change."""
        return Path(os.getenv("BMK_CATEGORIES_FILE", self.db_path.parent / "categories.json")).expanduser()


def get_config() -> Config:
    return Config()
