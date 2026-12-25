// HTTP commands and JSON types, ARCHITECTURE.md sections 5.3 and 5.4.
import type { Mode, SystemState } from './frame';

export interface PaddleConfig {
  id: number;
  x_m: number;
  y_m: number;
  wall_normal: [number, number];
  right_neighbor_id: number | null;
  ethercat: { segment: number; axis_index: number };
  overrides?: Partial<PaddleDefaults> & { enabled?: boolean };
}
export interface PaddleDefaults {
  width_m: number;
  hinge_depth_m: number;
  flap_height_m: number;
  max_angle_deg: number;
  max_angular_velocity_deg_s: number;
  max_angular_acceleration_deg_s2: number;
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
  ethercat: { segment_count: number; rated_torque_nm: number; kinematics: Kinematics };
  paddles: PaddleConfig[];
}

export type Kinematics =
  | { type: 'linear'; counts_per_rad: number; invert: boolean }
  | { type: 'table'; angle_deg: number[]; position_counts: number[] };

/** Null goes back to the basin default; a missing field stays as it is. */
export interface Overrides {
  max_angle_deg?: number | null;
  max_angular_velocity_deg_s?: number | null;
  max_angular_acceleration_deg_s2?: number | null;
  enabled?: boolean | null;
}
export interface CalibrationTable {
  id: number;
  paddle_id: number;
  angle_deg: number[];
  position_counts: number[];
  notes: string;
  verified_by: string | null;
  created_at: string;
}
export interface PaddleCalibration {
  paddle_id: number;
  active: CalibrationTable | null;
  history: CalibrationTable[];
}
export interface CalibrationEdit {
  angle_deg?: number[];
  position_counts?: number[];
  csv?: string;
  notes?: string;
  verified_by?: string | null;
  dry_run?: boolean;
}

export interface Segment {
  segment: number;
  axes: number;
  operational: number;
  synchronised: boolean;
}

export type CustomKind = 'custom_spectrum' | 'custom_time_series';
export type Spectrum = 'regular' | 'jonswap' | 'tma' | 'pierson_moskowitz' | 'ittc' | 'ochi_hubble' | CustomKind;
/** An uploaded wave file, as the backend read it. */
export interface Dataset {
  id: string;
  kind: CustomKind;
  name: string;
  summary: {
    rows: number;
    hs_m: number;
    tp_s: number;
    duration_s: number | null;
    max_elevation_m: number | null;
    notes: string[];
  };
}
/** Random phases with fixed amplitudes, or filtered Gaussian white noise. */
export type Method = 'phase' | 'noise';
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
  // Uploaded data only. Sea states recorded by an older version lack these.
  dataset_id?: string | null;
  dataset_name?: string | null;
  wave_scale?: number;
  method?: Method;
  frequency_bins?: number | null; // null: as many as the duration needs
  sample_rate_hz?: number | null; // of the preview and export; null: the knot rate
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
  notes: string[];
  metrics: {
    calculated_hs_m: number;
    peak_period_s: number;
    sample_count: number;
    dt_s: number;
    peak_angle_deg: number;
    peak_velocity_deg_s: number;
  };
  // At most 2,000 points each, chosen so that no crest is lost.
  preview_time_s: number[];
  preview_eta_m: number[];
  preview_paddle_angle_deg: number[];
  preview_paddle_id: number; // the paddle closest to its angle limit
  preview_freq_hz: number[]; // empty for a regular wave
  preview_spectrum_m2_hz: number[];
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

export interface Preset {
  id: number;
  name: string;
  sea_state: SeaState;
  notes: string;
}

export interface Recording {
  session_id: string;
  name: string;
  started_at: string;
}
export interface Session {
  id: string;
  name: string;
  file: string;
  status: 'recording' | 'complete' | 'interrupted' | 'failed' | 'missing';
  started_at: string;
  duration_s: number;
  frames: number;
  dropped_frames: number;
  mode: Mode;
  simulated: boolean;
  sea_state: SeaState | null;
  size_bytes: number;
}
export interface Sessions {
  folder: string;
  sessions: Session[];
  problems: { file: string; message: string }[];
}

