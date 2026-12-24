"""Checks on the files people deploy with, and on the settings they produce."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from api.config import MIN_SECRET_LENGTH, Settings

ROOT = Path(__file__).resolve().parent.parent

SAFE = {
    "environment": "production",
    "admin_key": "a-generated-admin-key",
    "secret_key": "a-generated-secret-key",
    "supabase_jwt_secret": "a-real-jwt-secret-of-32-characters",
    "demo_mode": False,
    "stripe_secret_key": "",
    "stripe_webhook_secret": "",
}


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **{**SAFE, **overrides})


def _example_env() -> dict[str, str]:
    lines = (ROOT / ".env.example").read_text().splitlines()
    pairs = (ln.split("=", 1) for ln in lines if "=" in ln and not ln.startswith("#"))
    return {key: value for key, value in pairs}


def test_production_settings_load():
    assert _settings().environment == "production"


def test_demo_mode_is_rejected_outside_development():
    with pytest.raises(ValidationError, match="DEMO_MODE"):
        _settings(demo_mode=True)


def test_demo_mode_is_allowed_in_development():
    assert _settings(environment="development", demo_mode=True).demo_mode is True


PUBLISHED = {
    "admin_key": ["dev-admin-key", "change-me-in-production"],
    "secret_key": ["dev-secret-key", "change-me-in-production"],
    "supabase_jwt_secret": ["dev-jwt-secret", "your-jwt-secret"],
}


@pytest.mark.parametrize("name", PUBLISHED)
def test_published_blank_and_short_secrets_are_rejected(name):
    quoted = [f'"{PUBLISHED[name][1]}"', "'change-me-in-production'"]
    for value in [*PUBLISHED[name], *quoted, "", "  ", '""', "short"]:
        with pytest.raises(ValidationError, match=name):
            _settings(**{name: value})


def test_secret_length_limit():
    assert MIN_SECRET_LENGTH >= 16
    assert _settings(admin_key="k" * MIN_SECRET_LENGTH)
    with pytest.raises(ValidationError, match="admin_key"):
        _settings(admin_key="k" * (MIN_SECRET_LENGTH - 1))


@pytest.mark.parametrize("value", ["", "whsec_...", "'whsec_...'"])
def test_billing_needs_a_webhook_secret_outside_development(value):
    with pytest.raises(ValidationError, match="stripe_webhook_secret"):
        _settings(stripe_secret_key="sk_test_value", stripe_webhook_secret=value)


def test_unedited_example_env_does_not_start():
    example = {key.lower(): value for key, value in _example_env().items()}
    example["demo_mode"] = example["demo_mode"] == "true"
    assert example["environment"] == "production"
    with pytest.raises(ValidationError, match="admin_key, secret_key"):
        Settings(_env_file=None, **example)


def test_image_defaults_to_production():
    lines = (ROOT / "Dockerfile").read_text().splitlines()
    assert "ENV ENVIRONMENT=production" in lines


def test_render_blueprint_runs_in_production_without_demo_mode():
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    api = next(s for s in blueprint["services"] if s["type"] == "web")
    env = {item["key"]: item.get("value") for item in api["envVars"]}
    assert env["ENVIRONMENT"] == "production"
    assert str(env["DEMO_MODE"]).lower() == "false"


def test_render_database_and_redis_accept_no_outside_addresses():
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    redis = next(s for s in blueprint["services"] if s["type"] == "redis")
    assert [d.get("ipAllowList") for d in blueprint["databases"]] == [[]]
    assert redis["ipAllowList"] == []


def test_compose_ports_listen_on_this_machine_only():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    ports = [p for s in compose["services"].values() for p in s.get("ports", [])]
    assert len(ports) == 3
    assert [p for p in ports if not str(p).startswith("127.0.0.1:")] == []


def test_startup_error_does_not_print_setting_values():
    with pytest.raises(ValidationError) as error:
        _settings(admin_key="", stripe_webhook_secret="whsec_printed")
    assert "whsec_printed" not in str(error.value)
    assert "input_value" not in str(error.value)


def test_compose_waits_for_the_database_and_redis():
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    for name in ("db", "redis"):
        assert services[name].get("healthcheck", {}).get("test")
        assert services["api"]["depends_on"][name]["condition"] == "service_healthy"
    for line in (ROOT / "README.md").read_text().splitlines():
        if line.startswith("docker compose up") and "db redis" in line:
            assert "--wait" in line
