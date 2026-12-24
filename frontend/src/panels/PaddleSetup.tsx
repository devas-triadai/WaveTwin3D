import { useEffect, useRef, useState } from 'react';
import { api, type BasinConfig, type CalibrationTable, type PaddleCalibration } from '../protocol/api';
import { command, select, useHmi, useSetupLock } from '../state/store';
import {
  isEnabled, largestAngle, points, rangeName, sharedOverride, tableProblem, toCsv, toOverrides, toRows,
  type LimitKey, type Row,
} from './calibration';
import { CsvDrop } from './CsvDrop';
import { CurvePreview } from './CurvePreview';

interface Range {
  first: number;
  last: number;
}

/** Per-paddle limits and linkage calibration. Read-only unless the drives are off. */
export function PaddleSetup() {
  const config = useHmi((s) => s.config);
  const connected = useHmi((s) => s.link === 'live');
  const lock = useSetupLock();
  const selected = useHmi((s) => s.selected);
  const [range, setRange] = useState<Range>({ first: selected, last: selected });
  const [tables, setTables] = useState<CalibrationTable[]>([]);
  const [revision, setRevision] = useState(0); // rises when a table is saved or removed

  useEffect(() => {
    if (connected) void api.calibrations().then((r) => setTables(r.tables), () => undefined);
  }, [connected, revision]);

  if (!config) return <section className="panel flex-1 p-4">Waiting for the basin config.</section>;
  const count = config.paddle_count;
  const first = Math.min(range.first, count);
  const last = Math.min(range.last, count);
  const choose = (a: number, b = a) => {
    const [from, to] = [a, b].map((v) => Math.min(Math.max(Math.round(v) || 1, 1), count)).sort((p, q) => p - q) as [number, number];
    setRange({ first: from, last: to });
    select(from);
  };

  return (
    <section aria-label="Paddle setup" className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto">
      {lock && (
        <div role="status" data-testid="setup-lock" className="shrink-0 rounded border border-amber-500 bg-amber-950/60 px-3 py-2 text-amber-100">
          <strong>Locked.</strong> {lock}
        </div>
      )}
      <Selector config={config} tables={tables} first={first} last={last} onChoose={choose} />
      <div className="flex max-w-[1560px] shrink-0 items-start gap-2">
        <OverridesPanel key={`${first}-${last}`} config={config} first={first} last={last} locked={!!lock} />
        <CalibrationPanel key={`c${first}-${last}`} config={config} first={first} last={last} locked={!!lock} onSaved={() => setRevision((n) => n + 1)} />
      </div>
    </section>
  );
}

