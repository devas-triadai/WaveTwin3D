// Binary telemetry frame, ARCHITECTURE.md section 5.1.

export const MAGIC = 0x31575457;
const VERSION = 1;
/** By message type: a live frame, the next replayed frame, or replayed frames that start afresh. */
const KINDS = { 1: 'live', 2: 'replay', 3: 'reset' } as const;
export type FrameKind = (typeof KINDS)[keyof typeof KINDS];
const FIELD_MASK = 0x001f;
const MIN_HEADER_BYTES = 96;

export const SYSTEM_STATES = [
  'INIT', 'IDLE', 'ARMED', 'RAMP_UP', 'RUNNING', 'RAMP_DOWN', 'SAFE_STOP', 'FAULT',
] as const;
export type SystemState = (typeof SYSTEM_STATES)[number];
export type Mode = 'shadow' | 'live';

export const SystemFlag = {
  SYNCHRONISED: 1 << 0,
  AWA_ACTIVE: 1 << 1,
  SAFETY_CLOSED: 1 << 2,
  SIMULATED: 1 << 3,
  RECORDING: 1 << 6,
} as const;

const FAULT_NAMES = [
  'DRIVE_FAULT', 'DRIVE_WARNING', 'NOT_OPERATIONAL', 'COMM_LOST', 'SYNC_LOST',
  'FOLLOWING_ERROR', 'ANGLE_LIMIT', 'VELOCITY_LIMIT', 'NEIGHBOR_LIMIT', 'TORQUE_LIMIT',
  'FORCE_SENSOR_FAULT', 'STO_ACTIVE', 'NOT_HOMED', 'LIMIT_SWITCH', 'ACCELERATION_LIMIT',
];

export function faultNames(flags: number): string[] {
  const names = FAULT_NAMES.filter((_, bit) => flags & (1 << bit));
  return flags >>> FAULT_NAMES.length ? [...names, 'RESERVED'] : names;
}

export interface Frame {
  kind: FrameKind;
  seq: number;
  paddleCount: number;
  timeS: number; // distributed clock
  waveTimeS: number;
  configCrc32: number;
  state: SystemState;
  mode: Mode;
  flags: number;
  envelope: number;
  jitterUs: number;
  execUs: number;
  wkcErrors: number;
  drivesOperational: number;
  paddlesFaulted: number;
  /** Surge, sway, heave (m); roll, pitch, yaw (rad). */
  vessel: Float32Array;
  vesselSource: number; // 0 none, 1 simulated, 2 measured
  actual: Float32Array; // rad
  target: Float32Array; // rad
  torque: Float32Array; // % of rated
  force: Float32Array; // N
  faults: Uint32Array;
}

/** Decode without copying the arrays. Throws on anything that is not a valid v1 frame. */
export function decodeFrame(buffer: ArrayBuffer, start = 0, length = buffer.byteLength - start): Frame {
  if (length < MIN_HEADER_BYTES) throw new Error('telemetry frame is too short');
  const v = new DataView(buffer, start, length);
  if (v.getUint32(0, true) !== MAGIC) throw new Error('telemetry frame has a wrong magic');
  const kind = KINDS[v.getUint8(5) as keyof typeof KINDS];
  if (v.getUint8(4) !== VERSION || !kind) {
    throw new Error('unsupported telemetry frame version or type');
  }
  const header = v.getUint16(6, true);
  const n = v.getUint16(12, true);
  if (v.getUint16(14, true) !== FIELD_MASK) throw new Error('telemetry frame lacks some arrays');
  if (header < MIN_HEADER_BYTES || header % 4 || length !== header + 20 * n) {
    throw new Error(`telemetry frame has a wrong length: ${length}`);
  }
  const state = SYSTEM_STATES[v.getUint8(36)];
  if (!state) throw new Error('telemetry frame has an unknown system state');
  const floats = (i: number) => new Float32Array(buffer, start + header + 4 * n * i, n);
  return {
    kind,
    seq: v.getUint32(8, true),
    paddleCount: n,
    timeS: Number(v.getBigUint64(16, true)) * 1e-9,
    waveTimeS: v.getFloat64(24, true),
    configCrc32: v.getUint32(32, true),
    state,
    mode: v.getUint8(37) === 1 ? 'live' : 'shadow',
    flags: v.getUint16(38, true),
    envelope: v.getFloat32(40, true),
    jitterUs: v.getFloat32(44, true),
    execUs: v.getFloat32(48, true),
    wkcErrors: v.getUint32(52, true),
    drivesOperational: v.getUint16(56, true),
    paddlesFaulted: v.getUint16(58, true),
    vessel: new Float32Array(buffer, start + 64, 6),
    vesselSource: v.getUint32(88, true),
    actual: floats(0),
    target: floats(1),
    torque: floats(2),
    force: floats(3),
    faults: new Uint32Array(buffer, start + header + 16 * n, n),
  };
}

/** One binary message: a single frame, or for a replay reset any number of equal-sized ones. */
export function decodeMessage(buffer: ArrayBuffer): Frame[] {
  if (buffer.byteLength < MIN_HEADER_BYTES) throw new Error('telemetry frame is too short');
  const v = new DataView(buffer);
  if (v.getUint8(5) !== 3) return [decodeFrame(buffer)];
  const size = v.getUint16(6, true) + 20 * v.getUint16(12, true);
  if (buffer.byteLength % size) throw new Error(`replay message has a wrong length: ${buffer.byteLength}`);
  return Array.from({ length: buffer.byteLength / size }, (_, i) => decodeFrame(buffer, i * size, size));
}
