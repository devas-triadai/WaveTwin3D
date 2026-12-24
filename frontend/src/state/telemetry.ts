// The WebSocket and the 60 Hz data. React never sees single frames: the 3D
// scene, heatmap and scope read `telemetry` from their own animation loops.
import type { BasinConfig, Recording, ReplayDetails, ReplayStatus, Segment, SeaState } from '../protocol/api';
import { decodeMessage, type Frame } from '../protocol/frame';
import { refreshDrive, refreshStatus, useHmi, type Head } from './store';

const HISTORY_S = 12;
const STALE_MS = 500;
const HEARTBEAT_MS = 500;
const RECONNECT_MS = [500, 1000, 2000, 4000];

/** The last seconds of every paddle, so selecting another one shows its past at once. */
class History {
  readonly time: Float64Array;
  private readonly data: Float32Array; // target, actual, force: one block of N each
  count = 0;
  private next = 0;

  constructor(readonly n: number, readonly capacity: number) {
    this.time = new Float64Array(capacity);
    this.data = new Float32Array(capacity * n * 3);
  }

  push(f: Frame): void {
    const base = this.next * this.n * 3;
    this.time[this.next] = f.timeS;
    this.data.set(f.target, base);
    this.data.set(f.actual, base + this.n);
    this.data.set(f.force, base + 2 * this.n);
    this.next = (this.next + 1) % this.capacity;
    this.count = Math.min(this.count + 1, this.capacity);
  }

  /** Storage row of the k-th oldest sample. */
  row(k: number): number {
    return (this.next - this.count + k + this.capacity) % this.capacity;
  }

  value(row: number, field: 0 | 1 | 2, paddle: number): number {
    return this.data[(row * 3 + field) * this.n + paddle]!;
  }
}

interface Source {
  frame: Frame | null;
  history: History | null;
}
const live: Source = { frame: null, history: null };
const replay: Source = { frame: null, history: null };
let shown = live;
let epoch = 0;
let past: Frame[] = [];
let dropped = 0;

/** What the 3D view, heatmap and scope draw: live data, or the replayed session. */
export const telemetry = {
  get frame() {
    return shown.frame;
  },
  get history() {
    return shown.history;
  },
  /** Rises when the picture jumps to another time or source. */
  get epoch() {
    return epoch;
  },
  /** The replayed frames before the jump, oldest first; empty for live data. */
  get past() {
    return past;
  },
};

let socket: WebSocket | null = null;
let attempt = 0;
let crc: number | null = null;
let previousCrc: number | null = null;
let liveConfig: BasinConfig | null = null;
let lastFrameAt = 0;
let arrivals: number[] = [];
let statusTimer: ReturnType<typeof setTimeout> | undefined;

const set = useHmi.setState;

function onBinary(buffer: ArrayBuffer): void {
  try {
    const frames = decodeMessage(buffer);
    if (frames[0]?.kind === 'live') onFrame(frames[0]);
    else onReplay(frames);
  } catch (error) {
    set({ linkError: (error as Error).message });
    socket?.close();
  }
}

function onFrame(frame: Frame): void {
  if (crc === null) return; // nothing can be drawn before hello
  if (frame.configCrc32 === previousCrc) return; // sent just before the limits changed
  if (frame.configCrc32 !== crc) throw new Error('telemetry belongs to another basin config');
  const last = live.frame;
  if (last && frame.seq > last.seq + 1) dropped += frame.seq - last.seq - 1;
  live.frame = frame;
  live.history?.push(frame);
  lastFrameAt = performance.now();
  arrivals.push(lastFrameAt);
  if (!last || last.state !== frame.state || last.mode !== frame.mode || last.flags !== frame.flags) {
    publishHead();
  }
}

function onReplay(frames: Frame[]): void {
  const session = useHmi.getState().replay;
  if (!session) return; // sent just before the session was closed
  const rate = session.config.control.telemetry_rate_hz;
  for (const frame of frames) {
    if (frame.configCrc32 !== session.config_crc32) throw new Error('replay belongs to another basin config');
    // The session clock. The recorded bus clock may jump when a driver is changed.
    frame.timeS = (frame.seq - session.first_seq) / rate;
  }
  if (frames[0]?.kind === 'reset') {
    replay.history!.count = 0;
    past = frames;
    epoch++;
  }
  for (const frame of frames) replay.history!.push(frame);
  replay.frame = frames.at(-1)!;
  if (frames[0]?.kind === 'reset') publishReplayHead();
}

const newHistory = (config: BasinConfig) =>
  new History(config.paddle_count, Math.ceil(HISTORY_S * config.control.telemetry_rate_hz));

