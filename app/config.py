"""Application configuration"""

from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import SecretStr, field_validator
from urllib.parse import urlsplit


class Settings(BaseSettings):
    """Application settings"""
    
    # App info
    app_name: str = "Basketball Shooting Form Analyzer"
    app_version: str = "2.0.0"
    debug: bool = True
    app_url: str = ""  # Public URL for payment callbacks (e.g., https://your-domain.com)
    
    # Canonical public origin; preview hosts are automatically noindex.
    seo_site_url: str = "https://formrefine.ai"
    seo_indexable: bool = True
    engine_auth_origin: str = ""
    engine_admin_member_id: str = ""
    engine_admin_password: SecretStr = SecretStr("")
    # Keep the deployed staging environment working through the config transition.
    staging_engine_auth: bool = False

    @field_validator("engine_auth_origin")
    @classmethod
    def validate_engine_auth_origin(cls, value):
        if not value:
            return ""
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or
                parsed.netloc != parsed.hostname or parsed.path not in ("", "/") or
                parsed.query or parsed.fragment):
            raise ValueError("ENGINE_AUTH_ORIGIN must be a bare HTTPS origin")
        return "https://" + parsed.hostname

    @property
    def engine_session_origin(self):
        if self.engine_auth_origin:
            return self.engine_auth_origin
        return "https://staging.formrefine.ai" if self.staging_engine_auth else ""

    @property
    def password_admin_enabled(self) -> bool:
        return bool(self.engine_session_origin and len(self.engine_admin_password.get_secret_value()) >= 32)

    @field_validator("seo_site_url")
    @classmethod
    def validate_seo_site_url(cls, value):
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ("", "/")):
            raise ValueError("SEO_SITE_URL must be an http(s) origin without credentials, path, query or fragment")
        return value.rstrip("/")

    # Paths
    base_dir: Path = Path(__file__).resolve().parent.parent
    upload_dir: Path = base_dir / "uploads"
    results_dir: Path = base_dir / "results"
    static_dir: Path = base_dir / "static"
    templates_dir: Path = base_dir / "templates"
    
    # Pilot feedback: requires persistent disk when deployed.
    feedback_dir: Path = base_dir / "data" / "feedback"

    trial_db_path: Path = base_dir / "data" / "trials.sqlite3"
    trial_daily_limit: int = 100
    trial_ip_hourly_limit: int = 10

    # Upload limits
    max_video_size_mb: int = 20
    max_video_duration_seconds: int = 10
    allowed_video_extensions: set = {".mp4", ".mov", ".avi", ".webm"}
    
    # Analysis settings
    target_fps: int = 30  # Target FPS for analysis
    min_detection_confidence: float = 0.5
    min_tracking_confidence: float = 0.5

    # Supabase Configuration
    supabase_url: str = ""  # e.g., "https://xxxxx.supabase.co"
    supabase_anon_key: str = ""  # Public key for frontend
    supabase_service_key: str = ""  # Service role key for backend (higher privileges)

    # Model Configuration
    # If empty, uses the fixed-version default URL in pose_detector.py (heavy /1/, NOT latest)
    # To override, set this to a specific model URL. Do NOT use "latest" tag URLs.
    pose_model_url: str = ""  # e.g., "https://your-supabase.supabase.co/storage/v1/object/public/models/pose_landmarker.task"

    # Admin Configuration
    local_admin_password: str = "myjob123"  # 管理员密码，生产环境务必通过环境变量设置强密码
    jwt_secret: str = "change-me-in-production"  # JWT 签名密钥，生产环境务必通过环境变量设置

    # CORS
    allowed_origins: str = ""  # 逗号分隔的允许域名，为空则允许所有（仅开发模式）

    # Creem Payment Configuration
    creem_api_key: str = ""           # creem_test_xxx or creem_xxx (live)
    creem_webhook_secret: str = ""    # Webhook signing secret from Creem dashboard
    engine_creem_billing: bool = False

    engine_waffo_billing: bool = False
    waffo_mode: str = ""
    waffo_merchant_id: str = ""
    waffo_store_id: str = ""
    waffo_private_key: SecretStr = SecretStr("")
    waffo_monthly_product_id: str = ""
    waffo_yearly_product_id: str = ""

    @property
    def waffo_mode_for_site(self) -> str:
        modes = {"https://formrefine.ai": "prod", "https://staging.formrefine.ai": "test"}
        expected = modes.get(self.engine_session_origin)
        return self.waffo_mode if self.waffo_mode == expected else ""

    @property
    def waffo_billing_enabled(self) -> bool:
        return self.engine_waffo_billing and bool(self.waffo_mode_for_site)

    @property
    def engine_billing_enabled(self) -> bool:
        return self.engine_creem_billing or self.waffo_billing_enabled

    # One-time product (legacy, kept for compatibility)
    creem_product_id: str = ""        # Product ID for single analysis ($1.49/credit)

    # Subscription products
    creem_monthly_product_id: str = ""  # Product ID for Early Adopter Monthly ($9.90/month)
    creem_yearly_product_id: str = ""   # Product ID for Early Adopter Yearly ($79.90/year)

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()

# Ensure directories exist
settings.upload_dir.mkdir(parents=True, exist_ok=True)
settings.results_dir.mkdir(parents=True, exist_ok=True)
settings.static_dir.mkdir(parents=True, exist_ok=True)
settings.templates_dir.mkdir(parents=True, exist_ok=True)
