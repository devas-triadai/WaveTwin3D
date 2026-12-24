import { useEffect, useState, type ReactNode } from 'react';
import { DEG } from '../format';
import { api, type CustomKind, type LimitName, type Peak, type Preflight, type Spectrum } from '../protocol/api';
import { loadSeaState, runPreflight, useHmi, useSystemState } from '../state/store';
import { Compass } from './Compass';
import { CsvDrop } from './CsvDrop';
import { Presets } from './Presets';
import { COLUMNS, DEFAULT_FORM, SPECTRA, fromSeaState, isCustom, toSeaState, withHeightsOf, type ModeForm, type SeaForm } from './seaForm';

const LIMITS: Record<LimitName, { name: string; unit: string }> = {
  angle: { name: 'Flap angle', unit: '°' },
  velocity: { name: 'Angular velocity', unit: '°/s' },
  acceleration: { name: 'Angular acceleration', unit: '°/s²' },
  neighbor_difference: { name: 'Neighbour difference', unit: '°' },
};

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="grid grid-cols-[1fr_148px] items-center gap-2">
      <span className="text-slate-300">{label}</span>
      {children}
    </label>
  );
}

function NumberInput(p: { value: string; onChange: (v: string) => void; unit?: string; step?: number; placeholder?: string }) {
  return (
    <span className="relative block">
      <input
        className="field" type="number" step={p.step ?? 0.01} value={p.value} placeholder={p.placeholder}
        onChange={(e) => p.onChange(e.target.value)}
      />
      {p.unit && <span className="pointer-events-none absolute right-7 top-1.5 text-xs text-slate-400">{p.unit}</span>}
    </span>
  );
}

