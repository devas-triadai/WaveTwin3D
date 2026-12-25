"""Wave spectra and directional spreading.

Spectra are one-sided variance densities S(omega) in m^2 s/rad, with
m0 = integral of S d(omega) = Hs^2 / 16. A regular wave is a single component,
not a density; see ``regular_component``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.integrate import cumulative_trapezoid, quad
from scipy.special import gammaln

from .dispersion import GRAVITY, wavenumber

Array = NDArray[np.float64]


def _require_positive(**values: float) -> None:
    for name, value in values.items():
        if not (np.isfinite(value) and value > 0):
            raise ValueError(f"{name} must be finite and positive, got {value}")


def regular_component(height: float, period: float) -> tuple[float, float]:
    """(omega, amplitude) of a regular wave."""
    _require_positive(height=height, period=period)
    return 2.0 * np.pi / period, 0.5 * height


# --- Frequency spectra -----------------------------------------------------


def _unimodal(omega: ArrayLike, hs: float, tp: float, shape: float) -> Array:
    """Ochi-Hubble single mode; shape = 1 is Pierson-Moskowitz (Bretschneider)."""
    w = np.asarray(omega, dtype=float)
    out = np.zeros(w.shape)
    wet = w > 0
    wp = 2.0 * np.pi / tp
    q = shape + 0.25  # (4 lambda + 1) / 4
    ratio4 = (wp / w[wet]) ** 4
    # Logarithmic form: the powers alone overflow at small omega.
    log_s = shape * np.log(q * ratio4) - gammaln(shape) - q * ratio4
    out[wet] = 0.25 * hs**2 / w[wet] * np.exp(log_s)
    return out


def pierson_moskowitz(omega: ArrayLike, hs: float, tp: float) -> Array:
    """Pierson-Moskowitz shape in terms of Hs and peak period."""
    _require_positive(hs=hs, tp=tp)
    return _unimodal(omega, hs, tp, 1.0)


def ittc(omega: ArrayLike, hs: float, tp: float) -> Array:
    """ITTC / Bretschneider two-parameter spectrum.

    S(f) = 5/16 Hs^2 fp^4 f^-5 exp(-5/4 (fp/f)^4). ``pierson_moskowitz`` is the
    same curve here, because it too is written in terms of both Hs and Tp.
    """
    _require_positive(hs=hs, tp=tp)
    return _unimodal(omega, hs, tp, 1.0)


def _peak_enhancement(x: Array, gamma: float) -> Array:
    sigma = np.where(x <= 1.0, 0.07, 0.09)
    return np.asarray(gamma ** np.exp(-((x - 1.0) ** 2) / (2.0 * sigma**2)))


@lru_cache(maxsize=128)
def _jonswap_normalisation(gamma: float) -> float:
    """Factor that keeps m0 = Hs^2 / 16 after peak enhancement."""

    def integrand(x: float) -> float:
        shape = 5.0 * x**-5 * np.exp(-1.25 * x**-4)
        return float(shape * _peak_enhancement(np.asarray(x), gamma))

    pieces = [(0.05, 0.7), (0.7, 1.0), (1.0, 1.4), (1.4, np.inf)]
    return 1.0 / sum(quad(integrand, a, b, epsabs=1e-12, epsrel=1e-10)[0] for a, b in pieces)


def jonswap(omega: ArrayLike, hs: float, tp: float, gamma: float = 3.3) -> Array:
    """JONSWAP spectrum, normalised so that Hs is met for any gamma >= 1."""
    _require_positive(hs=hs, tp=tp)
    if not (np.isfinite(gamma) and gamma >= 1.0):
        raise ValueError(f"gamma must be at least 1, got {gamma}")
    w = np.asarray(omega, dtype=float)
    enhancement = _peak_enhancement(w * tp / (2.0 * np.pi), gamma)
    return _unimodal(w, hs, tp, 1.0) * enhancement * _jonswap_normalisation(float(gamma))


def depth_factor(omega: ArrayLike, depth: float, gravity: float = GRAVITY) -> Array:
    """Kitaigorodskii's phi(omega, h): 0 in very shallow and 1 in deep water.

    phi = tanh^2(kh) / (1 + 2kh / sinh(2kh)), from the full dispersion relation.
    """
    _require_positive(depth=depth, gravity=gravity)
    w = np.asarray(omega, dtype=float)
    kh = np.atleast_1d(wavenumber(w, depth, gravity)) * depth
    # sinh overflows for short waves, where the quotient is 0 anyway.
    ratio = np.ones_like(kh)
    wet = kh > 0
    ratio[wet] = 2.0 * kh[wet] / np.sinh(np.minimum(2.0 * kh[wet], 700.0))
    return np.asarray(np.tanh(kh) ** 2 / (1.0 + ratio)).reshape(w.shape)


@lru_cache(maxsize=128)
def _tma_normalisation(gamma: float, tp: float, depth: float, gravity: float) -> float:
    """Factor that keeps m0 = Hs^2 / 16 after the depth factor."""
    omega = 2.0 * np.pi / tp * np.geomspace(0.1, 50.0, 20001)
    deep = jonswap(omega, 1.0, tp, gamma)
    shallow = deep * depth_factor(omega, depth, gravity)
    return float(np.trapezoid(deep, omega) / np.trapezoid(shallow, omega))


def tma(
    omega: ArrayLike,
    hs: float,
    tp: float,
    depth: float,
    gamma: float = 3.3,
    gravity: float = GRAVITY,
) -> Array:
    """TMA (Texel-Marsen-Arsloe) spectrum: JONSWAP times the depth factor.

    ``hs`` is the height in the basin, so the energy that the depth factor
    takes out is put back. The depth changes only the shape of the spectrum:
    a flatter tail and, in shallow water, a peak slightly above 1 / tp.
    """
    deep = jonswap(omega, hs, tp, gamma)  # checks hs, tp and gamma
    factor = depth_factor(omega, depth, gravity)
    return np.asarray(
        deep * factor * _tma_normalisation(float(gamma), float(tp), float(depth), float(gravity))
    )


@dataclass(frozen=True)
class OchiHubbleMode:
    """One of the two Ochi-Hubble partitions; larger ``shape`` is narrower."""

    hs_m: float
    tp_s: float
    shape: float

    def __post_init__(self) -> None:
        _require_positive(hs_m=self.hs_m, tp_s=self.tp_s, shape=self.shape)


def ochi_hubble(omega: ArrayLike, swell: OchiHubbleMode, wind_sea: OchiHubbleMode) -> Array:
    """Six-parameter bimodal spectrum. Total Hs^2 is the sum of the modes' Hs^2."""
    return _unimodal(omega, swell.hs_m, swell.tp_s, swell.shape) + _unimodal(
        omega, wind_sea.hs_m, wind_sea.tp_s, wind_sea.shape
    )


