import os
from dataclasses import dataclass


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    v = os.getenv(name)
    return int(v) if v and v.strip() else default


@dataclass(frozen=True)
class Settings:
    database_url: str
    payswift_base_url: str
    gemini_api_key: str
    gemini_model: str
    gemini_timeout_s: float
    ops_api_key: str
    autopay_enabled: bool
    autopay_max_amount: int
    dispute_window_days: int
    data_dir: str
    log_level: str
    # PaySwift client pacing (learned by probing the sandbox, see README)
    payswift_min_interval_s: float
    payswift_block_cooldown_s: float
    payswift_request_timeout_s: float
    payswift_max_attempts: int


def load_settings() -> Settings:
    return Settings(
        database_url=os.getenv("DATABASE_URL", "postgresql://qd:qd@localhost:5432/qd"),
        payswift_base_url=os.getenv("PAYSWIFT_BASE_URL", "http://localhost:8081").rstrip("/"),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite",
        gemini_timeout_s=float(os.getenv("GEMINI_TIMEOUT_S", "4")),
        ops_api_key=os.getenv("OPS_API_KEY", "").strip(),
        autopay_enabled=_bool("AUTOPAY_ENABLED", True),
        autopay_max_amount=_int("AUTOPAY_MAX_AMOUNT", 200),
        dispute_window_days=_int("DISPUTE_WINDOW_DAYS", 7),
        data_dir=os.getenv("DATA_DIR", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        payswift_min_interval_s=float(os.getenv("PAYSWIFT_MIN_INTERVAL_S", "0.5")),
        payswift_block_cooldown_s=float(os.getenv("PAYSWIFT_BLOCK_COOLDOWN_S", "60")),
        payswift_request_timeout_s=float(os.getenv("PAYSWIFT_REQUEST_TIMEOUT_S", "15")),
        payswift_max_attempts=_int("PAYSWIFT_MAX_ATTEMPTS", 15),
    )


settings = load_settings()
