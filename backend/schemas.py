"""Request bodies shared by the control and storage endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_MAX_DURATION_S = 1200.0


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ModeModel(Body):
    hs_m: float = Field(gt=0, le=20)
    tp_s: float = Field(ge=0.2, le=60)
    shape: float = Field(gt=0, le=50)


class SeaStateModel(Body):
    spectrum: Literal[
        "regular",
        "jonswap",
        "tma",
        "pierson_moskowitz",
        "ochi_hubble",
        "custom_spectrum",
        "custom_time_series",
    ]
    duration_s: float = Field(gt=0, le=_MAX_DURATION_S)
    hs_m: float | None = Field(default=None, gt=0, le=20)
    tp_s: float | None = Field(default=None, ge=0.2, le=60)
    direction_deg: float = Field(default=0.0, ge=-360, le=360)
    gamma: float = Field(default=3.3, ge=1, le=20)
    spreading_s: float | None = Field(default=None, gt=0, le=1000)
    correction: Literal["none", "schaffer_2nd_order"] = "none"
    seed: int = Field(default=0, ge=0, lt=2**63)
    swell: ModeModel | None = None
    wind_sea: ModeModel | None = None
    # Uploaded data only: the file from ``sea-state/datasets``, and a factor on its heights.
    dataset_id: str | None = Field(default=None, max_length=64)
    dataset_name: str | None = Field(default=None, max_length=120)
    wave_scale: float = Field(default=1.0, gt=0, le=10)