/** Follow the server's replay state. Only the message that opens a session has its config. */
function onReplayStatus(status: ReplayStatus | ReplayDetails | null): void {
  const current = useHmi.getState().replay;
  if (!status) {
    if (!current) return;
    show(live);
    set((s) => ({
      replay: null, replayHead: null, config: liveConfig, drive: null,
      selected: Math.min(s.selected, liveConfig?.paddle_count ?? 1),
    }));
    void refreshStatus();
    void refreshDrive();
    return;
  }
  if (!('config' in status)) {
    if (current?.session_id === status.session_id) set({ replay: { ...current, ...status } });
    return;
  }
  if (current?.session_id !== status.session_id) {
    replay.frame = null;
    replay.history = newHistory(status.config);
    show(replay);
  }
  // The same basin keeps its config object, so the 3D scene is not rebuilt.
  const config = status.config_crc32 === crc ? liveConfig : status.config;
  set((s) => ({
    replay: status, config, drive: null, notice: null,
    replayHead: current?.session_id === status.session_id ? s.replayHead : null,
    selected: Math.min(s.selected, status.config.paddle_count),
  }));
}

function show(source: Source): void {
  shown = source;
  past = [];
  epoch++;
}

const headOf = (f: Frame, rateHz: number, lost: number): Head => ({
  state: f.state,
  mode: f.mode,
  flags: f.flags,
  envelope: f.envelope,
  timeS: f.timeS,
  waveTimeS: f.waveTimeS,
  jitterUs: f.jitterUs,
  execUs: f.execUs,
  wkcErrors: f.wkcErrors,
  drivesOperational: f.drivesOperational,
  paddlesFaulted: f.paddlesFaulted,
  paddleCount: f.paddleCount,
  rateHz,
  dropped: lost,
});

function publishReplayHead(): void {
  const session = useHmi.getState().replay;
  if (session && replay.frame) {
    const rate = session.config.control.telemetry_rate_hz;
    set({ replayHead: headOf(replay.frame, rate, session.dropped_frames) });
  }
}

function publishHead(): void {
  const f = live.frame;
  if (!f) return;
  const now = performance.now();
  arrivals = arrivals.filter((t) => now - t < 2000);
  const span = (arrivals.at(-1) ?? 0) - (arrivals[0] ?? 0);
  set({
    link: now - lastFrameAt > STALE_MS ? 'stale' : 'live',
    head: headOf(f, span > 0 ? ((arrivals.length - 1) * 1000) / span : 0, dropped),
  });
}

interface Hello {
  config: BasinConfig;
  config_crc32: number;
  segments: Segment[];
  sea_state: SeaState | null;
  recording: Recording | null;
  replay: ReplayDetails | null;
}

function onConfig(config: BasinConfig, config_crc32: number): void {
  if (crc === config_crc32) return;
  previousCrc = crc;
  crc = config_crc32;
  liveConfig = config;
  live.history = newHistory(config);
  set((s) => ({ config, selected: Math.min(s.selected, config.paddle_count) }));
}

function onMessage(text: string): void {
  const { type, data } = JSON.parse(text) as { type: string; data: unknown };
  if (type === 'hello') {
    const hello = data as Hello;
    onConfig(hello.config, hello.config_crc32);
    set({ segments: hello.segments, linkError: null, recording: hello.recording });
    onReplayStatus(hello.replay);
    attempt = 0;
    void refreshStatus();
    void refreshDrive();
  } else if (type === 'config') {
    const { config, config_crc32 } = data as Pick<Hello, 'config' | 'config_crc32'>;
    onConfig(config, config_crc32);
    set({ preflight: null }); // it was checked against the old limits
    void refreshStatus();
  } else if (type === 'segments') {
    set({ segments: (data as { segments: Segment[] }).segments });
  } else if (type === 'recording') {
    set({ recording: (data as { recording: Recording | null }).recording });
  } else if (type === 'replay') {
    onReplayStatus((data as { replay: ReplayStatus | null }).replay);
  } else if (type === 'state' || type === 'fault') {
    // One basin stop can send an event per paddle; fetch the result once.
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => {
      void refreshStatus();
      void refreshDrive();
    }, 80);
  }
}

function connect(): void {
  const scheme = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${scheme}://${location.host}/ws/v1`, 'wavetwin.v1');
  ws.binaryType = 'arraybuffer';
  socket = ws;
  ws.onmessage = (event: MessageEvent<string | ArrayBuffer>) => {
    if (typeof event.data === 'string') onMessage(event.data);
    else onBinary(event.data);
  };
  ws.onclose = () => {
    // A restarted backend starts its sequence and clock again.
    live.frame = null;
    if (live.history) live.history.count = 0;
    onReplayStatus(null);
    arrivals = [];
    set({ link: 'lost', drive: null });
    setTimeout(connect, RECONNECT_MS[Math.min(attempt++, RECONNECT_MS.length - 1)]);
  };
}

export function startTelemetry(): void {
  connect();
  setInterval(publishHead, 100);
  setInterval(publishReplayHead, 100);
  setInterval(() => {
    // The operator is only "present" while this page is showing live data.
    if (socket?.readyState === WebSocket.OPEN && performance.now() - lastFrameAt < STALE_MS) {
      socket.send('{"v":1,"type":"heartbeat","data":{}}');
    }
  }, HEARTBEAT_MS);
  setInterval(() => useHmi.getState().link === 'live' && void refreshDrive(), 250);
  setInterval(() => useHmi.getState().link === 'live' && void refreshStatus(), 2000);
}

