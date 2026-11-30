import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import URL

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent


def _database_uri() -> str:
    if os.getenv("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    if os.getenv("DB_HOST"):
        return URL.create(
            "postgresql+psycopg",
            username=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD"),
            host=os.environ["DB_HOST"],
            port=int(os.getenv("DB_PORT", "5432")),
            database=os.getenv("DB_NAME", "viscan"),
            query={"sslmode": os.getenv("DB_SSLMODE", "prefer")},
        ).render_as_string(hide_password=False)
    return f"sqlite:///{os.getenv('SQLITE_PATH', BASE_DIR / 'instance' / 'viscan.db')}"


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY", "dev-change-me")
    SQLALCHEMY_DATABASE_URI = _database_uri()
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
    UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", BASE_DIR / "instance" / "uploads"))
    MAX_CONTENT_LENGTH = 10 * 1024 * 1024

    # S3-compatible blob storage (MinIO). When S3_ENDPOINT is set, images are
    # stored in the bucket instead of UPLOAD_DIR (which is then only a fallback).
    S3_ENDPOINT = os.getenv("S3_ENDPOINT", "").strip()
    S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "")
    S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "")
    S3_BUCKET_NAME = os.getenv("S3_BUCKET_NAME", "via-images")
    S3_REGION = os.getenv("S3_REGION", "us-east-1")
    S3_FORCE_PATH_STYLE = os.getenv("S3_FORCE_PATH_STYLE", "true").lower() in ("1", "true", "yes")
    S3_PREFIX = os.getenv("S3_PREFIX", "interpreter/")

    # Local vision model. `auto` uses the weights in LOCAL_MODEL_DIR when they
    # exist, and the colour heuristic otherwise. A LoRA adapter in
    # LOCAL_ADAPTER_DIR is applied on top of the base weights when present.
    LOCAL_MODEL_ID = os.getenv("LOCAL_MODEL_ID", "HuggingFaceTB/SmolVLM-256M-Instruct")
    LOCAL_MODEL_DIR = os.getenv("LOCAL_MODEL_DIR", str(BASE_DIR / "models" / "base"))
    LOCAL_ADAPTER_DIR = os.getenv("LOCAL_ADAPTER_DIR", str(BASE_DIR / "models" / "viscan-via-adapter"))
    LOCAL_MAX_NEW_TOKENS = int(os.getenv("LOCAL_MAX_NEW_TOKENS", "700"))
    # A model server on any GPU runtime (Colab, Kaggle, a VM). The app only stores the URL.
    REMOTE_MODEL_URL = os.getenv("REMOTE_MODEL_URL", os.getenv("COLAB_MODEL_URL", "")).strip()
    REMOTE_MODEL_TOKEN = os.getenv("REMOTE_MODEL_TOKEN", os.getenv("COLAB_TOKEN", "")).strip()
    REMOTE_MODEL_TIMEOUT_SECONDS = int(os.getenv(
        "REMOTE_MODEL_TIMEOUT_SECONDS", os.getenv("COLAB_TIMEOUT_SECONDS", "300"),
    ))
    INTERPRETER_MODE = os.getenv("INTERPRETER_MODE", "auto")
    # Hosted vision API. The screening flow only sees the VIA JSON.
    VISION_API_KEY = os.getenv("VISION_API_KEY", os.getenv("OPENAI_API_KEY", "")).strip()
    VISION_MODEL = os.getenv("VISION_MODEL", "gpt-4o").strip() or "gpt-4o"
    VISION_API_URL = os.getenv(
        "VISION_API_URL", "https://api.openai.com/v1/chat/completions",
    ).strip()
    VISION_API_TIMEOUT_SECONDS = int(os.getenv("VISION_API_TIMEOUT_SECONDS", "90"))
    # Hosted-image speed knobs. Lower max side + detail=low cut OpenAI vision latency.
    VISION_IMAGE_MAX_SIDE = int(os.getenv("VISION_IMAGE_MAX_SIDE", "1024"))
    VISION_IMAGE_DETAIL = os.getenv("VISION_IMAGE_DETAIL", "").strip().lower()
    VISION_MAX_TOKENS = int(os.getenv("VISION_MAX_TOKENS", "2000"))
    VISION_REASONING_EFFORT = os.getenv("VISION_REASONING_EFFORT", "").strip().lower()
    FEWSHOT_EXAMPLES = int(os.getenv("FEWSHOT_EXAMPLES", "2"))
    # Extra model servers that read the same image at the same time as the selected interpreter.
    PANEL_URLS = os.getenv("PANEL_URLS", "")
    PANEL_TIMEOUT_SECONDS = int(os.getenv("PANEL_TIMEOUT_SECONDS", "90"))
    REVIEW_CONFIDENCE_THRESHOLD = float(os.getenv("REVIEW_CONFIDENCE_THRESHOLD", "0.75"))

    API_KEY = os.getenv("VISCAN_API_KEY", "")

    DEFAULT_LATITUDE = float(os.getenv("DEFAULT_LATITUDE", "-1.9441"))
    DEFAULT_LONGITUDE = float(os.getenv("DEFAULT_LONGITUDE", "30.0619"))
    OVERPASS_URLS = os.getenv(
        "OVERPASS_URLS",
        "https://overpass-api.de/api/interpreter,https://overpass.kumi.systems/api/interpreter",
    ).split(",")
    SEED_DEMO_PARTNERS = os.getenv("SEED_DEMO_PARTNERS", "1") == "1"

    ANAM_API_KEY = os.getenv("ANAM_API_KEY", "")
    ANAM_BASE_URL = os.getenv("ANAM_BASE_URL", "https://api.anam.ai/v1")
    ANAM_PERSONA_ID = os.getenv("ANAM_PERSONA_ID", "34584421-e431-4c3e-b7c5-eece5793a7dc")
    # GPT 4.1 Mini: reliable client-tool calling. The persona's default (GPT OSS 120B) leaks tool calls as text.
    ANAM_LLM_ID = os.getenv("ANAM_LLM_ID", "0934d97d-0c3a-4f33-91b0-5e136a0ef466")
    ANAM_COACH_NAME = os.getenv("ANAM_COACH_NAME", "Kezia")
    ANAM_COACH_AVATAR_ID = os.getenv("ANAM_COACH_AVATAR_ID", "54f78dd3-bd52-4077-899d-322fcb56d4cd")
    ANAM_COACH_AVATAR_MODEL = os.getenv("ANAM_COACH_AVATAR_MODEL", "cara-4")
    ANAM_COACH_VOICE_ID = os.getenv("ANAM_COACH_VOICE_ID", "b138c2a2-ba66-4887-95d5-1a57093fc92d")
    ANAM_MAX_SESSION_SECONDS = int(os.getenv("ANAM_MAX_SESSION_SECONDS", "900"))

    # ai-avatar service: after a clinician confirms a reading, the approved
    # result is sent there to render the patient/clinician video report.
    # Empty = feature disabled. In Docker: http://ai-avatar:9090
    AVATAR_API_URL = os.getenv("AVATAR_API_URL", "").rstrip("/")
    AVATAR_TIMEOUT_SECONDS = int(os.getenv("AVATAR_TIMEOUT_SECONDS", "60"))