function Selector(p: {
  config: BasinConfig; tables: CalibrationTable[]; first: number; last: number; onChoose: (a: number, b?: number) => void;
}) {
  const { config, first, last, onChoose } = p;
  const grid = useRef<HTMLDivElement>(null);
  const [anchor, setAnchor] = useState(first);
  const [cursor, setCursor] = useState(first);
  const tables = new Map(p.tables.map((t) => [t.paddle_id, t]));
  const segments = Array.from({ length: config.ethercat.segment_count }, (_, i) => {
    const ids = config.paddles.filter((q) => q.ethercat.segment === i + 1).map((q) => q.id);
    return { number: i + 1, first: Math.min(...ids), last: Math.max(...ids), whole: ids.length > 0 && Math.max(...ids) - Math.min(...ids) === ids.length - 1 };
  }).filter((s) => s.whole);

  const go = (id: number, extend: boolean) => {
    const to = Math.min(Math.max(id, 1), config.paddle_count);
    setCursor(to);
    if (extend) onChoose(anchor, to);
    else { setAnchor(to); onChoose(to); }
  };
  const pick = (a: number, b: number) => { setAnchor(a); setCursor(b); onChoose(a, b); };
  const onKey = (e: React.KeyboardEvent) => {
    const columns = getComputedStyle(grid.current!).gridTemplateColumns.split(' ').length;
    const step = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -columns, ArrowDown: columns }[e.key];
    if (!step) return;
    e.preventDefault();
    const to = Math.min(Math.max(cursor + step, 1), config.paddle_count);
    go(to, e.shiftKey);
    grid.current!.querySelector<HTMLElement>(`[data-id="${to}"]`)?.focus();
  };

  return (
    <section className="panel shrink-0">
      <header className="panel-title">
        <h2>Paddles · {rangeName(first, last)} selected</h2>
        <div className="flex items-center gap-1.5 text-xs">
          {segments.map((s) => (
            <button key={s.number} className="chip" aria-pressed={first === s.first && last === s.last} onClick={() => pick(s.first, s.last)}>
              S{s.number}
            </button>
          ))}
          <button className="chip" aria-pressed={first === 1 && last === config.paddle_count} onClick={() => pick(1, config.paddle_count)}>All</button>
          <label className="ml-2 flex items-center gap-1.5">From
            <input
              className="field w-16!" type="number" min={1} max={config.paddle_count} aria-label="First paddle" value={first}
              onChange={(e) => { const v = Number(e.target.value); pick(v, Math.max(v, last)); }}
            />
          </label>
          <label className="flex items-center gap-1.5">to
            <input
              className="field w-16!" type="number" min={1} max={config.paddle_count} aria-label="Last paddle" value={last}
              onChange={(e) => { const v = Number(e.target.value); pick(Math.min(first, v || 1), v); }}
            />
          </label>
        </div>
      </header>
      <div className="p-3">
        <div
          ref={grid} role="group" aria-label="Paddle selector" data-testid="paddle-grid" onKeyDown={onKey}
          className="grid grid-cols-[repeat(auto-fill,minmax(30px,1fr))] gap-[3px]"
        >
          {config.paddles.map((q) => {
            const table = tables.get(q.id);
            const on = isEnabled(q);
            const limits = Object.keys(q.overrides ?? {}).some((k) => k !== 'enabled');
            const inside = q.id >= first && q.id <= last;
            const facts = [
              on ? null : 'disabled', limits ? 'own limits' : null,
              table ? (table.verified_by ? 'calibration verified' : 'calibration not verified') : null,
            ].filter(Boolean);
            return (
              <button
                key={q.id} data-id={q.id} tabIndex={q.id === Math.min(cursor, config.paddle_count) ? 0 : -1} aria-pressed={inside}
                aria-label={`Paddle ${q.id}${facts.length ? `, ${facts.join(', ')}` : ''}`}
                title={`P${q.id} · segment ${q.ethercat.segment}, axis ${q.ethercat.axis_index}${facts.length ? ` · ${facts.join(' · ')}` : ''}`}
                onClick={(e) => go(q.id, e.shiftKey)}
                className={`num relative h-[22px] short:h-[18px] rounded-sm border text-[10px] ${
                  inside ? 'border-cyan-400 bg-cyan-900 text-white' : 'border-line bg-well text-slate-300 hover:border-cyan-600'
                } ${on ? '' : 'line-through opacity-60'}`}
              >
                {q.id}
                {limits && <span className="absolute left-0.5 top-0.5 size-1.5 bg-amber-400" />}
                {table && <span className={`absolute right-0.5 top-0.5 size-1.5 rounded-full border border-green-400 ${table.verified_by ? 'bg-green-400' : ''}`} />}
              </button>
            );
          })}
        </div>
        <div className="mt-2 flex flex-wrap gap-x-4 text-[11px] text-slate-400">
          <span>Click selects one, Shift+click a range.</span>
          <span className="flex items-center gap-1.5"><span className="size-1.5 bg-amber-400" />Own limits</span>
          <span className="flex items-center gap-1.5"><span className="size-1.5 rounded-full border border-green-400 bg-green-400" />Calibration verified</span>
          <span className="flex items-center gap-1.5"><span className="size-1.5 rounded-full border border-green-400" />Not verified</span>
          <span><s>12</s> Disabled</span>
        </div>
      </div>
    </section>
  );
}

const LIMITS: [LimitKey, string, string][] = [
  ['max_angle_deg', 'Maximum angle', '°'],
  ['max_angular_velocity_deg_s', 'Maximum velocity', '°/s'],
  ['max_angular_acceleration_deg_s2', 'Maximum acceleration', '°/s²'],
];

