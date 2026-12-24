import { useEffect, useMemo, useState } from 'react';
import { DEG, degrees, signed } from '../format';
import type { BasinConfig } from '../protocol/api';
import { faultNames } from '../protocol/frame';
import { select, useHmi, useReplaying, useShownHead } from '../state/store';
import { telemetry } from '../state/telemetry';
import { useCanvas } from './useCanvas';

const NOMINAL = '#2f9e57';
const DYNAMIC = '#e0ac2b';
const PEAK = '#e5484d';
const FAULT = '#ff2d55';
const UNKNOWN = '#2a3541';
const GUTTER = 28; // segment labels
const GAP = 1;

const band = (load: number) => (load > 70 ? PEAK : load > 30 ? DYNAMIC : NOMINAL);

/** Paddle indices by EtherCAT segment, one row each. */
function rowsOf(config: BasinConfig | null): number[][] {
  const rows: number[][] = Array.from({ length: config?.ethercat.segment_count ?? 0 }, () => []);
  config?.paddles.forEach((p, i) => rows[p.ethercat.segment - 1]?.push(i));
  return rows.filter((row) => row.length);
}

export function HeatmapPanel() {
  const config = useHmi((s) => s.config);
  const selected = useHmi((s) => s.selected);
  const live = useShownHead() !== null;
  const rows = useMemo(() => rowsOf(config), [config]);
  const columns = Math.max(1, ...rows.map((r) => r.length));
  const [hover, setHover] = useState<number | null>(null);

  const canvas = useCanvas((c, w, h) => {
    const frame = telemetry.frame;
    const cw = (w - GUTTER) / columns;
    const ch = h / Math.max(rows.length, 1);
    c.font = '11px Inter, sans-serif';
    c.textBaseline = 'middle';
    rows.forEach((row, r) => {
      c.fillStyle = '#94a3b8';
      c.fillText(`S${r + 1}`, 4, (r + 0.5) * ch);
      row.forEach((i, k) => {
        const x = GUTTER + k * cw;
        const y = r * ch;
        const fault = frame?.faults[i];
        const off = config?.paddles[i]?.overrides?.enabled === false;
        c.fillStyle = !frame || !live || (off && !fault) ? UNKNOWN : fault ? FAULT : band(Math.abs(frame.torque[i]!));
        c.fillRect(x, y + 1, cw - GAP, ch - 3);
        if (fault && live) {
          // A cross as well as a colour, so a fault never depends on hue.
          c.strokeStyle = '#fff';
          c.lineWidth = 1.5;
          c.beginPath();
          c.moveTo(x + 1, y + 3);
          c.lineTo(x + cw - 2, y + ch - 4);
          c.moveTo(x + cw - 2, y + 3);
          c.lineTo(x + 1, y + ch - 4);
          c.stroke();
        }
        if (i === selected - 1) {
          c.strokeStyle = '#67e8f9';
          c.lineWidth = 2;
          c.strokeRect(x - 0.5, y, cw, ch - 1);
        }
      });
    });
  });

  const hit = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const box = e.currentTarget.getBoundingClientRect();
    const row = rows[Math.floor(((e.clientY - box.top) / box.height) * rows.length)];
    const k = Math.floor(((e.clientX - box.left - GUTTER) / (box.width - GUTTER)) * columns);
    return k >= 0 ? (row?.[k] ?? null) : null;
  };

  return (
    <section className="panel min-w-0 flex-[1.35]">
      <header className="panel-title">
        <h2>{config?.paddle_count ?? ''}-Channel Paddle Torque Heatmap</h2>
        <span className="num text-xs text-slate-300">{hover !== null ? `P${hover + 1}` : 'Click a cell to inspect'}</span>
      </header>
      <div className="flex min-h-0 flex-1 gap-3 p-3 short:p-2">
        <div className="flex min-w-0 flex-1 flex-col gap-2">
          <canvas
            ref={canvas} data-testid="heatmap" tabIndex={0} role="slider" aria-label="Selected paddle"
            aria-valuemin={1} aria-valuemax={config?.paddle_count ?? 1} aria-valuenow={selected}
            className="min-h-0 w-full flex-1 cursor-pointer"
            onClick={(e) => { const i = hit(e); if (i !== null) select(i + 1); }}
            onMouseMove={(e) => setHover(hit(e))} onMouseLeave={() => setHover(null)}
            onKeyDown={(e) => {
              const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns }[e.key];
              if (step) { e.preventDefault(); select(selected + step); }
            }}
          />
          <div className="flex flex-wrap gap-x-3 text-xs text-slate-300">
            <span className="text-slate-400">|Torque| %:</span>
            {([[NOMINAL, '0–30 nominal'], [DYNAMIC, '30–70 dynamic'], [PEAK, '>70 peak'], [FAULT, '✕ fault'], [UNKNOWN, 'disabled']] as const).map(([color, name]) => (
              <span key={name} className="flex items-center gap-1.5">
                <span className="size-2.5" style={{ background: color }} />{name}
              </span>
            ))}
          </div>
        </div>
        <Inspector />
      </div>
    </section>
  );
}

