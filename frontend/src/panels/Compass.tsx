import type { PointerEvent } from 'react';

/** Travel direction seen from above: N is the wall normal, into the basin; E is +x. */
export function Compass({ value, onChange }: { value: number; onChange: (deg: number) => void }) {
  const point = (e: PointerEvent<SVGSVGElement>) => {
    if (e.type === 'pointermove' && !(e.buttons & 1)) return;
    if (e.type === 'pointerdown') e.currentTarget.setPointerCapture(e.pointerId);
    const box = e.currentTarget.getBoundingClientRect();
    const x = e.clientX - box.left - box.width / 2;
    const y = box.top + box.height / 2 - e.clientY;
    if (Math.hypot(x, y) > 4) onChange(Math.round((Math.atan2(x, y) * 180) / Math.PI));
  };
  return (
    <svg
      viewBox="-50 -50 100 100" className="size-[92px] shrink-0 cursor-pointer touch-none"
      role="slider" tabIndex={0} aria-label="Wave direction" aria-valuemin={-180} aria-valuemax={180}
      aria-valuenow={value} onPointerDown={point} onPointerMove={point}
      onKeyDown={(e) => {
        const step = { ArrowLeft: -1, ArrowDown: -1, ArrowRight: 1, ArrowUp: 1 }[e.key];
        if (!step) return;
        e.preventDefault();
        onChange(Math.min(Math.max(value + step, -180), 180));
      }}
    >
      <circle r="33" className="fill-well stroke-slate-500" strokeWidth="2" />
      {Array.from({ length: 12 }, (_, i) => (
        <line key={i} y1="-32" y2={i % 3 ? -28 : -25} className="stroke-slate-400" strokeWidth="1.5" transform={`rotate(${i * 30})`} />
      ))}
      {([['N', 0, -38], ['E', 42, 4], ['S', 0, 47], ['W', -42, 4]] as const).map(([t, x, y]) => (
        <text key={t} x={x} y={y} textAnchor="middle" className="fill-slate-400 text-[11px]">{t}</text>
      ))}
      <g transform={`rotate(${value})`} className="fill-cyan-400 stroke-cyan-400">
        <line y1="10" y2="-20" strokeWidth="2.5" />
        <path d="M0-29 5-18-5-18z" stroke="none" />
      </g>
    </svg>
  );
}
