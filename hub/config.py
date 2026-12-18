"""Settings from YAML files and environment variables."""

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

from .dataclass_rules import DataClass


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LocalModel(Strict):
    base_url: str
    load_hint: str
    max_output_tokens: PositiveInt = 4000


class Tier(Strict):
    models: list[str] = Field(min_length=1)
    thinking: bool
    max_tokens: PositiveInt


class Router(Strict):
    url: str
    mode: Literal["shadow", "active"] = "shadow"
    reasoning_threshold: float = Field(ge=0, le=1)
    pii_threshold: float = Field(ge=0, le=1)
    auto_wait_seconds: PositiveFloat
    external_wait_seconds: PositiveFloat
    max_chars: PositiveInt


class Provider(Strict):
    base_url: str
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_completion_tokens"


class ExternalModel(Strict):
    provider: str
    # Required on purpose: a model with no price is refused at startup.
    input_usd_per_million: PositiveFloat
    output_usd_per_million: PositiveFloat


class External(Strict):
    enabled: bool = False
    proxy_url: str
    monthly_cap_usd: float = Field(ge=0)
    max_output_tokens: PositiveInt
    providers: dict[str, Provider]
    models: dict[str, ExternalModel]


class App(Strict):
    name: str
    key_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    default_class: DataClass = DataClass.PII
    allowed_classes: frozenset[DataClass]
    external: bool = False

    @field_validator("default_class", mode="before")
    @classmethod
    def _one(cls, value):
        return DataClass.parse(value) if isinstance(value, str) else value

    @field_validator("allowed_classes", mode="before")
    @classmethod
    def _many(cls, value):
        return [DataClass.parse(v) if isinstance(v, str) else v for v in value]

    @model_validator(mode="after")
    def _default_allowed(self):
        if self.default_class not in self.allowed_classes:
            raise ValueError(f"app {self.name}: default_class must be in allowed_classes")
        return self


class Settings(Strict):
    local_models: dict[str, LocalModel]
    tiers: dict[Literal["hub-document", "hub-reasoning"], Tier]
    router: Router
    external: External
    apps: list[App] = []
    db_path: str = "hub.db"
    vllm_api_key: str = ""
    proxy_token: str = ""
    provider_keys_dir: str = "/secrets/providers"

    @model_validator(mode="after")
    def _references(self):
        if len(self.tiers) != 2:
            raise ValueError("both tiers must be defined")
        for name, tier in self.tiers.items():
            if unknown := set(tier.models) - set(self.local_models):
                raise ValueError(f"{name} uses unknown local models {sorted(unknown)}")
        for name, model in self.external.models.items():
            if model.provider not in self.external.providers:
                raise ValueError(f"{name} uses unknown provider {model.provider}")
        names = [*self.local_models, *self.tiers, *self.external.models, "auto"]
        if len(names) != len(set(names)):
            raise ValueError("model names must be unique across local, external and tiers")
        for field in ("name", "key_sha256"):
            values = [getattr(app, field) for app in self.apps]
            if len(values) != len(set(values)):
                raise ValueError(f"two apps share the same {field}")
        return self


def load_settings(env=None) -> Settings:
    env = os.environ if env is None else env
    data = yaml.safe_load(Path(env.get("HUB_CONFIG", "config/hub.yaml")).read_text(encoding="utf-8"))
    apps = Path(env.get("HUB_APPS", "config/apps.yaml"))
    if apps.exists():  # the external proxy runs without it
        data["apps"] = (yaml.safe_load(apps.read_text(encoding="utf-8")) or {}).get("apps", [])
    data["external"]["enabled"] = env.get("EXTERNAL_ENABLED", "false").strip().lower() == "true"
    return Settings(
        **data,
        db_path=env.get("HUB_DB", "hub.db"),
        vllm_api_key=env.get("VLLM_API_KEY", ""),
        proxy_token=env.get("PROXY_TOKEN", ""),
        provider_keys_dir=env.get("PROVIDER_KEYS_DIR", "/secrets/providers"),
    )
