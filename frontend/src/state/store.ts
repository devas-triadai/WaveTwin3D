import { create } from 'zustand';
import {
  ApiError, api,
  type BasinConfig, type PaddleDrive, type Preflight, type Recording, type ReplayDetails, type SeaState, type Segment, type Status,
} from '../protocol/api';
import type { Mode, SystemState } from '../protocol/frame';
import { DEFAULT_FORM, toSeaState, type SeaForm } from '../panels/seaForm';
import { gateOf } from './gate';

export type Link = 'connecting' | 'live' | 'stale' | 'lost';

/** Low-rate copy of the frame header for React. The arrays stay in `telemetry`. */
export interface Head {
  state: SystemState;
  mode: Mode;
  flags: number;
  envelope: number;
  timeS: number; // session clock during replay
  waveTimeS: number;
  jitterUs: number;
  execUs: number;
  wkcErrors: number;
  drivesOperational: number;
  paddlesFaulted: number;
  paddleCount: number;
  rateHz: number;
  dropped: number;
}

export interface Notice {
  level: 'error' | 'info';
  title: string;
  text: string;
}

export interface PreflightRun {
  sea: SeaState;
  running: boolean;
  result?: Preflight;
  error?: string;
}

export type Tab = 'preflight' | 'drive' | 'setup' | 'replay';

interface Hmi {
  tab: Tab;
  form: SeaForm; // kept here, so that changing tabs does not lose it
  link: Link;
  linkError: string | null;
  config: BasinConfig | null; // of the basin on screen: the session's own one during replay
  head: Head | null; // always the live system
  recording: Recording | null;
  replay: ReplayDetails | null;
  replayHead: Head | null;
  segments: Segment[];
  status: Status | null;
  drive: PaddleDrive | null;
  selected: number; // paddle id
  fps: number;
  busy: string | null;
  notice: Notice | null;
  preflight: PreflightRun | null;
  approvedId: string | null; // the preflight whose sea state this page loaded
}

export const useHmi = create<Hmi>(() => ({
  tab: 'preflight',
  form: DEFAULT_FORM,
  link: 'connecting',
  linkError: null,
  config: null,
  head: null,
  recording: null,
  replay: null,
  replayHead: null,
  segments: [],
  status: null,
  drive: null,
  selected: 1,
  fps: 0,
  busy: null,
  notice: null,
  preflight: null,
  approvedId: null,
}));

const set = useHmi.setState;
const get = useHmi.getState;

/**
 * The live system state, for controls. Null while it is unknown and during
 * replay, so every motion control is locked in both cases.
 */
export const useSystemState = () =>
  useHmi((s) => (s.link === 'live' && !s.replay ? (s.head?.state ?? null) : null));

/** Why paddle limits and calibration cannot change now, or null. The backend decides again. */
export const useSetupLock = () =>
  useHmi((s) => {
    if (s.replay) return 'Exit Replay Mode to change the setup. The limits shown are those of the recorded session.';
    if (s.link !== 'live' || !s.head) return 'There is no live connection to the backend.';
    if (s.head.mode === 'live') return 'Switch to Shadow Mode to change the setup.';
    if (!['IDLE', 'FAULT', 'SAFE_STOP'].includes(s.head.state)) return `The system is ${s.head.state}. Stop and disarm to change the setup.`;
    return null;
  });

/** What displays show: the replayed session if one is open, else the live system. */
export const useShownHead = () =>
  useHmi((s) => (s.replay ? s.replayHead : s.link === 'live' ? s.head : null));
export const useReplaying = () => useHmi((s) => s.replay !== null);

/** Where the operator is between preflight and drive. */
export const useGate = () => {
  const preflight = useHmi((s) => s.preflight);
  const form = useHmi((s) => s.form);
  const approvedId = useHmi((s) => s.approvedId);
  const loaded = useHmi((s) => !!s.status?.sea_state);
  return gateOf({ preflight, sea: toSeaState(form), approvedId, loaded });
};

export const showTab = (tab: Tab) => set({ tab });
export const updateForm = (change: Partial<SeaForm> | ((f: SeaForm) => SeaForm)) =>
  set((s) => ({ form: typeof change === 'function' ? change(s.form) : { ...s.form, ...change } }));

export function select(id: number): void {
  const n = get().config?.paddle_count ?? 1;
  const selected = Math.min(Math.max(Math.round(id) || 1, 1), n);
  if (selected === get().selected) return;
  set({ selected, drive: null });
  void refreshDrive();
}

export async function refreshStatus(): Promise<void> {
  try {
    const status = await api.status();
    set({ status, segments: status.segments });
  } catch {
    // The link indicator already shows a lost backend.
  }
}

export async function refreshDrive(): Promise<void> {
  if (get().replay) return; // drive states are not recorded
  const id = get().selected;
  try {
    const drive = await api.paddle(id);
    if (get().selected === id) set({ drive });
  } catch {
    if (get().selected === id) set({ drive: null });
  }
}

const text = (error: unknown) => (error instanceof Error ? error.message : String(error));

function fail(title: string, error: unknown): void {
  const code = error instanceof ApiError ? ` (${error.code})` : '';
  set({ notice: { level: 'error', title: `${title} refused${code}`, text: text(error) } });
}

/** Run one operator command; a refusal becomes a notice with the backend's own words. */
export async function command(title: string, call: () => Promise<unknown>): Promise<boolean> {
  if (get().busy) return false;
  set({ busy: title, notice: null });
  try {
    await call();
    return true;
  } catch (error) {
    fail(title, error);
    return false;
  } finally {
    set({ busy: null });
    void refreshStatus();
  }
}

/** Replay controls and file actions never wait for a motion command, but report a refusal the same way. */
export async function replayCommand(title: string, call: () => Promise<unknown>): Promise<boolean> {
  try {
    await call();
    return true;
  } catch (error) {
    fail(title, error);
    return false;
  }
}

let wanted: number | null = null;
let seeking: Promise<void> | null = null;

/** Go to a time. While one seek is under way only the newest position is kept. */
export function seekTo(position_s: number): Promise<void> {
  wanted = position_s;
  seeking ??= (async () => {
    while (wanted !== null) {
      const target = wanted;
      wanted = null;
      if (!(await replayCommand('Seek', () => api.seek(target)))) wanted = null;
    }
    seeking = null;
  })();
  return seeking;
}

/** Never waits for, and is never blocked by, another command. */
export async function quickStop(): Promise<void> {
  try {
    await api.quickStop();
    set({ notice: null });
  } catch (error) {
    set({
      notice: {
        level: 'error',
        title: 'QUICK STOP WAS NOT CONFIRMED',
        text: `${text(error)} Use the hard-wired emergency stop.`,
      },
    });
  }
  void refreshStatus();
}

/** Check a sea state. Moves nothing and loads nothing. */
export async function runPreflight(sea: SeaState): Promise<Preflight | null> {
  if (get().preflight?.running) return null;
  set({ preflight: { sea, running: true } });
  try {
    const result = await api.preflight(sea);
    set({ preflight: { sea, running: false, result } });
    return result;
  } catch (error) {
    set({ preflight: { sea, running: false, error: text(error) } });
    return null;
  }
}

/** The engineer has inspected the charts: load this sea state and open the drive view. */
export async function approvePreflight(id: string): Promise<void> {
  const done = await command('Approve preflight', async () => {
    const status = await api.applySeaState(id);
    set({ status, approvedId: id });
  });
  if (done) showTab('drive');
}

export const exportPreflight = (id: string) =>
  replayCommand('Export CSV', async () => {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(await api.exportPreflight(id));
    link.download = 'wavetwin_preflight.csv';
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  });
