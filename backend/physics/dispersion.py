"""Linear dispersion relation: omega^2 = g k tanh(k h).

SI units throughout. All functions accept scalars or arrays and broadcast.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import ArrayLike, NDArray

Array = NDArray[np.float64]

GRAVITY = 9.81

_GUO_EXPONENT = 2.4908


class DispersionConvergenceError(RuntimeError):
    """Newton-Raphson did not reach the requested tolerance."""


def wavenumber(
    omega: ArrayLike,
    depth: ArrayLike,
    gravity: float = GRAVITY,
    *,
    rtol: float = 1e-13,
    max_iterations: int = 20,
) -> Array:
    """Solve the dispersion relation for k (rad/m) by Newton-Raphson.

    Works on x = k h, where the problem becomes x tanh(x) = omega^2 h / g.
    Guo's (2002) explicit approximation, within 1 %, is the starting point, so
    a few iterations reach machine precision at any depth. omega = 0 gives 0.
    """
    omega_a, depth_a = np.broadcast_arrays(
        np.asarray(omega, dtype=float), np.asarray(depth, dtype=float)
    )
    if not np.all(np.isfinite(omega_a)) or np.any(omega_a < 0):
        raise ValueError("omega must be finite and non-negative")
    if not np.all(np.isfinite(depth_a)) or np.any(depth_a <= 0):
        raise ValueError("depth must be finite and positive")
    if not (np.isfinite(gravity) and gravity > 0):
        raise ValueError("gravity must be finite and positive")

    x = np.zeros(omega_a.shape)
    moving = omega_a > 0
    if np.any(moving):
        x[moving] = _solve_kh(
            omega_a[moving] * np.sqrt(depth_a[moving] / gravity), rtol, max_iterations
        )
    return np.asarray(x / depth_a)


def _solve_kh(nu: Array, rtol: float, max_iterations: int) -> Array:
    """Solve x tanh(x) = nu^2 for x > 0."""
    alpha = nu**2
    x = alpha / (-np.expm1(-(nu**_GUO_EXPONENT))) ** (1.0 / _GUO_EXPONENT)
    for _ in range(max_iterations):
        t = np.tanh(x)
        step = (x * t - alpha) / (t + x * (1.0 - t * t))
        x = x - step
        if np.all(np.abs(step) <= rtol * x):
            return np.asarray(x)
    raise DispersionConvergenceError(
        f"no convergence to rtol={rtol} in {max_iterations} iterations"
    )


def angular_frequency(k: ArrayLike, depth: ArrayLike, gravity: float = GRAVITY) -> Array:
    """omega (rad/s) for a given wavenumber."""
    k_a = np.asarray(k, dtype=float)
    return np.asarray(np.sqrt(gravity * k_a * np.tanh(k_a * np.asarray(depth, dtype=float))))
