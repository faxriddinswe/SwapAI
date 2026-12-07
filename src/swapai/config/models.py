"""Config models (pydantic). Validated at the edges; core code receives typed objects."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from swapai.backends.base import PermissionLevel


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class RouterSettings(_Strict):
    """Router tuning. ``cooldown_seconds_if_no_reset`` is a placeholder (ADR-0004)."""

    cooldown_seconds_if_no_reset: float = Field(default=3600.0, gt=0)
    max_transient_retries: int = Field(default=2, ge=0, le=10)
    backoff_base_seconds: float = Field(default=1.0, gt=0)
    backoff_cap_seconds: float = Field(default=30.0, gt=0)
    failure_window_seconds: float = Field(default=3600.0, gt=0)

    @model_validator(mode="after")
    def _cap_not_below_base(self) -> RouterSettings:
        if self.backoff_cap_seconds < self.backoff_base_seconds:
            raise ValueError("backoff_cap_seconds must be >= backoff_base_seconds")
        return self


class BackendSettings(_Strict):
    """One config entry per provider (FR-60): no multi-account rotation."""

    enabled: bool = True
    priority: int = 100  # lower number = tried first
    permission: PermissionLevel | None = None  # None -> default for task type


class SwapAIConfig(_Strict):
    schema_version: Literal[1] = 1
    router: RouterSettings = Field(default_factory=RouterSettings)
    backends: dict[str, BackendSettings] = Field(default_factory=dict)
