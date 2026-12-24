// A visual estimate of the free surface. The backend sends no water elevation,
// so a 2-D wave equation is forced at the wall by the measured flap angles and
// by nothing else: when the flaps stop, the waves die out. It is non-dispersive
// (every component travels at the speed of the peak period) and is not a
// measurement.
import type { BasinConfig, SeaState } from '../protocol/api';

const CELLS = 120; // along the longer side
const STEP_S = 1 / 60;
const SMOOTH_S = 0.05;

/** Peak period of the loaded sea, or a neutral value when none is loaded. */
export function peakPeriod(sea: SeaState | null, filePeriod?: number): number {
  if (filePeriod) return filePeriod;
  if (sea?.tp_s) return sea.tp_s;
  const modes = [sea?.swell, sea?.wind_sea].filter((m) => m != null);
  return modes.sort((a, b) => b.hs_m - a.hs_m)[0]?.tp_s ?? 2.5;
}

function wavenumber(omega: number, depth: number, g: number): number {
  let k = Math.max((omega * omega) / g, omega / Math.sqrt(g * depth));
  for (let i = 0; i < 30; i++) {
    const t = Math.tanh(k * depth);
    k -= (g * k * t - omega * omega) / (g * t + g * k * depth * (1 - t * t));
  }
  return k;
}

export class Water {
  readonly nx: number;
  readonly ny: number;
  readonly dx: number;
  readonly dy: number;
  readonly eta: Float32Array;
  private readonly speed: Float32Array;
  private readonly keep: Float32Array; // velocity kept per step; below 1 in the beaches
  private readonly wall: { cell: number; paddles: number[] }[];
  private readonly rate: Float32Array;
  private previous: Float32Array | null = null;
  private celerity2 = 1;
  private gain = 1; // elevation per unit of flap angular velocity
  private pending = 0;
  private readonly width: number;
  private readonly depth: number;
  private readonly g: number;
  private readonly hinge: number;

  constructor(config: BasinConfig) {
    const { width_m, length_m, still_water_depth_m, gravity_m_s2 } = config.basin;
    const pitch = Math.max(width_m, length_m) / CELLS;
    this.width = width_m;
    this.depth = still_water_depth_m;
    this.g = gravity_m_s2;
    this.hinge = config.paddle_defaults.hinge_depth_m;
    this.nx = Math.round(width_m / pitch) + 1;
    this.ny = Math.round(length_m / pitch) + 1;
    this.dx = width_m / (this.nx - 1);
    this.dy = length_m / (this.ny - 1);
    const n = this.nx * this.ny;
    this.eta = new Float32Array(n);
    this.speed = new Float32Array(n);
    this.keep = new Float32Array(n);
    this.rate = new Float32Array(config.paddle_count);
    for (let j = 0; j < this.ny; j++) {
      for (let i = 0; i < this.nx; i++) {
        const far = Math.max(0, (j / (this.ny - 1) - 0.75) / 0.25);
        const side = Math.max(0, 1 - Math.min(i, this.nx - 1 - i) / (0.06 * this.nx));
        this.keep[j * this.nx + i] = Math.exp(-(0.04 + 9 * far ** 2 + 3 * side ** 2) * STEP_S);
      }
    }
    const cells = new Map<number, number[]>();
    config.paddles.forEach((p, index) => {
      const cell = this.cell(p.x_m, p.y_m);
      cells.set(cell, [...(cells.get(cell) ?? []), index]);
    });
    this.wall = [...cells].map(([cell, paddles]) => ({ cell, paddles }));
    this.setPeriod(2.5);
  }

  setPeriod(period: number): void {
    const omega = (2 * Math.PI) / period;
    const k = wavenumber(omega, this.depth, this.g);
    const h = this.depth;
    const floorGap = h - this.hinge;
    // First-order Biesel ratio of wave height to still-water stroke.
    const biesel =
      ((4 * Math.sinh(k * h)) / (Math.sinh(2 * k * h) + 2 * k * h)) *
      (Math.sinh(k * h) + (Math.cosh(k * floorGap) - Math.cosh(k * h)) / (k * this.hinge));
    this.gain = (biesel * this.hinge) / omega;
    // Kept inside the stability limit of the explicit scheme.
    const limit = (0.6 * Math.min(this.dx, this.dy)) / STEP_S;
    this.celerity2 = Math.min(omega / k, limit) ** 2;
  }

  /** Calm water, as at the start. */
  reset(): void {
    this.eta.fill(0);
    this.speed.fill(0);
    this.rate.fill(0);
    this.previous = null;
    this.pending = 0;
  }

  /** Advance by the time between two telemetry frames. */
  update(actual: Float32Array, dt: number): void {
    if (this.previous && dt > 0) {
      const blend = 1 - Math.exp(-dt / SMOOTH_S);
      for (let i = 0; i < this.rate.length; i++) {
        const rate = (actual[i]! - this.previous[i]!) / dt;
        this.rate[i]! += blend * (rate - this.rate[i]!);
      }
    }
    this.previous ??= new Float32Array(actual.length);
    this.previous.set(actual);
    this.pending = Math.min(this.pending + dt, 6 * STEP_S);
    while (this.pending >= STEP_S) {
      this.pending -= STEP_S;
      this.step();
    }
  }

  private step(): void {
    const { nx, ny, eta, speed, keep } = this;
    const ax = (this.celerity2 * STEP_S) / this.dx ** 2;
    const ay = (this.celerity2 * STEP_S) / this.dy ** 2;
    for (let j = 0; j < ny; j++) {
      const up = j > 0 ? -nx : 0;
      const down = j < ny - 1 ? nx : 0;
      for (let i = 0; i < nx; i++) {
        const c = j * nx + i;
        const e = eta[c]!;
        const left = i > 0 ? eta[c - 1]! : e;
        const right = i < nx - 1 ? eta[c + 1]! : e;
        speed[c] =
          (speed[c]! + ax * (left + right - 2 * e) + ay * (eta[c + up]! + eta[c + down]! - 2 * e)) *
          keep[c]!;
      }
    }
    for (let c = 0; c < eta.length; c++) eta[c]! += speed[c]! * STEP_S;
    for (const { cell, paddles } of this.wall) {
      let sum = 0;
      for (const p of paddles) sum += this.rate[p]!;
      eta[cell] = (this.gain * sum) / paddles.length;
      speed[cell] = 0;
    }
  }

  private cell(x: number, y: number): number {
    const i = Math.min(Math.max(Math.round((x + this.width / 2) / this.dx), 0), this.nx - 1);
    const j = Math.min(Math.max(Math.round(y / this.dy), 0), this.ny - 1);
    return j * this.nx + i;
  }

  /** Elevation at basin coordinates. */
  at(x: number, y: number): number {
    return this.eta[this.cell(x, y)]!;
  }
}
