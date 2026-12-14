from pathlib import Path
from typing import Optional
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


API_DIR = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = API_DIR.parents[1]


class Settings(BaseSettings):
    APP_NAME: str = "MedV Microservice"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    # LLM Configuration
    LLM_PROVIDER: str = "gemini"  # "gemini", "openai", or "mock"
    LLM_MODEL: str = "gemini-3.5-flash"
    LLM_API_KEY: Optional[str] = None
    LLM_BASE_URL: Optional[str] = None

    # Alternative standard environment variables
    OPENAI_API_KEY: Optional[str] = None
    GEMINI_API_KEY: Optional[str] = None

    # PostgreSQL Database Configuration
    POSTGRES_SERVER: str = "localhost"
    POSTGRES_PORT: int = 5432
    POSTGRES_USER: str = "medv_user"
    POSTGRES_PASSWORD: str = "medv_password"
    POSTGRES_DB: str = "medv_db"
    DATABASE_URL: Optional[str] = None

    # ParadeDB BM25 Sparse Retrieval Configuration
    PARADEDB_SERVER: str = "localhost"
    PARADEDB_PORT: int = 5433
    PARADEDB_USER: str = "postgres"
    PARADEDB_PASSWORD: str = "mygoodpassword"
    PARADEDB_DB: str = "paradedb"
    PARADEDB_DATABASE_URL: Optional[str] = None
    PARADEDB_BM25_INDEX_NAME: str = "document_chunks_bm25_idx"

    # Supabase S3 Storage Configuration
    SUPABASE_S3_ENDPOINT_URL: Optional[str] = None
    SUPABASE_S3_REGION: str = "us-east-1"
    SUPABASE_S3_ACCESS_KEY_ID: Optional[str] = None
    SUPABASE_S3_SECRET_ACCESS_KEY: Optional[str] = None
    SUPABASE_S3_BUCKET: str = "medv-documents"
    PDF_MAX_UPLOAD_BYTES: int = 10 * 1024 * 1024  # 10 MB

    # Celery / Redis Task Queue & Docling Ingestion Configuration
    CELERY_BROKER_URL: str = "redis://localhost:6379/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/0"
    CHUNK_MAX_TOKENS: int = 512
    DOCLING_TOKENIZER_MODEL: Optional[str] = None
    EMBEDDING_CONCURRENCY: int = Field(default=8, ge=1, le=64)
    EMBEDDING_BATCH_SIZE: int = Field(default=32, ge=1, le=256)
    EMBEDDING_REQUESTS_PER_MINUTE: int = Field(default=120, ge=1)

    model_config = SettingsConfigDict(
        env_file=(REPOSITORY_ROOT / ".env", API_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    def get_effective_api_key(self) -> Optional[str]:
        if self.LLM_API_KEY:
            return self.LLM_API_KEY
        if self.LLM_PROVIDER.lower() in ("gemini", "google"):
            return self.GEMINI_API_KEY or self.OPENAI_API_KEY
        return self.OPENAI_API_KEY or self.GEMINI_API_KEY

    def get_cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @staticmethod
    def _to_asyncpg_url(url: str) -> str:
        clean = url.strip()
        if clean.startswith("postgres://"):
            return clean.replace("postgres://", "postgresql+asyncpg://", 1)
        if clean.startswith("postgresql+psycopg://"):
            return clean.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)
        if clean.startswith("postgresql://"):
            return clean.replace("postgresql://", "postgresql+asyncpg://", 1)
        return clean

    def get_async_database_url(self) -> str:
        """Returns PostgreSQL URL formatted for asyncpg async engine."""
        if self.DATABASE_URL:
            return self._to_asyncpg_url(self.DATABASE_URL)
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

    def get_async_paradedb_url(self) -> str:
        """Returns ParadeDB URL formatted for asyncpg async engine."""
        if self.PARADEDB_DATABASE_URL:
            return self._to_asyncpg_url(self.PARADEDB_DATABASE_URL)
        return (
            f"postgresql+asyncpg://{self.PARADEDB_USER}:{self.PARADEDB_PASSWORD}"
            f"@{self.PARADEDB_SERVER}:{self.PARADEDB_PORT}/{self.PARADEDB_DB}"
        )

    def get_sync_database_url(self) -> str:
        """Returns PostgreSQL URL formatted for psycopg / alembic sync operations."""
        if self.DATABASE_URL:
            if self.DATABASE_URL.startswith("postgresql+asyncpg://"):
                return self.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
            return self.DATABASE_URL
        return (
            f"postgresql+psycopg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_SERVER}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )


settings = Settings()
