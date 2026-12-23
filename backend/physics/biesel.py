"""Flap wavemaker theory: first-order Biesel transfer function, second-order hooks.

Geometry
--------
h  still water depth
d  hinge height above the tank floor (0 for a floor-hinged flap)
l  hinge depth below still water, l = h - d. This is ``hinge_depth_m`` in
   ``basin_config.json``, so d = still_water_depth_m - hinge_depth_m.

Conventions (the same as ARCHITECTURE.md section 4.1)
-----------------------------------------------------
x is positive into the water and so is the flap angle theta. X(t) is the flap
displacement at still water level. Its stroke S is peak to peak, and
S / 2 = l tan(theta_amplitude).

A wave eta = Re{A exp(i(omega t - k.r))} needs X = Re{-i A / c0 exp(...)}: the
surface at the wall is in phase with the flap velocity. c0 = H/S.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import numpy as np
from numpy.typing import ArrayLike, NDArray

from .dispersion import GRAVITY, wavenumber

Array = NDArray[np.float64]
ComplexArray = NDArray[np.complex128]


# --- First order -----------------------------------------------------------


def _check_geometry(depth: Array, hinge_height: Array) -> None:
    if np.any(~(depth > 0)):
        raise ValueError("depth must be positive")
    if np.any(~((hinge_height >= 0) & (hinge_height < depth))):
        raise ValueError("hinge height above the floor must satisfy 0 <= d < depth")


def height_to_stroke_ratio(k: ArrayLike, depth: ArrayLike, hinge_height: ArrayLike = 0.0) -> Array:
    """First-order far-field H/S for a flap hinged ``hinge_height`` above the floor.

        H/S = 4 sinh(kh) / (sinh(2kh) + 2kh)
              * [ sinh(kh) - (cosh(kh) - cosh(kd)) / (k l) ]

    The wall below the hinge is fixed. d = 0 gives the classic Biesel flap.
    Limits: k l / 2 in shallow water, 2 in deep water.

    Evaluated with every hyperbolic term scaled by exp(-kh), so it neither
    overflows for short waves nor loses precision for long ones.
    """
    k_a, h, d = (np.asarray(v, dtype=float) for v in (k, depth, hinge_height))
    _check_geometry(h, d)
    if np.any(~(k_a > 0)):
        raise ValueError("wavenumber must be positive")
    kh = k_a * h
    half_kl = 0.5 * k_a * (h - d)
    half_sum = 0.5 * k_a * (h + d)

    sinh_kh = -0.5 * np.expm1(-2.0 * kh)
    # (cosh kh - cosh kd) / (k l) = sinh(k(h+d)/2) * sinh(kl/2) / (kl/2)
    lever = 0.25 * np.expm1(-2.0 * half_sum) * np.expm1(-2.0 * half_kl) / half_kl
    denominator = -0.5 * np.expm1(-4.0 * kh) + 2.0 * kh * np.exp(-2.0 * kh)
    return np.asarray(4.0 * sinh_kh * (sinh_kh - lever) / denominator)


def stroke_from_angle(angle: ArrayLike, hinge_depth: ArrayLike) -> Array:
    """Peak-to-peak stroke at still water for an angle amplitude (rad)."""
    return np.asarray(2.0 * np.asarray(hinge_depth, dtype=float) * np.tan(angle))


def angle_from_stroke(stroke: ArrayLike, hinge_depth: ArrayLike) -> Array:
    """Angle amplitude (rad) for a peak-to-peak stroke at still water."""
    return np.asarray(
        np.arctan(np.asarray(stroke, dtype=float) / (2.0 * np.asarray(hinge_depth, dtype=float)))
    )


def angle_for_wave_height(
    height: ArrayLike,
    omega: ArrayLike,
    depth: ArrayLike,
    hinge_height: ArrayLike = 0.0,
    gravity: float = GRAVITY,
) -> Array:
    """Flap angle amplitude (rad) that makes a regular, normally incident wave."""
    k = wavenumber(omega, depth, gravity)
    ratio = height_to_stroke_ratio(k, depth, hinge_height)
    hinge_depth = np.asarray(depth, dtype=float) - np.asarray(hinge_height, dtype=float)
    return angle_from_stroke(np.asarray(height, dtype=float) / ratio, hinge_depth)


# --- Second-order hooks (Schaffer 1996) ------------------------------------


@dataclass(frozen=True)
class InteractionPairs:
    """First-order component pairs passed to a second-order transfer hook.

    ``kind`` is "sub" for omega_n - omega_m and "super" for omega_n + omega_m,
    with omega_n >= omega_m. Directions are relative to the wall normal (rad).
    """

    kind: Literal["sub", "super"]
    omega_n: Array
    omega_m: Array
    k_n: Array
    k_m: Array
    beta_n: Array
    beta_m: Array
    depth: float
    hinge_height: float
    gravity: float


TransferHook = Callable[[InteractionPairs], ArrayLike]
"""Returns Schaffer's F+ or F- (1/m, real or complex) for each pair."""