function OverridesPanel({ config, first, last, locked }: Range & { config: BasinConfig; locked: boolean }) {
  const [draft, setDraft] = useState<Partial<Record<LimitKey, string>>>({});
  const [enabled, setEnabled] = useState<boolean>();
  const [note, setNote] = useState<string | null>(null);
  const recording = useHmi((s) => s.recording !== null);
  const busy = useHmi((s) => s.busy !== null);
  const paddles = config.paddles.slice(first - 1, last);
  const on = paddles.filter(isEnabled).length;
  const mixed = enabled === undefined && on > 0 && on < paddles.length;
  const off = locked || recording || busy;
  const touched = Object.keys(draft).length > 0 || enabled !== undefined;
  const bad = LIMITS.find(([key]) => draft[key]?.trim() && !(Number(draft[key]) > 0));
  const higher = LIMITS.filter(([key]) => Number(draft[key] ?? sharedOverride(paddles, key) ?? 0) > config.paddle_defaults[key]);

  const save = async (overrides: ReturnType<typeof toOverrides>) => {
    let withdrawn = false;
    const done = await command('Save paddle limits', async () => {
      withdrawn = (await api.setOverrides(first, last, overrides)).sign_off_withdrawn;
    });
    if (!done) return;
    setDraft({});
    setEnabled(undefined);
    setNote(
      `Saved for ${rangeName(first, last)} and in use. Run the preflight check again before loading a sea state.` +
        (withdrawn ? ' A limit was raised, so the sign-off (limits_verified) was withdrawn and Live Mode is refused.' : ''),
    );
  };

  return (
    <section className="panel w-[300px] shrink-0" aria-label="Safety overrides">
      <header className="panel-title"><h2>Safety limits · {rangeName(first, last)}</h2></header>
      <div className="space-y-2 p-3">
        <label className="flex items-center justify-between gap-2">
          <span>Enabled{mixed && <span className="text-slate-400"> ({on} of {paddles.length})</span>}</span>
          <input
            type="checkbox" className="size-4 accent-cyan-500" aria-label="Paddle enabled" disabled={off}
            checked={enabled ?? on === paddles.length} ref={(el) => { if (el) el.indeterminate = mixed; }}
            onChange={(e) => { setEnabled(e.target.checked); setNote(null); }}
          />
        </label>
        <p className="text-[11px] text-slate-400">A disabled paddle stays vertical with its drive off. Its neighbours must stay within the neighbour limit of it, which can force lower waves. A fault of its drive still stops the basin.</p>
        {LIMITS.map(([key, name, unit]) => {
          const shared = sharedOverride(paddles, key);
          return (
            <label key={key} className="grid grid-cols-[1fr_118px] items-center gap-2">
              <span>{name} <span className="text-slate-400">[{unit}]</span></span>
              <input
                className="field" type="number" min={0} step="any" disabled={off} aria-label={name}
                value={draft[key] ?? shared ?? ''}
                placeholder={shared === null ? 'mixed' : `${config.paddle_defaults[key]} (default)`}
                onChange={(e) => { setDraft((d) => ({ ...d, [key]: e.target.value })); setNote(null); }}
              />
            </label>
          );
        })}
        <p className="text-[11px] text-slate-400">Empty means the basin default.</p>
        {higher.length > 0 && <p className="text-xs text-amber-200">Above the basin default: {higher.map((l) => l[1].toLowerCase()).join(', ')}. Check it against the mechanical data.</p>}
        {bad && <p role="alert" className="text-xs text-red-300">{bad[1]} must be above 0.</p>}
        {recording && !locked && <p className="text-xs text-amber-200">Stop the recording to change limits.</p>}
        <button className="btn btn-cyan w-full" disabled={off || !touched || !!bad} onClick={() => void save(toOverrides(draft, enabled))}>
          Save for {rangeName(first, last)}
        </button>
        <button
          className="btn btn-plain btn-sm w-full" disabled={off || !paddles.some((p) => p.overrides)}
          onClick={() => void save({ max_angle_deg: null, max_angular_velocity_deg_s: null, max_angular_acceleration_deg_s2: null, enabled: null })}
        >
          Back to defaults
        </button>
        {note && <p role="status" data-testid="overrides-note" className="rounded border border-green-600 bg-green-950/50 p-2 text-xs">{note}</p>}
      </div>
    </section>
  );
}

