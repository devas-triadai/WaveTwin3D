import { DEG } from '../format';
import { useHmi, useReplaying, useShownHead } from '../state/store';
import { telemetry } from '../state/telemetry';
import { useCanvas } from './useCanvas';

const WINDOW_S = 10;
const TARGET = '#22b8d6';
const ACTUAL = '#f2c230';
const FORCE = '#4fc26b';
const M = { left: 38, right: 46, top: 8, bottom: 20 };

/** The smallest 1-2-5 step that holds the value. */
function nice(value: number, least: number): number {
  const v = Math.max(value, least);
  const unit = 10 ** Math.floor(Math.log10(v));
  return ([1, 2, 5, 10].find((k) => k * unit >= v * 0.999) ?? 10) * unit;
}

export function ScopePanel() {
  const selected = useHmi((s) => s.selected);
  const replaying = useReplaying();
  const live = useShownHead() !== null;

  const canvas = useCanvas((c, width, height) => {
    const { history, frame } = telemetry;
    const w = width - M.left - M.right;
    const h = height - M.top - M.bottom;
    const mid = M.top + h / 2;
    const p = selected - 1;
    const now = frame?.timeS ?? 0;
    const first = now - WINDOW_S;

    let angle = 0;
    let force = 0;
    const rows: number[] = [];
    for (let k = 0; history && k < history.count; k++) {
      const row = history.row(k);
      if (history.time[row]! < first) continue;
      rows.push(row);
      angle = Math.max(angle, Math.abs(history.value(row, 0, p)), Math.abs(history.value(row, 1, p)));
      force = Math.max(force, Math.abs(history.value(row, 2, p)));
    }
    const angleScale = nice(angle * DEG, 1);
    const forceScale = nice(force, 10);

    c.font = '11px Inter, sans-serif';
    c.lineWidth = 1;
    c.textBaseline = 'middle';
    for (let i = -2; i <= 2; i++) {
      const y = mid - (i / 4) * h;
      c.strokeStyle = i === 0 ? '#5b6b7c' : '#2a3745';
      c.beginPath();
      c.moveTo(M.left, y);
      c.lineTo(M.left + w, y);
      c.stroke();
      c.fillStyle = '#cbd5e1';
      c.textAlign = 'right';
      c.fillText(`${+((i / 2) * angleScale).toPrecision(3)}°`, M.left - 5, y);
      c.fillStyle = FORCE;
      c.textAlign = 'left';
      c.fillText(`${+((i / 2) * forceScale).toPrecision(3)} N`, M.left + w + 5, y);
    }
    c.textAlign = 'center';
    c.fillStyle = '#94a3b8';
    for (let s = 0; s <= WINDOW_S; s += 2) {
      const x = M.left + (s / WINDOW_S) * w;
      c.strokeStyle = '#2a3745';
      c.beginPath();
      c.moveTo(x, M.top);
      c.lineTo(x, M.top + h);
      c.stroke();
      c.fillText(s === WINDOW_S ? (replaying ? 'here' : 'now') : `−${WINDOW_S - s} s`, x, height - 8);
    }
    if (!history || rows.length < 2) return;

    c.save();
    c.beginPath();
    c.rect(M.left, M.top, w, h);
    c.clip();
    c.lineJoin = 'round';
    c.globalAlpha = live ? 1 : 0.4;
    const trace = (field: 0 | 1 | 2, scale: number, color: string, line: number) => {
      c.strokeStyle = color;
      c.lineWidth = line;
      c.beginPath();
      for (const row of rows) {
        const x = M.left + ((history.time[row]! - first) / WINDOW_S) * w;
        c.lineTo(x, mid - (history.value(row, field, p) * scale * h) / 2);
      }
      c.stroke();
    };
    trace(2, 1 / forceScale, FORCE, 1.5);
    // The two angles nearly coincide; a wide target stays visible behind the actual.
    trace(0, DEG / angleScale, TARGET, 5);
    trace(1, DEG / angleScale, ACTUAL, 2);
    c.restore();
  });

  return (
    <section className="panel min-w-0 flex-1">
      <header className="panel-title">
        <h2>Oscilloscope · Paddle P{selected}</h2>
        {replaying && <span className="replay-tag">Replay</span>}
      </header>
      <div className="flex min-h-0 flex-1 flex-col gap-1 p-3 pt-2">
        <div className="flex flex-wrap gap-x-4 text-xs text-slate-200">
          {([[TARGET, 'Target angle'], [ACTUAL, 'Actual angle'], [FORCE, 'AWA force feedback']] as const).map(([color, name]) => (
            <span key={name} className="flex items-center gap-1.5">
              <span className="h-[3px] w-4" style={{ background: color }} />{name}
            </span>
          ))}
        </div>
        <canvas
          ref={canvas} data-testid="scope" role="img" className="min-h-0 w-full flex-1"
          aria-label={`Target angle, actual angle and AWA force of paddle ${selected}, last ${WINDOW_S} seconds`}
        />
      </div>
    </section>
  );
}