# --- White noise -----------------------------------------------------------


def shape_white_noise(
    amplitude: Array, line: NDArray[np.int64], length: int, rng: np.random.Generator
) -> NDArray[np.complex128]:
    """Complex amplitudes of a Gaussian white-noise record filtered to a spectrum.

    ``amplitude[j]`` is the target amplitude at Fourier line ``line[j]`` of a
    record of ``length`` samples. Unlike random phases alone, the noise also makes
    the amplitudes random (Rayleigh distributed), as in a natural sea. The total
    energy is then set to that of ``amplitude``.
    """
    if np.any((line < 1) | (line >= length / 2)):
        raise ValueError("the sample rate is too low for the highest wave frequency")
    noise = np.fft.rfft(rng.standard_normal(length))[line] / np.sqrt(length)
    shaped = amplitude * noise
    return np.asarray(shaped * np.sqrt(np.sum(amplitude**2) / np.sum(np.abs(shaped) ** 2)))


# --- Directional spreading -------------------------------------------------


def cos2s_spreading(direction: ArrayLike, mean_direction: float, s: float) -> Array:
    """D = C cos^(2s)(direction - mean) within +/-90 deg, zero outside (1/rad).

    This is the full-angle form. The half-angle form, cos^(2s)(delta / 2),
    spreads much wider for the same s, so s values are not interchangeable.
    """
    _require_positive(s=s)
    delta = np.asarray(direction, dtype=float) - mean_direction
    cosine = np.cos(delta)
    norm = np.exp(gammaln(s + 1.0) - gammaln(s + 0.5)) / np.sqrt(np.pi)
    return np.asarray(norm * np.clip(cosine, 0.0, None) ** (2.0 * s))


def sample_directions(
    count: int,
    mean_direction: float,
    s: float,
    rng: np.random.Generator,
    allowed: Callable[[Array], NDArray[np.bool_]] | None = None,
) -> Array:
    """Draw one direction (rad) per component from the cos^(2s) distribution.

    Stratified, so even a few hundred components reproduce the distribution.
    ``allowed`` excludes directions the paddles cannot make; the remaining
    distribution is renormalised, which keeps the total wave energy.
    """
    grid = mean_direction + np.linspace(-np.pi / 2, np.pi / 2, 3601)
    density = cos2s_spreading(grid, mean_direction, s)
    if allowed is not None:
        density = np.where(allowed(grid), density, 0.0)
    cdf = cumulative_trapezoid(density, grid, initial=0.0)
    if cdf[-1] <= 0:
        raise ValueError("no allowed direction carries any energy")
    quantiles = (rng.permutation(count) + rng.random(count)) / count
    # Drop flat stretches, where the inverse is not defined.
    rising = np.concatenate(([True], np.diff(cdf) > 0))
    return np.asarray(np.interp(quantiles * cdf[-1], cdf[rising], grid[rising]))