export function SeaStatePanel() {
  const [form, setForm] = useState<SeaForm>(DEFAULT_FORM);
  const config = useHmi((s) => s.config);
  const preflight = useHmi((s) => s.preflight);
  const link = useHmi((s) => s.link);
  const busy = useHmi((s) => s.busy);
  const state = useSystemState();
  const loadable = (state === 'IDLE' || state === 'ARMED') && !busy;

  const update = (change: Partial<SeaForm>) => setForm((f) => ({ ...f, ...change }));
  const bind = (key: 'hs' | 'tp' | 'direction' | 'gamma' | 'spreading' | 'duration' | 'seed' | 'waveScale') => ({
    value: form[key],
    onChange: (v: string) => update({ [key]: v }),
  });
  const regular = form.spectrum === 'regular';
  const bimodal = form.spectrum === 'ochi_hubble';
  const custom = isCustom(form.spectrum) ? form.spectrum : null;
  const file = custom ? form.files[custom] : undefined;
  const outdated = !!preflight && JSON.stringify(preflight.sea) !== JSON.stringify(toSeaState(form));
  const depth = config?.basin.still_water_depth_m;
  const hinge = config?.paddle_defaults.hinge_depth_m;

  const upload = async (kind: CustomKind, name: string, csv: string) => {
    try {
      const data = await api.uploadData(kind, name.slice(0, 120), csv);
      setForm((f) => ({
        ...f,
        files: { ...f.files, [kind]: data },
        waveScale: '1',
        // Rounded down, because the record cannot be played past its end.
        duration: data.summary.duration_s === null ? f.duration : String(Math.floor(data.summary.duration_s * 100) / 100),
      }));
      return null;
    } catch (error) {
      return (error as Error).message;
    }
  };
  // A preset names its file only by id: look up what is in it.
  const unknown = custom && file && !file.summary ? file.id : null;
  useEffect(() => {
    if (!unknown || !custom || link !== 'live') return;
    api.dataset(unknown).then(
      (data) => setForm((f) => (f.files[custom]?.id === data.id ? { ...f, files: { ...f.files, [custom]: { ...data, name: f.files[custom]!.name } } } : f)),
      () => undefined, // the preflight check then says that the file is missing
    );
  }, [unknown, custom, link]);

  const applySafe = async (rejected: Preflight) => {
    const safe = withHeightsOf(form, rejected.rejection!.suggested_sea_state);
    setForm(safe);
    const result = await runPreflight(toSeaState(safe));
    if (result?.accepted && loadable) await loadSeaState(result.preflight_id);
  };

  return (
    <section aria-label="Sea state configuration">
      <header className="panel-title"><h2>Sea State Configuration</h2></header>
      <div className="space-y-1.5 p-3">
        <Presets sea={toSeaState(form)} onLoad={(sea) => setForm((f) => fromSeaState(sea, f))} />
        <div role="group" aria-label="Wave spectrum" className="mb-2.5 grid grid-cols-12 overflow-hidden rounded border border-line">
          {(Object.keys(SPECTRA) as Spectrum[]).map((s, i) => (
            <button
              key={s} aria-pressed={form.spectrum === s} onClick={() => update({ spectrum: s })}
              className={`${i < 4 ? 'col-span-3' : 'col-span-4'} h-8 bg-well text-xs text-slate-300 hover:bg-raised aria-pressed:bg-cyan-900 aria-pressed:font-semibold aria-pressed:text-white`}
            >
              {SPECTRA[s]}
            </button>
          ))}
        </div>
        {custom ? (
          <>
            <CsvDrop
              key={custom} label={custom === 'custom_spectrum' ? 'Spectrum CSV file' : 'Time series CSV file'}
              columns={COLUMNS[custom]} loaded={file?.name} disabled={link !== 'live'}
              onFile={(name, text) => upload(custom, name, text)}
            />
            {file?.summary && (
              <div data-testid="dataset" className="num text-xs text-slate-300">
                Hs {file.summary.hs_m.toFixed(3)} m, Tp {file.summary.tp_s.toFixed(2)} s, {file.summary.rows} rows
                {file.summary.duration_s !== null && `, ${file.summary.duration_s.toFixed(1)} s`}
                {file.summary.notes.map((n) => <span key={n} className="block text-amber-200">{n}</span>)}
              </div>
            )}
            <Row label="Height Scale [×]"><NumberInput {...bind('waveScale')} step={0.01} /></Row>
          </>
        ) : bimodal ? (
          <>
            <ModeRow name="Swell" value={form.swell} onChange={(swell) => update({ swell })} />
            <ModeRow name="Wind sea" value={form.windSea} onChange={(windSea) => update({ windSea })} />
          </>
        ) : (
          <>
            <Row label={regular ? 'Wave Height [H]' : 'Wave Height [Hs]'}><NumberInput {...bind('hs')} unit="m" /></Row>
            <Row label={regular ? 'Wave Period [T]' : 'Wave Period [Tp]'}><NumberInput {...bind('tp')} unit="s" step={0.1} /></Row>
          </>
        )}
        <div className="flex items-center gap-2">
          <label className="flex-1">
            <span className="text-slate-300">Direction [θ]</span>
            <span className="mt-1 block w-[104px]"><NumberInput {...bind('direction')} unit="°" step={1} /></span>
            <span className="mt-1 block text-[11px] text-slate-400">N = into basin, E = +x</span>
          </label>
          <Compass value={Number(form.direction) || 0} onChange={(d) => update({ direction: String(d) })} />
        </div>
        {(form.spectrum === 'jonswap' || form.spectrum === 'tma') && <Row label="Peak Factor [γ]"><NumberInput {...bind('gamma')} step={0.1} /></Row>}
        <Row label="Water Depth [h]"><input className="field" disabled value={depth ? `${depth.toFixed(2)} m` : ''} /></Row>
        <Row label="Hinge Depth [d]"><input className="field" disabled value={hinge ? `${hinge.toFixed(2)} m below SWL` : ''} /></Row>
        <p className="text-right text-[11px] text-slate-400">Depths are fixed by the basin config.</p>
        {!regular && (
          <Row label="Spreading [cos²ˢ, s]"><NumberInput {...bind('spreading')} step={1} placeholder="long-crested" /></Row>
        )}
        <Row label="Correction">
          <select
            aria-label="Correction order" className="field" value={form.correction}
            onChange={(e) => update({ correction: e.target.value as SeaForm['correction'] })}
          >
            <option value="none">1st order (linear)</option>
            <option value="schaffer_2nd_order">2nd order (Schäffer)</option>
          </select>
        </Row>
        <Row label="Duration"><NumberInput {...bind('duration')} unit="s" step={10} /></Row>
        {!regular && <Row label="Random Seed"><NumberInput {...bind('seed')} step={1} /></Row>}

        <button
          className="btn btn-cyan mt-3! w-full" disabled={link !== 'live' || preflight?.running || (!!custom && !file)}
          onClick={() => void runPreflight(toSeaState(form))}
        >
          {preflight?.running ? 'Checking every paddle…' : 'Preflight check'}
        </button>
        {preflight?.error && !outdated && (
          <div role="alert" className="rounded border border-red-500 bg-red-950/60 p-2 text-red-100">
            <strong>Preflight refused.</strong> {preflight.error}
          </div>
        )}
        {preflight?.result && outdated && (
          <p className="text-xs text-amber-200">Settings changed. Run the preflight check again.</p>
        )}
        {preflight?.result && !outdated && (
          <Result result={preflight.result} loadable={loadable} onSafe={applySafe} />
        )}
      </div>
    </section>
  );
}