@dataclass(frozen=True)
class SecondOrderHooks:
    """Where a Schaffer second-order solution plugs in.

    This module supplies the pairing, phases and summation. It does NOT supply
    F+ and F-: those must be given here and validated separately. Either may be
    None to leave that band uncorrected, but not both.
    """

    sub: TransferHook | None = None
    super: TransferHook | None = None

    def __post_init__(self) -> None:
        if self.sub is None and self.super is None:
            raise ValueError("at least one of the sub and super hooks is required")


def second_order_displacement(
    hooks: SecondOrderHooks,
    *,
    omega: Array,
    k: Array,
    beta: Array,
    amplitude_at_paddle: ComplexArray,
    depth: float,
    hinge_height: float,
    gravity: float = GRAVITY,
) -> tuple[Array, ComplexArray]:
    """Second-order displacement at still water, as (omega (M,), X2 (M, paddles)).

    ``amplitude_at_paddle`` is A_n exp(-i k_n.r_p), shape (components, paddles).
    Following Schaffer, with delta = 1/2 when n = m and 1 otherwise:

        X2 = Re{ -i delta F+ A_n A_m       exp(i (omega_n + omega_m) t) }
           + Re{ -i delta F- A_n conj(A_m) exp(i (omega_n - omega_m) t) }

    The zero-frequency n = m difference term is a constant flap offset, not a
    wave, and is left out. Pairs that share a frequency are merged.
    """
    order = np.argsort(omega)
    omega, k, beta = omega[order], k[order], beta[order]
    a = amplitude_at_paddle[order]
    # m <= n everywhere, so omega_n - omega_m >= 0.
    m_all, n_all = np.triu_indices(len(omega))

    omegas: list[Array] = []
    blocks: list[ComplexArray] = []
    bands: tuple[tuple[Literal["sub", "super"], TransferHook | None], ...] = (
        ("sub", hooks.sub),
        ("super", hooks.super),
    )
    for kind, hook in bands:
        if hook is None:
            continue
        keep = omega[n_all] > omega[m_all] if kind == "sub" else np.ones(len(n_all), dtype=bool)
        n, m = n_all[keep], m_all[keep]
        if len(n) == 0:
            continue
        pairs = InteractionPairs(
            kind, omega[n], omega[m], k[n], k[m], beta[n], beta[m], depth, hinge_height, gravity
        )
        transfer = np.asarray(hook(pairs), dtype=complex)
        if transfer.shape != n.shape or not np.all(np.isfinite(transfer)):
            raise ValueError(f"{kind} hook must return one finite value per pair")
        weight = -1j * np.where(n == m, 0.5, 1.0) * transfer

        pair_omega = omega[n] - omega[m] if kind == "sub" else omega[n] + omega[m]
        # Frequencies on a common grid differ only by rounding, so merge them.
        resolution = 1e-9 * omega[-1]
        _, first, bins = np.unique(
            np.round(pair_omega / resolution), return_index=True, return_inverse=True
        )
        total = np.zeros((len(first), a.shape[1]), dtype=complex)
        for m_value in range(len(omega)):
            rows = _rows_of(m, m_value)
            other = np.conj(a[m_value]) if kind == "sub" else a[m_value]
            np.add.at(total, bins[rows], weight[rows, None] * a[n[rows]] * other)
        omegas.append(pair_omega[first])
        blocks.append(total)

    if not blocks:
        return np.zeros(0), np.zeros((0, a.shape[1]), dtype=complex)
    return np.concatenate(omegas), np.concatenate(blocks)


def _rows_of(sorted_values: NDArray[np.intp], value: int) -> slice:
    """Rows equal to ``value`` in an ascending array."""
    start, stop = np.searchsorted(sorted_values, [value, value + 1])
    return slice(int(start), int(stop))
