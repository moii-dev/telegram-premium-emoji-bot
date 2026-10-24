from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    bot_token: SecretStr
    data_dir: Path = Path("data")
    max_file_mb: int = Field(10, ge=1, le=20)
    max_image_pixels: int = Field(24_000_000, ge=10_000, le=60_000_000)
    max_concurrent_jobs: int = Field(2, ge=1, le=8)
    max_pending_jobs: int = Field(12, ge=1, le=100)
    retention_days: int = Field(30, ge=1)
    rembg_model: str = "u2net"
    log_level: str = "INFO"
    custom_emoji_enabled: bool = True
    custom_emoji_set_name: str = ""
    colored_buttons: bool = True
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    media_timeout: int = Field(60, ge=5, le=300)
