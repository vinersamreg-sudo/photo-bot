"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Mapping, Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv

from app.commerce import RECEIPT_ITEM_NAME
from app.payment_methods import parse_payment_methods


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SUPPORTED_OPENAI_IMAGE_MODELS = frozenset(
    {"gpt-image-2", "gpt-image-2.5-sunburst-2026-09-08"}
)


@dataclass(frozen=True)
class Settings:
    """Runtime settings and resolved application paths."""

    openai_api_key: str
    openai_image_model: str
    app_env: str
    base_dir: Path
    image_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_image_model: str = "gemini-3-pro-image"
    nanobanana_image_model: str = "gemini-3-pro-image"
    image_direct_prompt_enabled: bool = True
    image_edit_quality: str = "high"
    image_edit_size: str = "auto"
    image_edit_input_fidelity: str = "auto"
    image_edit_output_format: str = "png"
    openai_max_retries: int = 2
    openai_conversation_memory_enabled: bool = False
    openai_responses_image_enabled: bool = False
    openai_conversation_retention_enabled: bool = False
    openai_responses_model: str = "gpt-5.4-mini"
    openai_context_retention_days: int = 30
    openai_context_delete_on_gallery_delete: bool = True
    openai_context_delete_on_user_delete: bool = True
    openai_context_max_idle_days: int = 14
    openai_context_max_depth: int = 8
    openai_image_requests_enabled: bool = True
    openai_balance_usd: Optional[float] = None
    openai_balance_confirmed_at: str = ""
    openai_balance_warning_usd: float = 5.0
    openai_balance_critical_usd: float = 1.0
    openai_balance_max_age_hours: int = 72
    demo_max_successful_generations: int = 2
    demo_session_ttl_minutes: int = 60
    demo_watermark_text: str = "ОБРАЗЕЦ"
    demo_max_dimension: int = 1024
    demo_output_format: str = "JPEG"
    demo_jpeg_quality: int = 82
    demo_min_request_interval_seconds: int = 15
    demo_max_attempts_per_hour: int = 10
    demo_max_concurrent_per_user: int = 1
    global_max_concurrent_generations: int = 2
    demo_daily_cost_limit_rub: float = 1000.0
    demo_daily_generation_limit: int = 100
    demo_estimated_cost_rub_per_generation: float = 10.0
    max_source_file_size_mb: int = 15
    max_prompt_length: int = 1500
    generation_timeout_seconds: int = 300
    unlock_original_price_rub: int = 49
    continuation_pack_price_rub: int = 49
    payments_enabled: bool = False
    payment_provider: str = "disabled"
    payment_currency: str = "RUB"
    payment_order_ttl_minutes: int = 30
    payment_webhook_listener_enabled: bool = False
    payment_webhook_enabled: bool = False
    payment_webhook_host: str = "127.0.0.1"
    payment_webhook_port: int = 8091
    payment_webhook_path: str = "/payments/robokassa/result"
    payment_refunds_enabled: bool = False
    robokassa_mode: str = "sandbox"
    robokassa_production_approved: bool = False
    robokassa_commission_percent: float = 0.0
    robokassa_merchant_login: str = ""
    robokassa_password1: str = ""
    robokassa_password2: str = ""
    robokassa_password3: str = ""
    robokassa_hash_algorithm: str = "sha256"
    robokassa_payment_methods: tuple[str, ...] = ()
    video_enabled: bool = False
    video_provider_enabled: bool = False
    video_allowed_user_ids: tuple[str, ...] = ()
    video_public_access: bool = False
    video_gemini_api_key: str = field(default="", repr=False)
    video_gateway_approved: bool = False
    pd_consent_policy_sha256: str = ""
    pd_photo_rollout: bool = False
    video_daily_budget_cents: int | None = 0
    robokassa_sandbox_duplicate_probe: bool = False
    robokassa_sandbox_order_baseline: int = 0
    robokassa_payment_url: str = "https://auth.robokassa.ru/Merchant/Index.aspx"
    robokassa_refund_url: str = "https://services.robokassa.ru/RefundService/Refund/Create"
    robokassa_refund_status_url: str = "https://services.robokassa.ru/RefundService/Refund/GetState"
    payment_result_url: str = ""
    payment_success_url: str = ""
    payment_fail_url: str = ""
    payment_receipt_tax: str = "none"
    payment_receipt_item_name: str = RECEIPT_ITEM_NAME
    demo_retention_days: int = 30
    paid_retention_days: int = 180
    trash_retention_days: int = 30
    result_retention_enabled: bool = False
    max_bot_token: str = ""
    max_bot_url: str = "https://max.ru/se13572368_bot"
    max_api_base_url: str = "https://platform-api2.max.ru"
    max_ca_bundle: str = "ops/certs/russian_trusted_root_ca_pem.crt"
    max_transport_mode: str = "disabled"
    max_webhook_secret: str = field(default="", repr=False)
    max_webhook_port: int = 8092
    ai_gateway_url: str = ""
    ai_gateway_ca: str = ""
    ai_gateway_cert: str = ""
    ai_gateway_key: str = field(default="", repr=False)
    ai_gateway_production_approved: bool = False
    max_poll_timeout_seconds: int = 20
    max_poll_retry_seconds: int = 5
    max_poll_idle_seconds: int = 1
    max_poll_max_stale_seconds: int = 90
    max_poll_observe_only: bool = True
    max_public_access_enabled: bool = False
    max_single_screen_ui_enabled: bool = True
    referral_v2_enabled: bool = False
    referral_promo_grants_enabled: bool = True
    max_owner_user_ids: tuple[str, ...] = ()
    max_pilot_user_ids: tuple[str, ...] = ()
    pilot_user_limit: int = 0
    max_media_host_suffixes: tuple[str, ...] = (".max.ru", ".oneme.ru", ".okcdn.ru")
    processing_mode_router_enabled: bool = False
    real_background_composite_enabled: bool = False
    allow_ai_background_fallback: bool = False
    background_asset_catalog: str = "assets/backgrounds/catalog.json"
    segmentation_backend: str = "disabled"
    segmentation_model: str = "u2net_human_seg"
    segmentation_model_dir: str = "data/models/rembg"
    segmentation_model_sha256: str = ""
    segmentation_timeout_seconds: int = 120
    local_ai_finishing_enabled: bool = False
    backup_dir: str = "data/backups"
    backup_retention_days: int = 14
    backup_max_age_hours: int = 30
    cleanup_temp_retention_hours: int = 24
    cleanup_orphan_grace_hours: int = 24
    disk_min_free_mb: int = 2048

    @property
    def data_dir(self) -> Path:
        return self.base_dir / "data"

    @property
    def logs_dir(self) -> Path:
        return self.base_dir / "logs"

    @property
    def temp_dir(self) -> Path:
        return self.base_dir / "temp"

    @property
    def log_file(self) -> Path:
        return self.logs_dir / "app.log"

    @property
    def database_path(self) -> Path:
        return self.data_dir / "photo_bot.sqlite3"

    @property
    def users_dir(self) -> Path:
        return self.data_dir / "users"

    @property
    def max_poll_lock_path(self) -> Path:
        return self.data_dir / "max-polling.lock"

    @property
    def max_ca_bundle_path(self) -> Path:
        path = Path(self.max_ca_bundle).expanduser()
        return path if path.is_absolute() else self.base_dir / path

    @property
    def background_asset_catalog_path(self) -> Path:
        path = Path(self.background_asset_catalog).expanduser()
        return path if path.is_absolute() else self.base_dir / path

    @property
    def segmentation_model_dir_path(self) -> Path:
        path = Path(self.segmentation_model_dir).expanduser()
        return path if path.is_absolute() else self.base_dir / path

    @property
    def backup_dir_path(self) -> Path:
        path = Path(self.backup_dir).expanduser()
        return path if path.is_absolute() else self.base_dir / path

    @property
    def max_allowed_user_ids(self) -> tuple[str, ...]:
        """Owner plus the explicitly enabled prefix of the pilot allowlist."""

        pilot = self.max_pilot_user_ids[: self.pilot_user_limit]
        return tuple(dict.fromkeys((*self.max_owner_user_ids, *pilot)))