const day = (iso: string) => new Date(iso).toLocaleString();

function CalibrationPanel({ config, first, last, locked, onSaved }: Range & { config: BasinConfig; locked: boolean; onSaved: () => void }) {
  const [stored, setStored] = useState<PaddleCalibration | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const [rows, setRows] = useState<Row[]>([]);
  const [notes, setNotes] = useState('');
  const [verified, setVerified] = useState(false);
  const [name, setName] = useState('');
  const [message, setMessage] = useState<string | null>(null);
  const busy = useHmi((s) => s.busy !== null);
  const off = locked || busy;
  const maxAngle = largestAngle(config, first, last);
  const problem = rows.length ? tableProblem(rows, maxAngle) : null;
  const { kinematics } = config.ethercat;
  const perDeg = kinematics.type === 'linear' ? (kinematics.counts_per_rad * (kinematics.invert ? -1 : 1) * Math.PI) / 180 : null;

  /** A change to the table is not covered by an earlier verification. */
  const edit = (next: Row[]) => { setRows(next); setVerified(false); setMessage(null); };
  const show = (table: CalibrationTable | null) => {
    edit(table ? toRows(table.angle_deg, table.position_counts) : []);
    setNotes(table?.notes ?? '');
  };
  const load = async () => {
    const data = await api.calibration(first);
    setStored(data);
    return data;
  };
  useEffect(() => {
    let current = true;
    api.calibration(first).then(
      (data) => { if (current) { setStored(data); show(data.active); } },
      (e: Error) => { if (current) setFailure(e.message); },
    );
    return () => { current = false; };
    // The panel is made anew for each selection.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const importCsv = async (file: string, csv: string) => {
    try {
      const table = await api.setCalibration(first, last, { csv, dry_run: true });
      edit(toRows(table.angle_deg, table.position_counts));
      setMessage(`${file} is in the editor. Check the curve, then save.`);
      return null;
    } catch (error) {
      return (error as Error).message;
    }
  };
  const save = async () => {
    const done = await command('Save calibration', () =>
      api.setCalibration(first, last, {
        angle_deg: rows.map((r) => Number(r.angle)),
        position_counts: rows.map((r) => Number(r.counts)),
        notes, verified_by: verified ? name.trim() : null,
      }));
    if (!done) return;
    await load().catch(() => undefined);
    setVerified(false);
    setMessage(`Saved for ${rangeName(first, last)}${verified ? ', verified' : ', not verified'}. Used from the next mode change, change of limits or restart.`);
    onSaved();
  };
  const remove = async () => {
    if (!(await command('Remove calibration', () => api.removeCalibration(first)))) return;
    await load().catch(() => undefined);
    show(null);
    onSaved();
  };
  const exportCsv = () => {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([toCsv(rows)], { type: 'text/csv' }));
    link.download = `calibration_P${first}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  const fromLinear = () => {
    const reach = Math.ceil(maxAngle * 1.1);
    const angles = Array.from({ length: 9 }, (_, i) => +((i / 4 - 1) * reach).toFixed(3));
    edit(toRows(angles, angles.map((a) => Math.round(a * perDeg!))));
  };

  const active = stored?.active ?? null;
  return (
    <section className="panel min-w-0 flex-1" aria-label="Rod-linkage calibration">
      <header className="panel-title">
        <h2>Rod-linkage calibration · {rangeName(first, last)}</h2>
        <span data-testid="calibration-state" className={`text-xs ${active?.verified_by ? 'text-green-300' : 'text-amber-200'}`}>
          {last > first && `P${first}: `}
          {!stored ? '…' : !active ? 'No table, the config’s scaling is used' : active.verified_by ? `Verified by ${active.verified_by}` : 'Table not verified'}
        </span>
      </header>
      <div className="grid grid-cols-[minmax(210px,1fr)_minmax(0,1.5fr)] gap-3 p-3">
        <div className="min-w-0 space-y-2">
          <CsvDrop label="Calibration CSV file" columns="angle_deg, position_counts" disabled={off} onFile={importCsv} />
          <div className="max-h-[260px] overflow-y-auto rounded border border-line">
            <table className="w-full text-xs" data-testid="calibration-rows">
              <thead className="sticky top-0 bg-raised text-slate-300">
                <tr><th className="px-2 py-1 text-left font-normal">Angle [°]</th><th className="px-2 text-left font-normal">Stroke [counts]</th><th /></tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr key={i}>
                    {(['angle', 'counts'] as const).map((key) => (
                      <td key={key} className="p-0.5">
                        <input
                          className="field h-6! text-xs" type="number" step="any" disabled={off} value={r[key]}
                          aria-label={`Row ${i + 1} ${key === 'angle' ? 'angle' : 'stroke'}`}
                          onChange={(e) => edit(rows.map((o, j) => (j === i ? { ...o, [key]: e.target.value } : o)))}
                        />
                      </td>
                    ))}
                    <td className="w-6 text-center">
                      <button aria-label={`Delete row ${i + 1}`} disabled={off} onClick={() => edit(rows.filter((_, j) => j !== i))}>×</button>
                    </td>
                  </tr>
                ))}
                {rows.length === 0 && <tr><td colSpan={3} className="p-2 text-slate-400">No rows. Import a CSV file or add rows.</td></tr>}
              </tbody>
            </table>
          </div>
          <div className="flex flex-wrap gap-1.5">
            <button className="chip" disabled={off || rows.length >= 129} onClick={() => edit([...rows, { angle: '', counts: '' }])}>Add row</button>
            {rows.length === 0 && perDeg !== null && <button className="chip" disabled={off} onClick={fromLinear}>Start from linear scaling</button>}
            <button className="chip" disabled={rows.length === 0} onClick={exportCsv}>Export CSV</button>
            <button className="chip" disabled={off || !active || last > first} onClick={() => void remove()}>Remove table</button>
          </div>
        </div>
        <div className="min-w-0 space-y-2">
          <CurvePreview table={points(rows)} maxAngle={maxAngle} countsPerDeg={perDeg} />
          {problem && <p role="alert" data-testid="table-problem" className="text-xs text-red-300">{problem}</p>}
          {failure && <p role="alert" className="text-xs text-red-300">{failure}</p>}
          <input className="field" aria-label="Calibration notes" placeholder="Notes: instrument, backlash" maxLength={2000} disabled={off} value={notes} onChange={(e) => setNotes(e.target.value)} />
          <div className="flex items-center gap-2">
            <label className="flex shrink-0 items-center gap-1.5">
              <input type="checkbox" className="size-4 accent-green-500" disabled={off} checked={verified} onChange={(e) => setVerified(e.target.checked)} />
              Mark verified
            </label>
            <input className="field" aria-label="Verified by" placeholder="Name of the engineer" maxLength={80} disabled={off || !verified} value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          {verified && last > first && <p className="text-xs text-amber-200">This marks {last - first + 1} paddles as verified with one table. No two linkages are quite the same.</p>}
          <button className="btn btn-cyan w-full" disabled={off || rows.length === 0 || !!problem || (verified && !name.trim())} onClick={() => void save()}>
            Save table for {rangeName(first, last)}
          </button>
          {message && <p role="status" data-testid="calibration-note" className="text-xs text-cyan-200">{message}</p>}
        </div>
        <details className="col-span-2 text-xs" open={!!stored?.history.length}>
          <summary className="cursor-pointer font-semibold">Revision history of P{first} ({stored?.history.length ?? 0})</summary>
          <ul className="mt-1 max-h-32 overflow-y-auto" data-testid="history">
            {stored?.history.map((t) => (
              <li key={t.id} className="flex items-center gap-3 border-t border-line py-1">
                <span className="num whitespace-nowrap">{day(t.created_at)}</span>
                <span className="whitespace-nowrap">{t.angle_deg.length} points</span>
                <span className={`whitespace-nowrap ${t.verified_by ? 'text-green-300' : 'text-amber-200'}`}>{t.verified_by ? `Verified by ${t.verified_by}` : 'Not verified'}</span>
                <span className="min-w-0 flex-1 truncate text-slate-400" title={t.notes}>{t.notes}</span>
                {t.id === active?.id && <strong>In use</strong>}
                <button className="chip" disabled={off} onClick={() => show(t)}>Load</button>
              </li>
            ))}
          </ul>
        </details>
      </div>
    </section>
  );
}
