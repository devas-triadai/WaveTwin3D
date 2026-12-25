import { DEG } from '../format';
import type { LimitName, Peak, Preflight } from '../protocol/api';
import { approvePreflight, runPreflight, showTab, updateForm, useGate, useHmi, useReplaying, useSystemState } from '../state/store';
import { SeaStatePanel } from './SeaStatePanel';
import { describeSea, toSeaState, withHeightsOf } from './seaForm';
import { WaveChart } from './WaveChart';

const LIMITS: Record<LimitName, { name: string; unit: string }> = {
  angle: { name: 'Flap angle', unit: '°' },
  velocity: { name: 'Angular velocity', unit: '°/s' },
  acceleration: { name: 'Angular acceleration', unit: '°/s²' },
  neighbor_difference: { name: 'Neighbour difference', unit: '°' },
};
const NONE: number[] = [];

/** Choose a sea state, inspect it, and approve it for the drive view. */
export function PreflightTab() {
  return (
    <div className="flex min-h-0 flex-1 gap-2">
      <SeaStatePanel />
      <div className="flex min-w-0 flex-1 flex-col gap-2">
        <div className="flex min-h-0 flex-1 flex-col gap-2 overflow-y-auto">
          <Verdict />
          <Metrics />
          <Charts />
        </div>
        <ApproveBar />
      </div>
    </div>
  );
}

/** Why the settings cannot run, with the way out. Nothing here when they can. */
function Verdict() {
  const preflight = useHmi((s) => s.preflight);
  const { outdated } = useGate();
  if (outdated || !preflight) return null;
  if (preflight.error) {
    return (
      <div role="alert" className="shrink-0 rounded border border-red-500 bg-red-950/60 px-3 py-2 text-red-100">
        <strong>Preflight refused.</strong> {preflight.error}
      </div>
    );
  }
  const rejection = preflight.result?.rejection;
  if (!rejection) return null;
  const applySafe = () => {
    const safe = withHeightsOf(useHmi.getState().form, rejection.suggested_sea_state);
    updateForm(safe);
    void runPreflight(toSeaState(safe));
  };
  return (
    <div role="alert" data-testid="over-limit" className="flex shrink-0 items-center gap-4 rounded border-2 border-red-500 bg-red-950/60 px-3 py-2">
      <div className="min-w-0 flex-1">
        <strong className="text-red-100">OVER LIMIT: sea state rejected</strong>
        <ul className="mt-1 flex flex-wrap gap-x-6 gap-y-1">
          {rejection.violated.map((name) => <PeakLine key={name} name={name} peak={preflight.result!.peaks[name]!} violated />)}
        </ul>
      </div>
      <div className="w-64 shrink-0">
        <button className="btn btn-soft w-full normal-case!" onClick={applySafe}>
          Apply Safe Scale Factor (×{rejection.safe_scale_factor})
        </button>
        <p className="mt-1 text-center text-[11px] text-red-100/90">Reduces the wave height and checks again.</p>
      </div>
    </div>
  );
}

function PeakLine({ name, peak, violated }: { name: LimitName; peak: Peak; violated?: boolean }) {
  const { name: title, unit } = LIMITS[name];
  return (
    <li className={violated ? 'text-red-50' : 'text-slate-300'}>
      <div className="flex gap-2 whitespace-nowrap">
        <span className="text-slate-400">{title}</span>
        <span className="num font-semibold">{(peak.value * DEG).toFixed(2)} / {(peak.limit * DEG).toFixed(2)}{unit}</span>
      </div>
      <div className="num text-[11px] opacity-80">
        {peak.paddle_ids.map((id) => `P${id}`).join(' and ')} at t = {peak.time_s.toFixed(2)} s
      </div>
    </li>
  );
}

function Metrics() {
  const preflight = useHmi((s) => s.preflight);
  const { outdated } = useGate();
  const m = preflight?.result?.metrics;
  const sea = preflight?.sea;
  const cards: [string, string | undefined, string, string][] = [
    ['Calculated Hs', m?.calculated_hs_m.toFixed(4), 'm',
      sea?.spectrum === 'regular' ? '4σ of the record: 1.41 × H for a regular wave' : sea?.hs_m ? `4σ of the record. Requested ${sea.hs_m} m` : '4σ of the record'],
    ['Peak Period Tp', m?.peak_period_s.toFixed(3), 's', m ? `${(1 / m.peak_period_s).toFixed(3)} Hz` : ''],
    ['Record Length', m?.sample_count.toLocaleString('en'), 'samples', m ? `${((m.sample_count - 1) * m.dt_s).toFixed(1)} s` : ''],
    ['Sampling Interval dt', m?.dt_s.toFixed(4), 's', m ? `${+(1 / m.dt_s).toFixed(2)} Hz` : ''],
  ];
  return (
    <dl data-testid="metrics" className={`grid shrink-0 grid-cols-4 gap-2 ${outdated ? 'opacity-45' : ''}`}>
      {cards.map(([label, value, unit, detail]) => (
        <div key={label} className="panel px-3 py-2 short:py-1">
          <dt className="text-xs text-slate-400">{label}</dt>
          <dd className="num text-xl font-semibold short:text-lg">
            {value ?? '–'}{value && <span className="ml-1 text-xs font-normal text-slate-300">{unit}</span>}
          </dd>
          <dd className="min-h-4 truncate text-[11px] text-slate-400" title={detail}>{detail}</dd>
        </div>
      ))}
    </dl>
  );
}

