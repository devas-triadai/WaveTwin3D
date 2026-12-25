import { quickStop, showTab, useGate, useHmi, type Tab } from '../state/store';

const TABS: [Tab, string][] = [
  ['preflight', 'Preflight & Spectrum'],
  ['drive', '3D Drive & Digital Twin'],
  ['setup', 'Paddle Setup & Calibration'],
  ['replay', 'Replay Mode'],
];

/** The four views, and the Quick Stop that is within reach on all of them. */
export function TopNav() {
  const tab = useHmi((s) => s.tab);
  const replaying = useHmi((s) => s.replay !== null);
  const recording = useHmi((s) => s.recording !== null);
  const { open } = useGate();
  const badge: Partial<Record<Tab, string>> = {
    drive: replaying ? 'locked' : open ? undefined : 'needs preflight',
    replay: replaying ? 'open' : undefined,
  };
  return (
    <div className="flex shrink-0 items-stretch gap-3">
      <nav role="tablist" aria-label="Main view" className="flex min-w-0 flex-1 gap-1 border-b border-line">
        {TABS.map(([id, name], i) => (
          <button
            key={id} role="tab" aria-selected={tab === id} onClick={() => showTab(id)}
            className="flex items-center gap-2 whitespace-nowrap rounded-t border border-b-0 border-transparent px-3.5 text-slate-300 hover:text-white aria-selected:border-line aria-selected:bg-raised aria-selected:font-semibold aria-selected:text-white aria-selected:shadow-[inset_0_2px_0_var(--color-cyan-400)]"
          >
            <span className="num text-slate-400">{i + 1}</span>
            {name}
            {badge[id] && <span className="rounded border border-line bg-well px-1.5 text-[11px] font-normal text-amber-200">{badge[id]}</span>}
          </button>
        ))}
        {recording && (
          <span className="ml-auto flex items-center gap-1.5 pr-2 text-xs text-slate-300">
            <span className="size-2.5 rounded-full bg-red-500" />Recording
          </span>
        )}
      </nav>
      <p className="max-w-40 self-center text-right text-[11px] leading-tight text-slate-400">Not an emergency stop. Use the hard-wired E-stop for people.</p>
      <button className="btn btn-stop h-11! w-44 shrink-0" data-testid="quick-stop" onClick={() => void quickStop()}>Quick Stop</button>
    </div>
  );
}
