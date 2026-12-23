import { describe, expect, it } from 'vitest';
import { MAGIC, decodeFrame, decodeMessage, faultNames } from './frame';

/** Built byte by byte from the table in ARCHITECTURE.md section 5.1. */
function frame(n: number): ArrayBuffer {
  const buffer = new ArrayBuffer(96 + 20 * n);
  const v = new DataView(buffer);
  v.setUint32(0, MAGIC, true);
  v.setUint8(4, 1);
  v.setUint8(5, 1);
  v.setUint16(6, 96, true);
  v.setUint32(8, 77, true);
  v.setUint16(12, n, true);
  v.setUint16(14, 0x1f, true);
  v.setBigUint64(16, 2_500_000_000n, true);
  v.setFloat64(24, 1.25, true);
  v.setUint8(36, 4);
  v.setUint8(37, 0);
  v.setUint16(38, 0b1111, true);
  v.setFloat32(72, 0.5, true); // heave
  for (let i = 0; i < n; i++) {
    for (let field = 0; field < 4; field++) {
      v.setFloat32(96 + 4 * (n * field + i), field * 1000 + i, true);
    }
    v.setUint32(96 + 4 * (n * 4 + i), i === 1 ? 0x21 : 0, true);
  }
  return buffer;
}

describe('decodeFrame', () => {
  it.each([3, 184, 256])('reads every field for %i paddles', (n) => {
    const f = decodeFrame(frame(n));
    expect(f).toMatchObject({
      seq: 77, paddleCount: n, timeS: 2.5, waveTimeS: 1.25, state: 'RUNNING', mode: 'shadow',
    });
    expect(f.vessel[2]).toBe(0.5);
    expect([f.actual, f.target, f.torque, f.force].map((a) => a[n - 1])).toEqual([
      n - 1, 1000 + n - 1, 2000 + n - 1, 3000 + n - 1,
    ]);
    expect(faultNames(f.faults[1]!)).toEqual(['DRIVE_FAULT', 'FOLLOWING_ERROR']);
  });

  it('rejects a wrong magic, version, length or state', () => {
    const broken = (edit: (v: DataView) => void) => {
      const buffer = frame(4);
      edit(new DataView(buffer));
      return () => decodeFrame(buffer);
    };
    expect(broken((v) => v.setUint32(0, 1, true))).toThrow('magic');
    expect(broken((v) => v.setUint8(4, 2))).toThrow('version');
    expect(broken((v) => v.setUint16(12, 5, true))).toThrow('length');
    expect(broken((v) => v.setUint8(36, 99))).toThrow('state');
    expect(() => decodeFrame(new ArrayBuffer(10))).toThrow('short');
  });
});

describe('decodeMessage', () => {
  const typed = (kind: number, seq: number) => {
    const buffer = frame(4);
    new DataView(buffer).setUint8(5, kind);
    new DataView(buffer).setUint32(8, seq, true);
    return new Uint8Array(buffer);
  };
  const join = (...parts: Uint8Array[]) => {
    const all = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
    parts.reduce((at, p) => (all.set(p, at), at + p.length), 0);
    return all.buffer;
  };

  it('splits a replay reset into its frames', () => {
    const frames = decodeMessage(join(typed(3, 5), typed(3, 6), typed(3, 7)));
    expect(frames.map((f) => [f.kind, f.seq])).toEqual([['reset', 5], ['reset', 6], ['reset', 7]]);
    expect(frames[2]!.force[3]).toBe(3003);
    expect(faultNames(frames[2]!.faults[1]!)).toEqual(['DRIVE_FAULT', 'FOLLOWING_ERROR']);
  });

  it('never mistakes a replayed frame for a live one', () => {
    expect(decodeMessage(join(typed(1, 1)))[0]!.kind).toBe('live');
    expect(decodeMessage(join(typed(2, 1)))[0]!.kind).toBe('replay');
    expect(() => decodeMessage(join(typed(4, 1)))).toThrow('type');
    expect(() => decodeMessage(join(typed(3, 1), new Uint8Array(8)))).toThrow('length');
  });
});
