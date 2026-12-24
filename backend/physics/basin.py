"""Paddle geometry and limits from ``basin_config.json``, in radians and SI units.

Checks the schema and the ARCHITECTURE.md section 4.3 rules that the wave
synthesis depends on (1, 2, 3 and 5). The EtherCAT and control rules (4, 6, 7
and 8) belong to the supervisor's own config loader.
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from jsonschema import Draft202012Validator
from numpy.typing import NDArray

Array = NDArray[np.float64]

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "basin_config.json"


class ConfigError(ValueError):
    """The basin config is invalid."""


@dataclass(frozen=True, eq=False)
class Basin:
    """N paddles; every array has length N unless noted."""

    depth: float
    gravity: float
    knot_rate_hz: float
    paddle_id: NDArray[np.int64]
    position: Array  # (N, 2), x and y
    wall_normal: Array  # (N, 2)
    enabled: NDArray[np.bool_]  # a disabled paddle stays vertical with its drive off
    hinge_depth: Array
    max_angle: Array
    max_velocity: Array
    max_acceleration: Array
    neighbor_pairs: NDArray[np.int64]  # (P, 2), paddle indices
    max_neighbor_difference: Array  # (P,)
    max_pitch: float  # largest neighbour distance, or the width if there are none
    config_crc32: int

    @property
    def paddle_count(self) -> int:
        return len(self.paddle_id)

    @property
    def hinge_height(self) -> Array:
        """d, the hinge height above the tank floor."""
        return self.depth - self.hinge_depth


def load_basin(path: str | Path = DEFAULT_CONFIG_PATH) -> Basin:
    """Load a config file; the schema must sit beside it."""
    path = Path(path)
    raw = path.read_bytes()
    config = json.loads(raw)
    check_schema(config, path)
    return basin_from_config(config, zlib.crc32(raw))


def check_schema(config: dict[str, Any], path: Path) -> None:
    """Raise ConfigError unless ``config`` fits the schema beside ``path``."""
    schema = json.loads(path.with_name("basin_config.schema.json").read_text(encoding="utf-8"))
    errors = sorted(Draft202012Validator(schema).iter_errors(config), key=lambda e: list(e.path))
    if errors:
        where = "/".join(str(part) for part in errors[0].path) or "(root)"
        raise ConfigError(f"{path.name}: {where}: {errors[0].message}")


def basin_from_config(config: dict[str, Any], crc32: int = 0) -> Basin:
    """Build a Basin from a config that already satisfies the schema."""
    paddles = config["paddles"]
    count = len(paddles)
    if config["paddle_count"] != count:
        raise ConfigError(f"paddle_count is {config['paddle_count']} but paddles has {count}")
    if [p["id"] for p in paddles] != list(range(1, count + 1)):
        raise ConfigError("each paddle id must equal its array index plus 1")

    defaults = config["paddle_defaults"]

    def values(name: str) -> Array:
        return np.array(
            [p.get("overrides", {}).get(name, defaults[name]) for p in paddles], dtype=float
        )

    position = np.array([[p["x_m"], p["y_m"]] for p in paddles], dtype=float)
    normal = np.array([p["wall_normal"] for p in paddles], dtype=float)
    if np.any(np.abs(np.hypot(normal[:, 0], normal[:, 1]) - 1.0) > 1e-6):
        raise ConfigError("each wall_normal must have length 1")

    pairs = []
    for index, paddle in enumerate(paddles):
        neighbor = paddle["right_neighbor_id"]
        if neighbor is None:
            continue
        if not 1 <= neighbor <= count or neighbor == index + 1:
            raise ConfigError(f"paddle {index + 1}: right_neighbor_id {neighbor} is invalid")
        pairs.append((index, neighbor - 1))
    pair_array = np.array(pairs, dtype=np.int64).reshape(-1, 2)
    left, right = pair_array[:, 0], pair_array[:, 1]
    if len(np.unique(right)) != len(right):
        raise ConfigError("a paddle is the right neighbor of two others")

    depth = float(config["basin"]["still_water_depth_m"])
    hinge_depth = values("hinge_depth_m")
    if np.any(hinge_depth > depth):
        raise ConfigError("hinge_depth_m must not exceed still_water_depth_m")

    width = values("width_m")
    distance = np.hypot(*(position[left] - position[right]).T)
    if np.any(np.maximum(width[left], width[right]) > distance + 1e-9):
        raise ConfigError("width_m must not exceed the distance to a neighbor")

    enabled = np.array([p.get("overrides", {}).get("enabled", True) for p in paddles], dtype=bool)
    if not enabled.any():
        raise ConfigError("at least one paddle must be enabled")

    differential = np.deg2rad(values("neighbor_differential_limit_deg"))
    return Basin(
        depth=depth,
        gravity=float(config["basin"]["gravity_m_s2"]),
        knot_rate_hz=float(config["control"]["trajectory_knot_rate_hz"]),
        paddle_id=np.arange(1, count + 1, dtype=np.int64),
        position=position,
        wall_normal=normal,
        enabled=enabled,
        hinge_depth=hinge_depth,
        max_angle=np.deg2rad(values("max_angle_deg")),
        max_velocity=np.deg2rad(values("max_angular_velocity_deg_s")),
        max_acceleration=np.deg2rad(values("max_angular_acceleration_deg_s2")),
        neighbor_pairs=pair_array,
        max_neighbor_difference=np.minimum(differential[left], differential[right]),
        max_pitch=float(distance.max()) if len(distance) else float(width.max()),
        config_crc32=crc32,
    )
