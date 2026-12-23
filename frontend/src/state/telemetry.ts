// The WebSocket and the 60 Hz data. React never sees single frames: the 3D
// scene, heatmap and scope read `telemetry` from their own animation loops.
import type { BasinConfig, Segment, SeaState } from '../protocol/api';
import { decodeFrame, type Frame } from '../protocol/frame';
import { refreshDrive, refreshStatus, useHmi } from './store';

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

export const telemetry = {
  frame: null as Frame | null,
  history: null as History | null,
  received: 0,
  dropped: 0,
};

let socket: WebSocket | null = null;
let attempt = 0;
let crc: number | null = null;
let lastFrameAt = 0;
let arrivals: number[] = [];
let statusTimer: ReturnType<typeof setTimeout> | undefined;

const set = useHmi.setState;

function onFrame(buffer: ArrayBuffer): void {
  let frame: Frame;
  try {
    frame = decodeFrame(buffer);
    if (crc === null) return; // nothing can be drawn before hello
    if (frame.configCrc32 !== crc) throw new Error('telemetry belongs to another basin config');
  } catch (error) {
    set({ linkError: (error as Error).message });
    socket?.close();
    return;
  }
  const last = telemetry.frame;
  if (last && frame.seq > last.seq + 1) telemetry.dropped += frame.seq - last.seq - 1;
  telemetry.frame = frame;
  telemetry.received++;
  telemetry.history?.push(frame);
  lastFrameAt = performance.now();
  arrivals.push(lastFrameAt);
  if (!last || last.state !== frame.state || last.mode !== frame.mode || last.flags !== frame.flags) {
    publishHead();
  }
}

function publishHead(): void {
  const f = telemetry.frame;
  if (!f) return;
  const now = performance.now();
  arrivals = arrivals.filter((t) => now - t < 2000);
  const span = (arrivals.at(-1) ?? 0) - (arrivals[0] ?? 0);
  set({
    link: now - lastFrameAt > STALE_MS ? 'stale' : 'live',
    head: {
      state: f.state,
      mode: f.mode,
      flags: f.flags,
      envelope: f.envelope,
      waveTimeS: f.waveTimeS,
      jitterUs: f.jitterUs,
      execUs: f.execUs,
      wkcErrors: f.wkcErrors,
      drivesOperational: f.drivesOperational,
      paddlesFaulted: f.paddlesFaulted,
      paddleCount: f.paddleCount,
      rateHz: span > 0 ? ((arrivals.length - 1) * 1000) / span : 0,
      dropped: telemetry.dropped,
    },
  });
}

interface Hello {
  config: BasinConfig;
  config_crc32: number;
  segments: Segment[];
  sea_state: SeaState | null;
}

function onMessage(text: string): void {
  const { type, data } = JSON.parse(text) as { type: string; data: unknown };
  if (type === 'hello') {
    const hello = data as Hello;
    const config = hello.config;
    if (crc !== hello.config_crc32) {
      crc = hello.config_crc32;
      const capacity = Math.ceil(HISTORY_S * config.control.telemetry_rate_hz);
      telemetry.history = new History(config.paddle_count, capacity);
      set((s) => ({ config, selected: Math.min(s.selected, config.paddle_count) }));
    }
    set({ segments: hello.segments, linkError: null });
    attempt = 0;
    void refreshStatus();
    void refreshDrive();
  } else if (type === 'segments') {
    set({ segments: (data as { segments: Segment[] }).segments });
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
    else onFrame(event.data);
  };
  ws.onclose = () => {
    // A restarted backend starts its sequence and clock again.
    telemetry.frame = null;
    if (telemetry.history) telemetry.history.count = 0;
    arrivals = [];
    set({ link: 'lost', drive: null });
    setTimeout(connect, RECONNECT_MS[Math.min(attempt++, RECONNECT_MS.length - 1)]);
  };
}

export function startTelemetry(): void {
  connect();
  setInterval(publishHead, 100);
  setInterval(() => {
    // The operator is only "present" while this page is showing live data.
    if (socket?.readyState === WebSocket.OPEN && performance.now() - lastFrameAt < STALE_MS) {
      socket.send('{"v":1,"type":"heartbeat","data":{}}');
    }
  }, HEARTBEAT_MS);
  setInterval(() => useHmi.getState().link === 'live' && void refreshDrive(), 250);
  setInterval(() => useHmi.getState().link === 'live' && void refreshStatus(), 2000);
}

