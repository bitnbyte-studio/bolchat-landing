import json

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    environment: str = "development" # "development" or "production"
    port: int = 8000
    log_level: str = "INFO"

    database_url: str
    qdrant_host: str = "localhost"
    qdrant_port: int = 6333
    qdrant_url: str | None = None
    qdrant_api_key: str | None = None
    gemini_api_key: str
    groq_api_key: str | None = None
    groq_model: str = "llama-3.3-70b-versatile"
    primary_llm_provider: str = "gemini" # "groq" or "gemini" to  change primary model
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dimensions: int = 384
    llm_model: str = "gemini-2.0-flash"
    cors_origins: list[str] = ["*"]
    cors_allow_credentials: bool = True
    max_upload_size_mb: int = 50
    chunk_size: int = 500
    chunk_overlap: int = 50
    rag_top_k: int = 5
    rag_score_threshold: float = 0.3
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_s3_bucket: str = ""
    aws_region: str = "ap-south-1"
    ingestion_queue_name: str = "document-ingestion"
    ingestion_job_timeout_seconds: int = 1800
    startup_fail_fast: bool = False
    startup_check_retries: int = 3
    startup_check_interval_seconds: float = 3.0
    startup_check_timeout_seconds: float = 10.0

    # JWT
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 10080
    refresh_token_expire_days: int = 7

    # Redis
    redis_url: str

    # Email
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "noreply@bolchat.tech"

    # App
    app_url: str = "http://localhost:3000"

    # Notifications
    # Read notifications are deleted after this many days; unread are kept.
    # Per-org cap: oldest notifications beyond this total are also pruned.
    notification_retention_days: int = 7
    notification_max_per_org: int = 200

    # Admin
    admin_secret: str
    superadmin_email: str
    superadmin_password: str

    @field_validator("cors_origins", mode="before")
    @classmethod
    def parse_cors_origins(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not value:
                return []
            if value.startswith("["):
                return json.loads(value)
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value


settings = Settings()
