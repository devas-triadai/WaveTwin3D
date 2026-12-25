import { useEffect, type ReactNode } from 'react';
import { api, type CustomKind, type Spectrum } from '../protocol/api';
import { exportPreflight, runPreflight, updateForm, useGate, useHmi } from '../state/store';
import { Compass } from './Compass';
import { CsvDrop } from './CsvDrop';
import { Presets } from './Presets';
import { ABOUT, COLUMNS, SPECTRA, fromSeaState, isCustom, isRandom, toSeaState, type ModeForm, type SeaForm } from './seaForm';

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
  const form = useHmi((s) => s.form);
  const config = useHmi((s) => s.config);
  const preflight = useHmi((s) => s.preflight);
  const link = useHmi((s) => s.link);
  const { passed } = useGate();
  const update = updateForm;
  const bind = (key: 'hs' | 'tp' | 'direction' | 'gamma' | 'spreading' | 'duration' | 'seed' | 'waveScale' | 'bins' | 'sampleRate') => ({
    value: form[key],
    onChange: (v: string) => update({ [key]: v }),
  });
  const regular = form.spectrum === 'regular';
  const bimodal = form.spectrum === 'ochi_hubble';
  const custom = isCustom(form.spectrum) ? form.spectrum : null;
  const file = custom ? form.files[custom] : undefined;
  const random = isRandom(form.spectrum);
  const depth = config?.basin.still_water_depth_m;
  const hinge = config?.paddle_defaults.hinge_depth_m;

  const upload = async (kind: CustomKind, name: string, csv: string) => {
    try {
      const data = await api.uploadData(kind, name.slice(0, 120), csv);
      updateForm((f) => ({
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
      (data) => updateForm((f) => (f.files[custom]?.id === data.id ? { ...f, files: { ...f.files, [custom]: { ...data, name: f.files[custom]!.name } } } : f)),
      () => undefined, // the preflight check then says that the file is missing
    );
  }, [unknown, custom, link]);

  return (
    <section aria-label="Sea state configuration" className="panel w-[352px] shrink-0">
      <header className="panel-title"><h2>Sea State Configuration</h2></header>
      <div className="min-h-0 flex-1 space-y-1.5 overflow-y-auto p-3">
        <Presets sea={toSeaState(form)} onLoad={(sea) => updateForm((f) => fromSeaState(sea, f))} />
        <div role="group" aria-label="Wave spectrum" className="grid grid-cols-4 overflow-hidden rounded border border-line">
          {(Object.keys(SPECTRA) as Spectrum[]).map((s) => (
            <button
              key={s} aria-pressed={form.spectrum === s} onClick={() => update({ spectrum: s })}
              title={ABOUT[s]}
              className="h-8 whitespace-nowrap bg-well text-[11px] text-slate-300 hover:bg-raised aria-pressed:bg-cyan-900 aria-pressed:text-white"
            >
              {SPECTRA[s]}
            </button>
          ))}
        </div>
        <p className="mb-2.5 text-[11px] text-slate-400" data-testid="about-spectrum">{ABOUT[form.spectrum]}</p>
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
        <p className="num text-[11px] text-slate-400">
          Basin config: water depth {depth?.toFixed(2) ?? '–'} m, hinge {hinge?.toFixed(2) ?? '–'} m below still water.
        </p>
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
        <h3 className="border-t border-line pt-2.5 mt-3! font-semibold">Synthesis</h3>
        {random && (
          <>
            <div role="group" aria-label="Synthesis method" className="grid grid-cols-2 overflow-hidden rounded border border-line">
              {([['phase', 'Random-Phase', 'Fixed amplitudes from S(f), random phases'], ['noise', 'White-Noise', 'Gaussian noise shaped to S(f): random amplitudes too']] as const).map(([m, name, about]) => (
                <button
                  key={m} aria-pressed={form.method === m} title={about} onClick={() => update({ method: m })}
                  className="h-8 bg-well text-xs text-slate-300 hover:bg-raised aria-pressed:bg-cyan-900 aria-pressed:font-semibold aria-pressed:text-white"
                >
                  {name}
                </button>
              ))}
            </div>
            <Row label="Frequency Bins"><NumberInput {...bind('bins')} step={64} placeholder="auto" /></Row>
          </>
        )}
        <Row label="Duration"><NumberInput {...bind('duration')} unit="s" step={10} /></Row>
        <Row label="Sample Rate"><NumberInput {...bind('sampleRate')} unit="Hz" step={10} placeholder="drive rate" /></Row>
        {!regular && <Row label="Random Seed"><NumberInput {...bind('seed')} step={1} /></Row>}
        <p className="text-[11px] text-slate-400">Sample rate is for the charts and CSV. The drives always get the config's knot rate.</p>
      </div>
      <div className="grid shrink-0 grid-cols-[1.6fr_1fr] gap-2 border-t border-line bg-raised p-3 short:p-2">
        <button
          className="btn btn-cyan" disabled={link !== 'live' || preflight?.running || (!!custom && !file)}
          onClick={() => void runPreflight(toSeaState(form))}
        >
          {preflight?.running ? 'Checking…' : 'Run Preflight'}
        </button>
        <button
          className="btn btn-plain" disabled={!passed || link !== 'live'}
          title={passed ? 'Elevation and flap command, all samples' : 'Available once the preflight passes'}
          onClick={() => void exportPreflight(preflight!.result!.preflight_id)}
        >
          Export CSV
        </button>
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
