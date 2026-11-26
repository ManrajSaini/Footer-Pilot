import pytest
from pydantic import ValidationError

from app.config import Settings

PRODUCTION_OK = {
    "env": "production",
    "google_mode": "real",
    "dev_login": False,
    "storage_backend": "r2",
    "secret_key": "a-real-secret",
    "app_base_url": "https://app.example.com",
    "google_oauth_client_id": "id.apps.googleusercontent.com",
    "google_oauth_client_secret": "secret",
    "google_service_account_json": "e30=",
    "google_dwd_client_id": "123",
    "r2_account_id": "a" * 32,
    "r2_access_key_id": "key",
    "r2_secret_access_key": "secret",
    "r2_bucket": "bucket",
    "r2_public_base_url": "https://assets.example.com",
    "billing_mode": "real",
    "razorpay_key_id": "rzp_live_key",
    "razorpay_key_secret": "secret",
    "razorpay_webhook_secret": "hook-secret",
    "razorpay_plan_id": "plan_monthly",
}


def make(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def test_production_accepts_safe_configuration():
    assert make(**PRODUCTION_OK).is_production


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"google_mode": "fake"}, "GOOGLE_MODE"),
        ({"dev_login": True}, "DEV_LOGIN"),
        ({"storage_backend": "local"}, "STORAGE_BACKEND"),
        ({"google_oauth_client_id": ""}, "GOOGLE_OAUTH_CLIENT_ID"),
        ({"google_oauth_client_secret": ""}, "GOOGLE_OAUTH_CLIENT_ID"),
        ({"google_service_account_json": ""}, "GOOGLE_SERVICE_ACCOUNT_JSON"),
        ({"google_dwd_client_id": ""}, "GOOGLE_DWD_CLIENT_ID"),
        ({"r2_account_id": ""}, "R2_ACCOUNT_ID"),
        ({"r2_secret_access_key": ""}, "R2_SECRET_ACCESS_KEY"),
        ({"r2_public_base_url": ""}, "R2_PUBLIC_BASE_URL"),
        ({"billing_mode": "fake"}, "BILLING_MODE"),
        ({"razorpay_key_id": ""}, "RAZORPAY_KEY_ID"),
        ({"razorpay_key_secret": ""}, "RAZORPAY_KEY_SECRET"),
        ({"razorpay_webhook_secret": ""}, "RAZORPAY_WEBHOOK_SECRET"),
        ({"razorpay_plan_id": ""}, "RAZORPAY_PLAN_ID"),
        ({"free_plan_max_employees": 0}, "FREE_PLAN_MAX_EMPLOYEES"),
    ],
)
def test_production_rejects_development_switches(override, expected):
    with pytest.raises(ValidationError, match=expected):
        make(**{**PRODUCTION_OK, **override})


def test_production_rejects_default_secret_key(monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    config = {k: v for k, v in PRODUCTION_OK.items() if k != "secret_key"}
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        make(**config)


def test_development_allows_fake_mode():
    settings = make(
        env="dev", google_mode="fake", dev_login=True, storage_backend="local", billing_mode="fake"
    )
    assert not settings.is_production


def test_real_billing_needs_its_settings_in_development_too():
    with pytest.raises(ValidationError, match="RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET"):
        make(billing_mode="real")


@pytest.mark.parametrize(
    "url",
    [
        "postgres://u:p@host:5432/db",
        "postgresql://u:p@host:5432/db",
        "postgresql+psycopg://u:p@host:5432/db",
    ],
)
def test_database_url_forms(url):
    settings = make(database_url=url)
    assert settings.database_dsn == "postgresql://u:p@host:5432/db"
    assert settings.sqlalchemy_url == "postgresql+psycopg://u:p@host:5432/db"


def test_public_urls_fall_back_to_app_base_url():
    settings = make(app_base_url="https://app.example.com/", tracking_base_url="https://t.co/")
    assert settings.app_base_url == "https://app.example.com"
    assert settings.marketing_base_url == "https://app.example.com"
    assert settings.asset_base_url == "https://app.example.com"
    assert settings.tracking_base_url == "https://t.co"
