// HTTP commands and JSON types, ARCHITECTURE.md sections 5.3 and 5.4.
import type { Mode, SystemState } from './frame';

export interface PaddleConfig {
  id: number;
  x_m: number;
  y_m: number;
  wall_normal: [number, number];
  right_neighbor_id: number | null;
  ethercat: { segment: number; axis_index: number };
  overrides?: Partial<PaddleDefaults>;
}
export interface PaddleDefaults {
  width_m: number;
  hinge_depth_m: number;
  flap_height_m: number;
  max_angle_deg: number;
}
export interface BasinConfig {
  basin: {
    name: string;
    width_m: number;
    length_m: number;
    still_water_depth_m: number;
    gravity_m_s2: number;
  };
  paddle_count: number;
  paddle_defaults: PaddleDefaults;
  control: { ethercat_cycle_us: number; telemetry_rate_hz: number };
  ethercat: { segment_count: number; rated_torque_nm: number };
  paddles: PaddleConfig[];
}

export interface Segment {
  segment: number;
  axes: number;
  operational: number;
  synchronised: boolean;
}

export type Spectrum = 'regular' | 'jonswap' | 'pierson_moskowitz' | 'ochi_hubble';
export type Correction = 'none' | 'schaffer_2nd_order';
export interface WaveMode {
  hs_m: number;
  tp_s: number;
  shape: number;
}
export interface SeaState {
  spectrum: Spectrum;
  duration_s: number;
  hs_m: number | null;
  tp_s: number | null;
  direction_deg: number;
  gamma: number;
  spreading_s: number | null;
  correction: Correction;
  seed: number;
  swell: WaveMode | null;
  wind_sea: WaveMode | null;
}

export interface Peak {
  value: number; // rad, rad/s or rad/s²
  limit: number;
  paddle_ids: number[];
  time_s: number;
}
export type LimitName = 'angle' | 'velocity' | 'acceleration' | 'neighbor_difference';
export interface Preflight {
  preflight_id: string;
  accepted: boolean;
  max_scale: number;
  peaks: Partial<Record<LimitName, Peak>>;
  rejection?: {
    code: string;
    message: string;
    violated: LimitName[];
    safe_scale_factor: number;
    suggested_sea_state: SeaState;
  };
}

export interface Status {
  state: SystemState;
  mode: Mode;
  reason: string;
  simulated: boolean;
  sea_state: SeaState | null;
  awa: { enabled: boolean; runaway_detected: boolean };
  segments: Segment[];
  faults: { paddle_id: number; flags: number; names: string[]; drive_error_code: number }[];
  injected_faults: InjectedFault[];
}
export interface InjectedFault {
  paddle_id: number;
  kind: FaultKind;
}
export const FAULT_KINDS = {
  drive_fault: 'Drive fault',
  jam: 'Mechanical jam',
  comm_lost: 'EtherCAT comm lost',
  sync_lost: 'DC sync lost',
  sto: 'STO open',
  force_sensor: 'Force sensor break',
  drive_warning: 'Drive warning',
} as const;
export type FaultKind = keyof typeof FAULT_KINDS;

export interface PaddleDrive {
  paddle_id: number;
  segment: number;
  axis_index: number;
  drive_state: string;
  drive_error_code: number;
  flags: number;
  names: string[];
}

export class ApiError extends Error {
  constructor(
    readonly code: string,
    message: string,
    readonly details: { errors?: { field: string; message: string }[]; paddle_ids?: number[] } = {},
  ) {
    super(message);
  }
}

const TIMEOUT_MS = 10_000;

async function request<T>(path: string, init: RequestInit, timeoutMs = TIMEOUT_MS): Promise<T> {
  let response: Response;
  let body: { ok?: boolean; result?: T; error?: ApiError };
  try {
    response = await fetch(`/api/v1/${path}`, { ...init, signal: AbortSignal.timeout(timeoutMs) });
    body = await response.json();
  } catch (error) {
    const timedOut = error instanceof DOMException && error.name === 'TimeoutError';
    throw new ApiError(
      'NO_CONNECTION',
      timedOut
        ? 'The backend did not answer in time. The command may still have been carried out.'
        : 'The backend cannot be reached.',
    );
  }
  if (!response.ok || !body.ok) {
    const e = body.error;
    const fields = e?.details?.errors?.map((i) => `${i.field}: ${i.message}`).join('; ');
    throw new ApiError(
      e?.code ?? 'INTERNAL',
      fields || e?.message || `HTTP ${response.status}`,
      e?.details,
    );
  }
  return body.result as T;
}

function post<T = Status>(path: string, data?: object, timeoutMs?: number): Promise<T> {
  return request<T>(
    path,
    {
      method: 'POST',
      ...(data && { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }),
    },
    timeoutMs,
  );
}

export const api = {
  status: () => request<Status>('status', {}),
  paddle: (id: number) => request<PaddleDrive>(`paddles/${id}`, {}),
  preflight: (sea: SeaState) => post<Preflight>('sea-state/preflight', sea, 120_000),
  applySeaState: (preflight_id: string) => post('sea-state/apply', { preflight_id }),
  mode: (mode: Mode) => post('mode', { mode }, 30_000),
  awa: (enabled: boolean) => post('awa', { enabled }),
  arm: () => post('motion/arm'),
  disarm: () => post('motion/disarm'),
  start: () => post('motion/start'),
  softStop: () => post('motion/soft-stop'),
  quickStop: () => post('motion/quick-stop'),
  reset: () => post('motion/reset'),
  inject: (paddle_id: number, kind: FaultKind) =>
    post<{ injected: InjectedFault[] }>('faults/inject', { paddle_id, kind }),
  clear: (paddle_id: number | null) =>
    post<{ injected: InjectedFault[] }>('faults/clear', { paddle_id }),
};