function Inspector() {
  const selected = useHmi((s) => s.selected);
  const drive = useHmi((s) => s.drive);
  const live = useShownHead() !== null;
  const replaying = useReplaying();
  const count = useHmi((s) => s.config?.paddle_count ?? 1);
  const paddle = useHmi((s) => s.config?.paddles[s.selected - 1]);
  const [, tick] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => tick((n) => n + 1), 100);
    return () => clearInterval(timer);
  }, []);
  const i = selected - 1;
  const f = live ? telemetry.frame : null;
  const flags = f?.faults[i] ?? 0;
  const lines: [string, string, string?][] = [
    ['Target angle', f ? degrees(f.target[i]!) : '–'],
    ['Actual angle', f ? degrees(f.actual[i]!) : '–'],
    ['Lag (target − actual)', f ? `${signed((f.target[i]! - f.actual[i]!) * DEG, 3)}°` : '–'],
    ['Torque', f ? `${signed(f.torque[i]!, 1)} %` : '–'],
    ['AWA force', f ? `${signed(f.force[i]!, 1)} N` : '–'],
  ];
  return (
    <div className="flex w-[216px] shrink-0 flex-col gap-1 overflow-y-auto short:gap-0 border-l border-line pl-3 text-xs" data-testid="inspector">
      <label className="mb-1 flex items-center justify-between text-[13px] font-semibold">
        Paddle
        <input
          className="field w-20!" type="number" min={1} max={count} value={selected} aria-label="Inspect paddle"
          onChange={(e) => select(Number(e.target.value))}
        />
      </label>
      {lines.map(([name, value]) => (
        <div key={name} className="flex justify-between">
          <span className="text-slate-400">{name}</span>
          <span className="num">{value}</span>
        </div>
      ))}
      <div className="flex justify-between">
        <span className="text-slate-400">Segment / axis</span>
        <span className="num">{paddle ? `${paddle.ethercat.segment} / ${paddle.ethercat.axis_index}` : '–'}</span>
      </div>
      <div className="mt-1 border-t border-line pt-1.5">
        <span className="text-slate-400">CiA 402 state</span>
        <div
          data-testid="cia402"
          className={`font-semibold ${drive?.drive_state.startsWith('FAULT') ? 'text-red-300' : drive?.drive_state === 'OPERATION_ENABLED' ? 'text-green-300' : 'text-slate-100'}`}
        >
          {replaying ? 'Not recorded' : live && drive ? drive.drive_state.replaceAll('_', ' ') : '–'}
        </div>
      </div>
      {flags !== 0 && (
        <div className="overflow-y-auto text-red-300">
          {faultNames(flags).join(', ')}
          {!!drive?.drive_error_code && ` (0x${drive.drive_error_code.toString(16).toUpperCase().padStart(4, '0')})`}
        </div>
      )}
    </div>
  );
}