function Charts() {
  const preflight = useHmi((s) => s.preflight);
  const { outdated } = useGate();
  const r: Preflight | undefined = preflight?.result;
  const regular = preflight?.sea.spectrum === 'regular';
  const fromRecord = preflight?.sea.spectrum === 'custom_time_series';
  const wait = preflight?.running ? 'Synthesising the record and checking every paddle…' : 'Run Preflight to see this chart.';
  const paddle = r ? `P${r.preview_paddle_id}` : '';
  return (
    <>
      <WaveChart
        title="Wave Elevation η(t)" testId="chart-eta" faded={outdated} empty={wait}
        note="Free surface at the centre of the main wall"
        x={r?.preview_time_s ?? NONE} y={r?.preview_eta_m ?? NONE} xLabel="Time [s]" yLabel="η [m]"
        read={(t, v) => `t = ${t.toFixed(2)} s   η = ${v.toFixed(4)} m`}
      />
      <WaveChart
        title={fromRecord ? 'Spectrum S(f) of the uploaded record' : 'Target Spectrum S(f)'} testId="chart-spectrum" faded={outdated}
        empty={r && regular ? 'A regular wave has a single frequency, so it has no spectral density.' : wait}
        note={r && !regular ? 'Over the frequencies the paddles make' : ''}
        x={r?.preview_freq_hz ?? NONE} y={r?.preview_spectrum_m2_hz ?? NONE} xLabel="Frequency [Hz]" yLabel="S(f) [m²/Hz]"
        mark={r && { x: 1 / r.metrics.peak_period_s, label: `Tp ${r.metrics.peak_period_s.toFixed(2)} s` }}
        read={(f, v) => `f = ${f.toFixed(3)} Hz   S = ${v.toPrecision(4)} m²/Hz`}
      />
      <WaveChart
        title={`Validated Flap Command θ(t)${paddle && ` · ${paddle}, highest load`}`} testId="chart-angle" faded={outdated} empty={wait}
        note="Raised-hinge Biésel transfer function, not a flat gain. Dashed: angle limit"
        x={r?.preview_time_s ?? NONE} y={r?.preview_paddle_angle_deg ?? NONE} xLabel="Time [s]" yLabel="θ [°]"
        limit={r?.peaks.angle && r.peaks.angle.limit * DEG}
        read={(t, v) => `t = ${t.toFixed(2)} s   θ = ${v.toFixed(3)}°`}
      />
    </>
  );
}

function ApproveBar() {
  const preflight = useHmi((s) => s.preflight);
  const loadedSea = useHmi((s) => s.status?.sea_state ?? null);
  const busy = useHmi((s) => s.busy !== null);
  const state = useSystemState();
  const replaying = useReplaying();
  const { outdated, passed, approved, open } = useGate();
  const result = preflight?.result;
  const loadable = (state === 'IDLE' || state === 'ARMED') && !busy;
  const done = approved && !outdated;

  let title = 'Preflight not run';
  let text = 'Run the preflight, then inspect the charts.';
  if (preflight?.running) {
    [title, text] = ['Preflight running', 'Checking every paddle against every limit.'];
  } else if (outdated) {
    [title, text] = ['Settings changed', 'These results belong to other settings. Run the preflight again.'];
  } else if (done) {
    [title, text] = ['APPROVED', 'This sea state is loaded. Arm and Start are on the 3D Drive tab.'];
  } else if (passed) {
    title = `WITHIN LIMITS (passes up to ×${(Math.floor(result!.max_scale * 100) / 100).toFixed(2)})`;
    text = loadable ? 'Inspect the charts, then approve. Approving loads the sea state and moves nothing.'
      : replaying ? 'Exit Replay Mode to approve.' : busy ? 'Another command is in progress.' : `The system is ${state ?? 'not connected'}. A sea state can be loaded only in IDLE or ARMED.`;
  } else if (preflight) {
    [title, text] = ['Not approved', 'Only a sea state within all limits can go to the 3D Drive.'];
  }
  const peaks = Object.entries(result?.peaks ?? {}) as [LimitName, Peak][];

  return (
    <section
      aria-label="Approval" data-testid={passed ? 'accepted' : 'not-accepted'}
      className={`flex shrink-0 items-center gap-4 rounded-md border px-3 py-2.5 short:py-1.5 ${passed ? 'border-green-600 bg-green-950/50' : 'border-line bg-panel'}`}
    >
      <div className="min-w-0 flex-1 space-y-1">
        <p aria-live="polite">
          <strong className={passed ? 'text-green-200' : 'text-slate-100'} data-testid="verdict">{title}</strong>
          <span className="ml-2 text-xs text-slate-300">{text}</span>
        </p>
        {passed && (
          <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
            {peaks.map(([name, peak]) => <PeakLine key={name} name={name} peak={peak} />)}
          </ul>
        )}
        {!outdated && result?.notes.map((n) => <p key={n} className="text-xs text-amber-200">{n}</p>)}
        {open && !done && loadedSea && (
          <p className="text-xs text-amber-200">Still loaded from an earlier approval: {describeSea(loadedSea)}</p>
        )}
      </div>
      {done ? (
        <button className="btn btn-go h-12! shrink-0 px-5! text-sm! normal-case!" onClick={() => showTab('drive')}>Open 3D Drive →</button>
      ) : (
        <button
          className="btn btn-go h-12! shrink-0 px-5! text-sm! normal-case!" disabled={!passed || !loadable}
          onClick={() => void approvePreflight(result!.preflight_id)}
        >
          Approve Preflight & Proceed to 3D Drive →
        </button>
      )}
    </section>
  );
}
