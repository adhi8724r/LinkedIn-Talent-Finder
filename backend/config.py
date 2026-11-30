import os
from pydantic_settings import BaseSettings, SettingsConfigDict

DOTENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=DOTENV_PATH,
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False
    )

    secret_key: str = "default_secret_key"
    postgres_url: str = "postgresql://postgres:qwerty@localhost:5433/resume_db"
    qdrant_host: str = "http://localhost:6333"
    qdrant_api_key: str = ""
    qdrant_collection: str = "resume_vectors"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_dim: int = 384
    cors_origins: str = "*"
    api: str = ""
    groq_api_key: str = ""
    groq_search_api_key: str = ""
    groq_ingest_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"

    @property
    def model_name(self) -> str:
        return os.getenv("GROQ_MODEL", self.groq_model) or "openai/gpt-oss-120b"

    @property
    def search_api_key(self) -> str:
        return (
            self.groq_search_api_key
            or os.getenv("GROQ_SEARCH_API_KEY")
            or self.api
            or self.groq_api_key
            or os.getenv("GROQ_API_KEY", "")
        )

    @property
    def ingest_api_key(self) -> str:
        return (
            self.groq_ingest_api_key
            or os.getenv("GROQ_INGEST_API_KEY")
            or self.api
            or self.groq_api_key
            or os.getenv("GROQ_API_KEY", "")
        )

settings = Settings()