def _positive_int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, "").strip()
    value = int(raw) if raw else default
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _continuation_pack_price(values: Mapping[str, str]) -> int:
    value = _positive_int(values, "CONTINUATION_PACK_PRICE_RUB", 49)
    if value != 49:
        raise ValueError("CONTINUATION_PACK_PRICE_RUB is fixed at 49")
    return value


def _positive_float(values: Mapping[str, str], name: str, default: float) -> float:
    raw = values.get(name, "").strip()
    value = float(raw) if raw else default
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _nonnegative_int(values: Mapping[str, str], name: str, default: int) -> int:
    raw = values.get(name, "").strip()
    value = int(raw) if raw else default
    if value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _nonnegative_float(values: Mapping[str, str], name: str, default: float) -> float:
    raw = values.get(name, "").strip()
    value = float(raw) if raw else default
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _optional_nonnegative_float(
    values: Mapping[str, str], name: str
) -> Optional[float]:
    raw = values.get(name, "").strip()
    if not raw:
        return None
    value = float(raw)
    if value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _boolean(values: Mapping[str, str], name: str, default: bool) -> bool:
    raw = values.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def load_settings(
    env_file: Optional[Path] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Settings:
    """Load settings from an optional .env file and the process environment."""

    if environ is None:
        load_dotenv(dotenv_path=env_file or PROJECT_ROOT / ".env", override=False)
        values: Mapping[str, str] = os.environ
    else:
        values = environ

    base_dir_value = values.get("BASE_DIR", "").strip()
    base_dir = Path(base_dir_value).expanduser() if base_dir_value else PROJECT_ROOT

    output_format = values.get("DEMO_OUTPUT_FORMAT", "JPEG").strip().upper() or "JPEG"
    if output_format not in {"JPEG", "WEBP"}:
        raise ValueError("DEMO_OUTPUT_FORMAT must be JPEG or WEBP")

    image_edit_quality = values.get("IMAGE_EDIT_QUALITY", "high").strip().lower() or "high"
    if image_edit_quality not in {"low", "medium", "high", "auto"}:
        raise ValueError("IMAGE_EDIT_QUALITY must be low, medium, high or auto")
    image_edit_size = values.get("IMAGE_EDIT_SIZE", "auto").strip().lower() or "auto"
    if image_edit_size != "auto" and not re.fullmatch(r"[1-9]\d{2,3}x[1-9]\d{2,3}", image_edit_size):
        raise ValueError("IMAGE_EDIT_SIZE must be auto or WIDTHxHEIGHT")
    image_edit_input_fidelity = (
        values.get("IMAGE_EDIT_INPUT_FIDELITY", "auto").strip().lower() or "auto"
    )
    if image_edit_input_fidelity not in {"auto", "low", "high"}:
        raise ValueError("IMAGE_EDIT_INPUT_FIDELITY must be auto, low or high")
    image_edit_output_format = (
        values.get("IMAGE_EDIT_OUTPUT_FORMAT", "png").strip().lower() or "png"
    )
    if image_edit_output_format not in {"png", "jpeg", "webp"}:
        raise ValueError("IMAGE_EDIT_OUTPUT_FORMAT must be png, jpeg or webp")

    max_transport_mode = values.get("MAX_TRANSPORT_MODE", "disabled").strip().lower() or "disabled"
    if max_transport_mode not in {"disabled", "polling", "webhook"}:
        raise ValueError("MAX_TRANSPORT_MODE must be disabled, polling or webhook")
    media_suffixes = tuple(
        part.strip().lower()
        for part in values.get(
            "MAX_MEDIA_HOST_SUFFIXES", ".max.ru,.oneme.ru,.okcdn.ru"
        ).split(",")
        if part.strip()
    )
    if not media_suffixes:
        raise ValueError("MAX_MEDIA_HOST_SUFFIXES must not be empty")
    segmentation_backend = (
        values.get("SEGMENTATION_BACKEND", "disabled").strip().lower() or "disabled"
    )
    if segmentation_backend not in {"disabled", "rembg"}:
        raise ValueError("SEGMENTATION_BACKEND must be disabled or rembg")
    segmentation_model_sha256 = values.get("SEGMENTATION_MODEL_SHA256", "").strip().lower()
    if segmentation_model_sha256 and (
        len(segmentation_model_sha256) != 64
        or any(char not in "0123456789abcdef" for char in segmentation_model_sha256)
    ):
        raise ValueError("SEGMENTATION_MODEL_SHA256 must be a SHA-256 hex digest")
    if segmentation_backend == "rembg" and not segmentation_model_sha256:
        raise ValueError("SEGMENTATION_MODEL_SHA256 is required for rembg")
    owner_user_ids = tuple(
        dict.fromkeys(
            part.strip()
            for part in values.get("MAX_OWNER_USER_IDS", "").split(",")
            if part.strip()
        )
    )
    pilot_user_ids = tuple(
        dict.fromkeys(
            part.strip()
            for part in values.get("MAX_PILOT_USER_IDS", "").split(",")
            if part.strip()
        )
    )
    pilot_user_limit = _nonnegative_int(values, "PILOT_USER_LIMIT", 0)
    if pilot_user_limit not in {0, 5, 10, 20}:
        raise ValueError("PILOT_USER_LIMIT must be 0, 5, 10 or 20")
    if set(owner_user_ids) & set(pilot_user_ids):
        raise ValueError("MAX pilot allowlist must not contain an owner")
    if len(pilot_user_ids) < pilot_user_limit:
        raise ValueError("MAX pilot allowlist is shorter than PILOT_USER_LIMIT")
    openai_balance_usd = _optional_nonnegative_float(values, "OPENAI_BALANCE_USD")
    openai_balance_confirmed_at = values.get(
        "OPENAI_BALANCE_CONFIRMED_AT", ""
    ).strip()
    if openai_balance_confirmed_at:
        try:
            datetime.fromisoformat(openai_balance_confirmed_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                "OPENAI_BALANCE_CONFIRMED_AT must be an ISO-8601 timestamp"
            ) from exc
    openai_balance_warning_usd = _nonnegative_float(
        values, "OPENAI_BALANCE_WARNING_USD", 5.0
    )
    openai_balance_critical_usd = _nonnegative_float(
        values, "OPENAI_BALANCE_CRITICAL_USD", 1.0
    )
    if openai_balance_critical_usd > openai_balance_warning_usd:
        raise ValueError(
            "OPENAI_BALANCE_CRITICAL_USD must not exceed OPENAI_BALANCE_WARNING_USD"
        )
    app_env = values.get("APP_ENV", "production").strip() or "production"
    image_provider = values.get("IMAGE_PROVIDER", "gemini").strip().lower() or "gemini"
    if image_provider not in {"openai", "gemini", "nanobanana"}:
        raise ValueError("IMAGE_PROVIDER must be openai, gemini or nanobanana")
    image_model = values.get("OPENAI_IMAGE_MODEL", "").strip()
    if (
        app_env == "production"
        and image_provider == "openai"
        and image_model
        and image_model not in SUPPORTED_OPENAI_IMAGE_MODELS
    ):
        raise ValueError("Ravuna production requires a supported OPENAI_IMAGE_MODEL")
    payment_provider = values.get("PAYMENT_PROVIDER", "disabled").strip().lower() or "disabled"
    if payment_provider not in {"disabled", "robokassa"}:
        raise ValueError("PAYMENT_PROVIDER must be disabled or robokassa")
    payment_currency = values.get("PAYMENT_CURRENCY", "RUB").strip().upper() or "RUB"
    if payment_currency != "RUB":
        raise ValueError("Ravuna payments currently support only RUB")
    robokassa_mode = values.get("ROBOKASSA_MODE", "sandbox").strip().lower() or "sandbox"
    if robokassa_mode not in {"sandbox", "production"}:
        raise ValueError("ROBOKASSA_MODE must be sandbox or production")
    robokassa_hash_algorithm = (
        values.get("ROBOKASSA_HASH_ALGORITHM", "sha256").strip().lower() or "sha256"
    )
    if robokassa_hash_algorithm != "sha256":
        raise ValueError("ROBOKASSA_HASH_ALGORITHM must be sha256")
    robokassa_commission_percent = _nonnegative_float(
        values, "ROBOKASSA_COMMISSION_PERCENT", 0.0
    )
    if robokassa_commission_percent > 100:
        raise ValueError("ROBOKASSA_COMMISSION_PERCENT must be at most 100")
    payment_webhook_path = (
        values.get("PAYMENT_WEBHOOK_PATH", "/payments/robokassa/result").strip()
        or "/payments/robokassa/result"
    )
    if not payment_webhook_path.startswith("/") or "?" in payment_webhook_path:
        raise ValueError("PAYMENT_WEBHOOK_PATH must be an absolute path without a query")
    payment_webhook_port = _positive_int(values, "PAYMENT_WEBHOOK_PORT", 8091)
    if payment_webhook_port > 65535:
        raise ValueError("PAYMENT_WEBHOOK_PORT must be at most 65535")
    payments_enabled = _boolean(values, "PAYMENTS_ENABLED", False)
    webhook_listener_enabled = _boolean(
        values, "PAYMENT_WEBHOOK_LISTENER_ENABLED", False
    )
    webhook_enabled = _boolean(values, "PAYMENT_WEBHOOK_ENABLED", False)
    refunds_enabled = _boolean(values, "PAYMENT_REFUNDS_ENABLED", False)
    production_approved = _boolean(values, "ROBOKASSA_PRODUCTION_APPROVED", False)
    sandbox_duplicate_probe = _boolean(
        values, "ROBOKASSA_SANDBOX_DUPLICATE_PROBE", False
    )
    sandbox_order_baseline = _nonnegative_int(
        values, "ROBOKASSA_SANDBOX_ORDER_BASELINE", 0
    )
    if payments_enabled and payment_provider != "robokassa":
        raise ValueError("Enabled payments require PAYMENT_PROVIDER=robokassa")
    if robokassa_mode == "production" and payments_enabled and not production_approved:
        raise ValueError("Production Robokassa requires explicit ROBOKASSA_PRODUCTION_APPROVED=true")
    if sandbox_duplicate_probe and robokassa_mode != "sandbox":
        raise ValueError(
            "ROBOKASSA_SANDBOX_DUPLICATE_PROBE is allowed only in sandbox mode"
        )
    if sandbox_duplicate_probe and not webhook_enabled:
        raise ValueError(
            "ROBOKASSA_SANDBOX_DUPLICATE_PROBE requires PAYMENT_WEBHOOK_ENABLED=true"
        )
    if refunds_enabled and not payments_enabled:
        raise ValueError("Refunds cannot be enabled while payments are disabled")
    if webhook_enabled and not webhook_listener_enabled:
        raise ValueError(
            "PAYMENT_WEBHOOK_ENABLED requires PAYMENT_WEBHOOK_LISTENER_ENABLED=true"
        )
    if webhook_enabled and not payments_enabled:
        raise ValueError("PAYMENT_WEBHOOK_ENABLED requires PAYMENTS_ENABLED=true")
    receipt_item_name = values.get(
        "PAYMENT_RECEIPT_ITEM_NAME", RECEIPT_ITEM_NAME
    ).strip() or RECEIPT_ITEM_NAME
    if receipt_item_name != RECEIPT_ITEM_NAME:
        raise ValueError(
            "PAYMENT_RECEIPT_ITEM_NAME must match the permanent Ravuna package"
        )
    receipt_tax = values.get("PAYMENT_RECEIPT_TAX", "none").strip() or "none"
    allowed_taxes = {
        "none", "vat0", "vat5", "vat7", "vat10", "vat20", "vat22",
        "vat105", "vat107", "vat110", "vat120", "vat122",
    }
    if receipt_tax not in allowed_taxes:
        raise ValueError("PAYMENT_RECEIPT_TAX is not supported by Robokassa")
    if payments_enabled:
        required = {
            "ROBOKASSA_MERCHANT_LOGIN": values.get("ROBOKASSA_MERCHANT_LOGIN", "").strip(),
            "ROBOKASSA_PASSWORD1": values.get("ROBOKASSA_PASSWORD1", "").strip(),
            "ROBOKASSA_PASSWORD2": values.get("ROBOKASSA_PASSWORD2", "").strip(),
            "PAYMENT_RESULT_URL": values.get("PAYMENT_RESULT_URL", "").strip(),
        }
        missing = sorted(name for name, value in required.items() if not value)
        if missing:
            raise ValueError("Enabled payments are missing: " + ", ".join(missing))
        if not webhook_enabled:
            raise ValueError("Enabled payments require PAYMENT_WEBHOOK_ENABLED=true")
        if not required["PAYMENT_RESULT_URL"].startswith("https://"):
            raise ValueError("PAYMENT_RESULT_URL must use HTTPS")
        payment_provider_url = values.get(
            "ROBOKASSA_PAYMENT_URL",
            "https://auth.robokassa.ru/Merchant/Index.aspx",
        ).strip()
        parsed_payment_url = urlsplit(payment_provider_url)
        if parsed_payment_url.scheme != "https" or parsed_payment_url.hostname != "auth.robokassa.ru":
            raise ValueError("ROBOKASSA_PAYMENT_URL must use auth.robokassa.ru over HTTPS")
        if app_env == "production" and (
            values.get("PAYMENT_WEBHOOK_HOST", "127.0.0.1").strip()
            not in {"127.0.0.1", "::1", "localhost"}
        ):
            raise ValueError("Production payment webhook must bind to loopback")
    if app_env == "production" and webhook_listener_enabled and (
        values.get("PAYMENT_WEBHOOK_HOST", "127.0.0.1").strip()
        not in {"127.0.0.1", "::1", "localhost"}
    ):
        raise ValueError("Production payment webhook listener must bind to loopback")
    success_url = values.get("PAYMENT_SUCCESS_URL", "").strip()
    fail_url = values.get("PAYMENT_FAIL_URL", "").strip()
    if bool(success_url) != bool(fail_url):
        raise ValueError("PAYMENT_SUCCESS_URL and PAYMENT_FAIL_URL must be configured together")
    if any(url and not url.startswith("https://") for url in (success_url, fail_url)):
        raise ValueError("Payment return URLs must use HTTPS")
    for name, url in (
        ("PAYMENT_SUCCESS_URL", success_url),
        ("PAYMENT_FAIL_URL", fail_url),
    ):
        if url and urlsplit(url).query:
            raise ValueError(f"{name} must not contain query parameters")
    if refunds_enabled and not values.get("ROBOKASSA_PASSWORD3", "").strip():
        raise ValueError("Enabled refunds require ROBOKASSA_PASSWORD3")
    if refunds_enabled:
        for name, default in (
            ("ROBOKASSA_REFUND_URL", "https://services.robokassa.ru/RefundService/Refund/Create"),
            ("ROBOKASSA_REFUND_STATUS_URL", "https://services.robokassa.ru/RefundService/Refund/GetState"),
        ):
            parsed = urlsplit(values.get(name, default).strip())
            if parsed.scheme != "https" or parsed.hostname != "services.robokassa.ru":
                raise ValueError(f"{name} must use services.robokassa.ru over HTTPS")

    return Settings(
        video_enabled=_boolean(values, "RAVUNA_VIDEO_ENABLED", False),
        video_provider_enabled=_boolean(values, "RAVUNA_VIDEO_PROVIDER_ENABLED", False),
        video_allowed_user_ids=tuple(dict.fromkeys(
            item.strip() for item in values.get("RAVUNA_VIDEO_ALLOWED_USER_IDS", "").split(",") if item.strip())),
        video_public_access=_boolean(values, "RAVUNA_VIDEO_PUBLIC_ACCESS", False),
        video_gemini_api_key=values.get("RAVUNA_VIDEO_GEMINI_API_KEY", "").strip(),
        video_gateway_approved=_boolean(values, "RAVUNA_VIDEO_GATEWAY_APPROVED", False),
        pd_consent_policy_sha256=values.get("RAVUNA_PDN_POLICY_SHA256", "").strip(),
        pd_photo_rollout=_boolean(values, "RAVUNA_PDN_PHOTO_ROLLOUT", False),
        video_daily_budget_cents=(
            None if values.get("RAVUNA_VIDEO_DAILY_BUDGET_CENTS", "").strip().lower() == "unlimited"
            else max(0, int(values.get("RAVUNA_VIDEO_DAILY_BUDGET_CENTS", "").strip() or "0"))
        ),
        openai_api_key=values.get("OPENAI_API_KEY", "").strip(),
        openai_image_model=image_model,
        app_env=app_env,
        base_dir=base_dir.resolve(),
        image_provider=image_provider,
        gemini_api_key=values.get("GEMINI_API_KEY", "").strip(),
        gemini_image_model=(
            values.get("GEMINI_IMAGE_MODEL", "gemini-3-pro-image").strip()
            or "gemini-3-pro-image"
        ),
        nanobanana_image_model=(
            values.get("NANOBANANA_IMAGE_MODEL", "gemini-3-pro-image").strip()
            or "gemini-3-pro-image"
        ),
        image_direct_prompt_enabled=(
            _boolean(values, "IMAGE_DIRECT_PROMPT_ENABLED", True)
            if "IMAGE_DIRECT_PROMPT_ENABLED" in values
            else _boolean(values, "OPENAI_DIRECT_PROMPT_ENABLED", True)
        ),
        image_edit_quality=image_edit_quality,
        image_edit_size=image_edit_size,
        image_edit_input_fidelity=image_edit_input_fidelity,
        image_edit_output_format=image_edit_output_format,
        openai_max_retries=_nonnegative_int(values, "OPENAI_MAX_RETRIES", 2),
        openai_conversation_memory_enabled=_boolean(
            values, "OPENAI_CONVERSATION_MEMORY_ENABLED", False
        ),
        openai_responses_image_enabled=_boolean(
            values, "OPENAI_RESPONSES_IMAGE_ENABLED", False
        ),
        openai_conversation_retention_enabled=_boolean(
            values, "OPENAI_CONVERSATION_RETENTION_ENABLED", False
        ),
        openai_responses_model=(
            values.get("OPENAI_RESPONSES_MODEL", "gpt-5.4-mini").strip()
            or "gpt-5.4-mini"
        ),
        openai_context_retention_days=_positive_int(
            values, "OPENAI_CONTEXT_RETENTION_DAYS", 30
        ),
        openai_context_delete_on_gallery_delete=_boolean(
            values, "OPENAI_CONTEXT_DELETE_ON_GALLERY_DELETE", True
        ),
        openai_context_delete_on_user_delete=_boolean(
            values, "OPENAI_CONTEXT_DELETE_ON_USER_DELETE", True
        ),
        openai_context_max_idle_days=_positive_int(
            values, "OPENAI_CONTEXT_MAX_IDLE_DAYS", 14
        ),
        openai_context_max_depth=_positive_int(
            values, "OPENAI_CONTEXT_MAX_DEPTH", 8
        ),
        openai_image_requests_enabled=_boolean(
            values, "OPENAI_IMAGE_REQUESTS_ENABLED", True
        ),
        openai_balance_usd=openai_balance_usd,
        openai_balance_confirmed_at=openai_balance_confirmed_at,
        openai_balance_warning_usd=openai_balance_warning_usd,
        openai_balance_critical_usd=openai_balance_critical_usd,
        openai_balance_max_age_hours=_positive_int(
            values, "OPENAI_BALANCE_MAX_AGE_HOURS", 72
        ),
        demo_max_successful_generations=_positive_int(values, "DEMO_MAX_SUCCESSFUL_GENERATIONS", 2),
        demo_session_ttl_minutes=_positive_int(values, "DEMO_SESSION_TTL_MINUTES", 60),
        demo_watermark_text=values.get("DEMO_WATERMARK_TEXT", "ОБРАЗЕЦ").strip() or "ОБРАЗЕЦ",
        demo_max_dimension=_positive_int(values, "DEMO_MAX_DIMENSION", 1024),
        demo_output_format=output_format,
        demo_jpeg_quality=_positive_int(values, "DEMO_JPEG_QUALITY", 82),
        demo_min_request_interval_seconds=_positive_int(values, "DEMO_MIN_REQUEST_INTERVAL_SECONDS", 15),
        demo_max_attempts_per_hour=_positive_int(values, "DEMO_MAX_ATTEMPTS_PER_HOUR", 10),
        demo_max_concurrent_per_user=_positive_int(values, "DEMO_MAX_CONCURRENT_PER_USER", 1),
        global_max_concurrent_generations=_positive_int(values, "GLOBAL_MAX_CONCURRENT_GENERATIONS", 2),
        demo_daily_cost_limit_rub=_positive_float(values, "DEMO_DAILY_COST_LIMIT_RUB", 1000.0),
        demo_daily_generation_limit=_positive_int(values, "DEMO_DAILY_GENERATION_LIMIT", 100),
        demo_estimated_cost_rub_per_generation=_positive_float(values, "DEMO_ESTIMATED_COST_RUB_PER_GENERATION", 10.0),
        max_source_file_size_mb=_positive_int(values, "MAX_SOURCE_FILE_SIZE_MB", 15),
        max_prompt_length=_positive_int(values, "MAX_PROMPT_LENGTH", 1500),
        generation_timeout_seconds=_positive_int(values, "GENERATION_TIMEOUT_SECONDS", 300),
        unlock_original_price_rub=_positive_int(values, "UNLOCK_ORIGINAL_PRICE_RUB", 49),
        continuation_pack_price_rub=_continuation_pack_price(values),
        payments_enabled=payments_enabled,
        payment_provider=payment_provider,
        payment_currency=payment_currency,
        payment_order_ttl_minutes=_positive_int(values, "PAYMENT_ORDER_TTL_MINUTES", 30),
        payment_webhook_listener_enabled=webhook_listener_enabled,
        payment_webhook_enabled=webhook_enabled,
        payment_webhook_host=(
            values.get("PAYMENT_WEBHOOK_HOST", "127.0.0.1").strip() or "127.0.0.1"
        ),
        payment_webhook_port=payment_webhook_port,
        payment_webhook_path=payment_webhook_path,
        payment_refunds_enabled=refunds_enabled,
        robokassa_mode=robokassa_mode,
        robokassa_production_approved=production_approved,
        robokassa_commission_percent=robokassa_commission_percent,
        robokassa_merchant_login=values.get("ROBOKASSA_MERCHANT_LOGIN", "").strip(),
        robokassa_password1=values.get("ROBOKASSA_PASSWORD1", "").strip(),
        robokassa_password2=values.get("ROBOKASSA_PASSWORD2", "").strip(),
        robokassa_password3=values.get("ROBOKASSA_PASSWORD3", "").strip(),
        robokassa_hash_algorithm=robokassa_hash_algorithm,
        robokassa_payment_methods=parse_payment_methods(values.get("ROBOKASSA_PAYMENT_METHODS", "")),
        robokassa_sandbox_duplicate_probe=sandbox_duplicate_probe,
        robokassa_sandbox_order_baseline=sandbox_order_baseline,
        robokassa_payment_url=(
            values.get("ROBOKASSA_PAYMENT_URL", "https://auth.robokassa.ru/Merchant/Index.aspx").strip()
            or "https://auth.robokassa.ru/Merchant/Index.aspx"
        ),
        robokassa_refund_url=(
            values.get("ROBOKASSA_REFUND_URL", "https://services.robokassa.ru/RefundService/Refund/Create").strip()
            or "https://services.robokassa.ru/RefundService/Refund/Create"
        ),
        robokassa_refund_status_url=(
            values.get("ROBOKASSA_REFUND_STATUS_URL", "https://services.robokassa.ru/RefundService/Refund/GetState").strip()
            or "https://services.robokassa.ru/RefundService/Refund/GetState"
        ),
        payment_result_url=values.get("PAYMENT_RESULT_URL", "").strip(),
        payment_success_url=success_url,
        payment_fail_url=fail_url,
        payment_receipt_tax=receipt_tax,
        payment_receipt_item_name=receipt_item_name,
        demo_retention_days=_positive_int(values, "DEMO_RETENTION_DAYS", 30),
        paid_retention_days=_positive_int(values, "PAID_RETENTION_DAYS", 180),
        trash_retention_days=_positive_int(values, "TRASH_RETENTION_DAYS", 30),
        result_retention_enabled=_boolean(values, "RESULT_RETENTION_ENABLED", False),
        max_bot_token=values.get("MAX_BOT_TOKEN", "").strip(),
        max_bot_url=(
            values.get("MAX_BOT_URL", "https://max.ru/se13572368_bot").strip()
            or "https://max.ru/se13572368_bot"
        ),
        max_api_base_url=values.get(
            "MAX_API_BASE_URL", "https://platform-api2.max.ru"
        ).strip().rstrip("/"),
        max_ca_bundle=values.get(
            "MAX_CA_BUNDLE", "ops/certs/russian_trusted_root_ca_pem.crt"
        ).strip(),
        max_transport_mode=max_transport_mode,
        max_webhook_secret=values.get("MAX_WEBHOOK_SECRET", ""),
        max_webhook_port=_positive_int(values, "MAX_WEBHOOK_PORT", 8092),
        ai_gateway_url=values.get("AI_GATEWAY_URL", "").strip(),
        ai_gateway_ca=values.get("AI_GATEWAY_CA", "").strip(),
        ai_gateway_cert=values.get("AI_GATEWAY_CERT", "").strip(),
        ai_gateway_key=values.get("AI_GATEWAY_KEY", "").strip(),
        ai_gateway_production_approved=_boolean(values, "AI_GATEWAY_PRODUCTION_APPROVED", False),
        max_poll_timeout_seconds=_positive_int(values, "MAX_POLL_TIMEOUT_SECONDS", 20),
        max_poll_retry_seconds=_positive_int(values, "MAX_POLL_RETRY_SECONDS", 5),
        max_poll_idle_seconds=_positive_int(values, "MAX_POLL_IDLE_SECONDS", 1),
        max_poll_max_stale_seconds=_positive_int(values, "MAX_POLL_MAX_STALE_SECONDS", 90),
        max_poll_observe_only=_boolean(values, "MAX_POLL_OBSERVE_ONLY", True),
        max_public_access_enabled=_boolean(
            values, "MAX_PUBLIC_ACCESS_ENABLED", False
        ),
        max_single_screen_ui_enabled=_boolean(
            values, "MAX_SINGLE_SCREEN_UI_ENABLED", True
        ),
        referral_v2_enabled=_boolean(values, "REFERRAL_V2_ENABLED", False),
        referral_promo_grants_enabled=_boolean(values, "REFERRAL_PROMO_GRANTS_ENABLED", True),
        max_owner_user_ids=owner_user_ids,
        max_pilot_user_ids=pilot_user_ids,
        pilot_user_limit=pilot_user_limit,
        max_media_host_suffixes=media_suffixes,
        processing_mode_router_enabled=_boolean(
            values, "PROCESSING_MODE_ROUTER_ENABLED", False
        ),
        real_background_composite_enabled=_boolean(
            values, "REAL_BACKGROUND_COMPOSITE_ENABLED", False
        ),
        allow_ai_background_fallback=_boolean(
            values, "ALLOW_AI_BACKGROUND_FALLBACK", False
        ),
        background_asset_catalog=values.get(
            "BACKGROUND_ASSET_CATALOG", "assets/backgrounds/catalog.json"
        ).strip() or "assets/backgrounds/catalog.json",
        segmentation_backend=segmentation_backend,
        segmentation_model=values.get(
            "SEGMENTATION_MODEL", "u2net_human_seg"
        ).strip() or "u2net_human_seg",
        segmentation_model_dir=values.get(
            "SEGMENTATION_MODEL_DIR", "data/models/rembg"
        ).strip() or "data/models/rembg",
        segmentation_model_sha256=segmentation_model_sha256,
        segmentation_timeout_seconds=_positive_int(
            values, "SEGMENTATION_TIMEOUT_SECONDS", 120
        ),
        local_ai_finishing_enabled=_boolean(
            values, "LOCAL_AI_FINISHING_ENABLED", False
        ),
        backup_dir=values.get("BACKUP_DIR", "data/backups").strip() or "data/backups",
        backup_retention_days=_positive_int(values, "BACKUP_RETENTION_DAYS", 14),
        backup_max_age_hours=_positive_int(values, "BACKUP_MAX_AGE_HOURS", 30),
        cleanup_temp_retention_hours=_positive_int(
            values, "CLEANUP_TEMP_RETENTION_HOURS", 24
        ),
        cleanup_orphan_grace_hours=_positive_int(
            values, "CLEANUP_ORPHAN_GRACE_HOURS", 24
        ),
        disk_min_free_mb=_positive_int(values, "DISK_MIN_FREE_MB", 2048),
    )