export type ReplayEvent =
  | { time_s: number; type: 'state'; data: { state: SystemState; reason: string } }
  | { time_s: number; type: 'sea_state'; data: { sea_state: SeaState | null } };
export interface ReplayStatus {
  session_id: string;
  name: string;
  started_at: string;
  mode: Mode;
  complete: boolean;
  dropped_frames: number;
  state: 'playing' | 'paused';
  speed: number;
  frame_count: number;
  position_s: number;
  duration_s: number;
  error: string | null;
}
/** The parts that are sent only when a session is opened. */
export interface ReplayDetails extends ReplayStatus {
  config: BasinConfig;
  config_crc32: number;
  first_seq: number;
  events: ReplayEvent[];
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

const put = <T>(path: string, data: object) =>
  request<T>(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }, 30_000);

export const api = {
  status: () => request<Status>('status', {}),
  paddle: (id: number) => request<PaddleDrive>(`paddles/${id}`, {}),
  preflight: (sea: SeaState) => post<Preflight>('sea-state/preflight', sea, 120_000),
  /** The full record behind the charts. Refused unless the preflight passed. */
  exportPreflight: async (preflight_id: string): Promise<Blob> => {
    const path = `/api/v1/preflight/export.csv?preflight_id=${encodeURIComponent(preflight_id)}`;
    const response = await fetch(path, { signal: AbortSignal.timeout(60_000) }).catch(() => {
      throw new ApiError('NO_CONNECTION', 'The backend cannot be reached.');
    });
    if (response.ok) return response.blob();
    const body = (await response.json().catch(() => null)) as { error?: ApiError } | null;
    throw new ApiError(body?.error?.code ?? 'INTERNAL', body?.error?.message ?? `HTTP ${response.status}`);
  },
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

  uploadData: (kind: CustomKind, name: string, csv: string) =>
    post<Dataset>('sea-state/datasets', { kind, name, csv }, 60_000),
  dataset: (id: string) => request<Dataset>(`sea-state/datasets/${encodeURIComponent(id)}`, {}),

  setOverrides: (first_id: number, last_id: number, overrides: Overrides) =>
    put<{ paddles: PaddleConfig[]; config_crc32: number; sign_off_withdrawn: boolean }>(
      'basin/paddles/overrides', { first_id, last_id, overrides },
    ),
  calibrations: () => request<{ tables: CalibrationTable[] }>('calibration', {}),
  calibration: (id: number) => request<PaddleCalibration>(`paddles/${id}/calibration`, {}),
  setCalibration: (first_id: number, last_id: number, calibration: CalibrationEdit) =>
    put<{ angle_deg: number[]; position_counts: number[]; saved: CalibrationTable[] }>(
      'paddles/calibration', { first_id, last_id, calibration },
    ),
  removeCalibration: (id: number) => request<object>(`calibration/${id}`, { method: 'DELETE' }),

  presets: () => request<{ presets: Preset[] }>('presets', {}),
  savePreset: (name: string, sea_state: SeaState, overwrite: boolean) =>
    post<Preset>('presets', { name, sea_state, overwrite }),
  deletePreset: (id: number) => request<object>(`presets/${id}`, { method: 'DELETE' }),

  sessions: () => request<Sessions>('sessions', {}, 60_000),
  record: () => post<Recording>('recording/start'),
  stopRecording: () => post<Session>('recording/stop', undefined, 60_000),
  openReplay: (session_id: string) => post<ReplayDetails>('replay/start', { session_id }, 60_000),
  play: () => post<ReplayStatus>('replay/play'),
  speed: (speed: number) => post<ReplayStatus>('replay/speed', { speed }),
  pause: () => post<ReplayStatus>('replay/pause'),
  seek: (position_s: number) => post<ReplayStatus>('replay/seek', { position_s }),
  step: (step: number) => post<ReplayStatus>('replay/seek', { step }),
  closeReplay: () => post<object>('replay/stop'),
};
