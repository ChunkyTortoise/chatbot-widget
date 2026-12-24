"""Checks on the files people deploy with, and on the settings they produce."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from api.config import Settings

ROOT = Path(__file__).resolve().parent.parent

SAFE = {
    "environment": "production",
    "admin_key": "a-generated-admin-key",
    "secret_key": "a-generated-secret-key",
    "supabase_jwt_secret": "a-real-jwt-secret-of-32-characters",
    "demo_mode": False,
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


@pytest.mark.parametrize("name", ["admin_key", "secret_key", "supabase_jwt_secret"])
def test_example_values_are_rejected_outside_development(name):
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: _example_env()[name.upper()]})


@pytest.mark.parametrize("name", ["admin_key", "secret_key", "supabase_jwt_secret"])
@pytest.mark.parametrize("value", ["", "  "])
def test_blank_secrets_are_rejected_outside_development(name, value):
    with pytest.raises(ValidationError, match=name):
        _settings(**{name: value})


def test_render_blueprint_runs_in_production_without_demo_mode():
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    api = next(s for s in blueprint["services"] if s["type"] == "web")
    env = {item["key"]: item.get("value") for item in api["envVars"]}
    assert env["ENVIRONMENT"] == "production"
    assert str(env["DEMO_MODE"]).lower() == "false"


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
