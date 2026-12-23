"""Hydrodynamic wave synthesis: dispersion, flap transfer function, spectra, paddle motion."""

from .basin import Basin, ConfigError, basin_from_config, load_basin
from .biesel import InteractionPairs, SecondOrderHooks
from .spectra import OchiHubbleMode
from .synthesizer import (
    LimitViolation,
    PaddleTrajectory,
    PreflightReport,
    SeaState,
    WaveSynthesizer,
)

__all__ = [
    "Basin",
    "ConfigError",
    "InteractionPairs",
    "LimitViolation",
    "OchiHubbleMode",
    "PaddleTrajectory",
    "PreflightReport",
    "SeaState",
    "SecondOrderHooks",
    "WaveSynthesizer",
    "basin_from_config",
    "load_basin",
]