function ModeRow({ name, value, onChange }: { name: string; value: ModeForm; onChange: (m: ModeForm) => void }) {
  const fields = [['hs', 'Hs [m]', 0.01], ['tp', 'Tp [s]', 0.1], ['shape', 'Shape [λ]', 0.1]] as const;
  return (
    <fieldset className="grid grid-cols-3 gap-2">
      <legend className="text-slate-300">{name}</legend>
      {fields.map(([key, label, step]) => (
        <label key={key} className="text-[11px] text-slate-400">
          {label}
          <input
            className="field text-[13px]" type="number" step={step} value={value[key]}
            onChange={(e) => onChange({ ...value, [key]: e.target.value })}
          />
        </label>
      ))}
    </fieldset>
  );
}

function PeakLine({ name, peak, violated }: { name: LimitName; peak: Peak; violated: boolean }) {
  const { name: title, unit } = LIMITS[name];
  return (
    <li className={violated ? 'text-red-50' : 'text-slate-300'}>
      <div className="flex justify-between gap-2">
        <span className={violated ? 'font-semibold' : ''}>{title}</span>
        <span className="num">
          {(peak.value * DEG).toFixed(2)} / {(peak.limit * DEG).toFixed(2)}{unit}
        </span>
      </div>
      <div className="num text-[11px] opacity-80">
        Paddle {peak.paddle_ids.map((id) => `P${id}`).join(' and ')} at t = {peak.time_s.toFixed(2)} s
      </div>
    </li>
  );
}

const Notes = ({ notes }: { notes: string[] }) => <>{notes.map((n) => <p key={n} className="text-xs text-amber-200">{n}</p>)}</>;

function Result(p: { result: Preflight; loadable: boolean; onSafe: (r: Preflight) => void }) {
  const { result } = p;
  const loaded = useHmi((s) => JSON.stringify(s.status?.sea_state) === JSON.stringify(s.preflight?.sea));
  const peaks = Object.entries(result.peaks) as [LimitName, Peak][];
  if (result.rejection) {
    const { violated, safe_scale_factor } = result.rejection;
    return (
      <div role="alert" data-testid="over-limit" className="space-y-2 rounded border-2 border-red-500 bg-red-950/60 p-2.5">
        <strong className="block text-red-100">OVER LIMIT: sea state rejected</strong>
        <ul className="space-y-1">
          {peaks.filter(([n]) => violated.includes(n)).map(([n, peak]) => <PeakLine key={n} name={n} peak={peak} violated />)}
        </ul>
        <Notes notes={result.notes} />
        <button className="btn btn-soft w-full normal-case!" onClick={() => p.onSafe(result)}>
          Apply Safe Scale Factor (×{safe_scale_factor})
        </button>
        <p className="text-[11px] text-red-100/90">Reduces the wave height, checks it again and loads it. Nothing moves.</p>
      </div>
    );
  }
  return (
    <div data-testid="accepted" className="space-y-2 rounded border border-green-600 bg-green-950/50 p-2.5">
      <strong className="block text-green-200">WITHIN LIMITS (passes up to ×{(Math.floor(result.max_scale * 100) / 100).toFixed(2)})</strong>
      <ul className="space-y-1">{peaks.map(([n, peak]) => <PeakLine key={n} name={n} peak={peak} violated={false} />)}</ul>
      <Notes notes={result.notes} />
      <button className="btn btn-cyan w-full" disabled={!p.loadable || loaded} onClick={() => void loadSeaState(result.preflight_id)}>
        {loaded ? 'Loaded' : 'Load sea state'}
      </button>
    </div>
  );
}
