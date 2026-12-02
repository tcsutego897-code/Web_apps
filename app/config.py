from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Akashic Record"
    environment: str = "development"
    session_secret_key: str = ""
    mfa_encryption_key: str = ""
    database_url: str = ""
    public_base_url: str = ""
    smtp_host: str = ""
    smtp_port: int = Field(default=587, gt=0, le=65535)
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from_email: str = ""
    smtp_starttls: bool = True
    max_upload_size_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_workbook_uncompressed_bytes: int = Field(
        default=50 * 1024 * 1024,
        gt=0,
    )
    max_import_rows: int = Field(default=50_000, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
