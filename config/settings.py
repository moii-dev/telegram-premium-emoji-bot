from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    bot_token: SecretStr
    data_dir: Path = Path("data")
    max_file_mb: int = Field(10, ge=1, le=20)
    max_image_pixels: int = Field(24_000_000, ge=10_000, le=60_000_000)
    max_concurrent_jobs: int = Field(2, ge=1, le=8)
    max_pending_jobs: int = Field(12, ge=1, le=100)
    retention_days: int = Field(30, ge=1)
    image_cache_ttl_seconds: int = Field(86400, ge=1)
    image_cache_max_mb: int = Field(128, ge=1)
    task_max_age_seconds: int = Field(86400, ge=1)
    rembg_model: str = "u2net"
    log_level: str = "INFO"
    custom_emoji_enabled: bool = True
    custom_emoji_set_name: str = ""
    colored_buttons: bool = True
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    media_timeout: int = Field(60, ge=5, le=300)
    max_heavy_tasks: int = Field(1, ge=1, le=2)
    max_light_tasks: int = Field(2, ge=1, le=4)
    max_queue_size: int = Field(100, ge=1, le=10000)
    max_user_pending_tasks: int = Field(20, ge=1, le=100)
    pack_edit_concurrency: int = Field(1, ge=1)
    pack_edit_timeout: float = Field(7200, gt=0)
    photo_concurrency: int = Field(2, ge=1)
    mosaic_concurrency: int = Field(1, ge=1, le=2)
    mosaic_timeout: float = Field(1800, gt=0)
    gif_concurrency: int = Field(1, ge=1)
    video_concurrency: int = Field(1, ge=1)
    sticker_pack_concurrency: int = Field(1, ge=1)
    background_removal_concurrency: int = Field(1, ge=1)
    photo_timeout: float = Field(30, gt=0)
    gif_timeout: float = Field(90, gt=0)
    video_timeout: float = Field(180, gt=0)
    background_removal_timeout: float = Field(180, gt=0)
    sticker_pack_timeout: float = Field(7200, gt=0)
    sticker_item_timeout: float = Field(180, gt=0)
    queue_retry_limit: int = Field(3, ge=0, le=10)
    queue_backoff: float = Field(2, gt=0)
    queue_aging_seconds: float = Field(60, gt=0)
    queue_poll_seconds: float = Field(1, gt=0)
    queue_progress_seconds: float = Field(3, ge=2)
    min_available_ram_mb: int = Field(512, ge=0)
    min_free_disk_mb: int = Field(1024, ge=0)
    ffmpeg_threads: int = Field(1, ge=1, le=2)
    admin_ids: list[int] = Field(default_factory=list)
