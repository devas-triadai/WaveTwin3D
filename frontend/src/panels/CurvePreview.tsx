import { useState } from 'react';
import type { Point } from './calibration';

const W = 460;
const H = 250;
const M = { left: 62, right: 14, top: 12, bottom: 38 };

export function ticks(low: number, high: number, count: number): number[] {
  const raw = (high - low) / count;
  const unit = 10 ** Math.floor(Math.log10(raw));
  const step = ([1, 2, 5, 10].find((k) => k * unit >= raw) ?? 10) * unit;
  const out = [];
  for (let v = Math.ceil(low / step) * step; v <= high + step * 1e-6; v += step) out.push(Math.abs(v) < step * 1e-6 ? 0 : v);
  return out;
}

const short = (v: number) =>
  Math.abs(v) >= 1e6 ? `${+(v / 1e6).toFixed(2)}M` : Math.abs(v) >= 1e3 ? `${+(v / 1e3).toFixed(1)}k` : String(+v.toFixed(2));

/** Rod stroke, in drive counts, against flap angle. Follows the table as it is edited. */
export function CurvePreview({ table, maxAngle, countsPerDeg }: { table: Point[]; maxAngle: number; countsPerDeg: number | null }) {
  const [hover, setHover] = useState<Point | null>(null);
  const sorted = [...table].sort((a, b) => a.angle - b.angle);
  if (sorted.length < 2) {
    return <p className="grid h-[250px] place-items-center rounded border border-line bg-well p-4 text-center text-slate-400">The curve appears once two rows are filled in.</p>;
  }
  const edge = maxAngle * 1.1;
  const xLow = Math.min(-edge, sorted[0]!.angle);
  const xHigh = Math.max(edge, sorted.at(-1)!.angle);
  const reference = countsPerDeg === null ? [] : [sorted[0]!, sorted.at(-1)!].map((p) => ({ angle: p.angle, counts: p.angle * countsPerDeg }));
  const all = [...sorted, ...reference].map((p) => p.counts);
  const pad = (Math.max(...all) - Math.min(...all)) * 0.05 || 1;
  const yLow = Math.min(...all) - pad;
  const yHigh = Math.max(...all) + pad;
  const x = (a: number) => M.left + ((a - xLow) / (xHigh - xLow)) * (W - M.left - M.right);
  const y = (c: number) => H - M.bottom - ((c - yLow) / (yHigh - yLow)) * (H - M.top - M.bottom);
  const path = (p: Point[]) => p.map((q, i) => `${i ? 'L' : 'M'}${x(q.angle).toFixed(1)} ${y(q.counts).toFixed(1)}`).join('');

  const nearest = (e: React.MouseEvent<SVGSVGElement>) => {
    const box = e.currentTarget.getBoundingClientRect();
    const at = ((e.clientX - box.left) / box.width) * W;
    setHover(sorted.reduce((a, b) => (Math.abs(x(b.angle) - at) < Math.abs(x(a.angle) - at) ? b : a)));
  };

  return (
    <figure>
      <svg
        viewBox={`0 0 ${W} ${H}`} className="w-full rounded border border-line bg-well" role="img" data-testid="curve"
        aria-label={`Rod stroke against flap angle, ${sorted.length} points from ${sorted[0]!.angle}° to ${sorted.at(-1)!.angle}°`}
        onMouseMove={nearest} onMouseLeave={() => setHover(null)}
      >
        <rect x={x(-maxAngle)} width={x(maxAngle) - x(-maxAngle)} y={M.top} height={H - M.top - M.bottom} fill="#1e2935" />
        {ticks(yLow, yHigh, 5).map((v) => (
          <g key={v}>
            <line x1={M.left} x2={W - M.right} y1={y(v)} y2={y(v)} stroke="#2a3745" />
            <text x={M.left - 6} y={y(v)} textAnchor="end" dominantBaseline="middle" fontSize="11" fill="#cbd5e1">{short(v)}</text>
          </g>
        ))}
        {ticks(xLow, xHigh, 7).map((v) => (
          <text key={v} x={x(v)} y={H - M.bottom + 14} textAnchor="middle" fontSize="11" fill="#cbd5e1">{+v.toFixed(2)}°</text>
        ))}
        <text x={(M.left + W - M.right) / 2} y={H - 6} textAnchor="middle" fontSize="11" fill="#94a3b8">Flap angle</text>
        <text transform={`translate(12 ${(M.top + H - M.bottom) / 2}) rotate(-90)`} textAnchor="middle" fontSize="11" fill="#94a3b8">Rod stroke [drive counts]</text>
        {reference.length > 0 && <path d={path(reference)} stroke="#94a3b8" strokeWidth="1.5" strokeDasharray="5 4" fill="none" />}
        <path d={path(sorted)} stroke="#22b8d6" strokeWidth="2" fill="none" strokeLinejoin="round" />
        {sorted.map((p, i) => <circle key={i} cx={x(p.angle)} cy={y(p.counts)} r={p === hover ? 5.5 : 4} fill="#22b8d6" stroke="#0f161e" strokeWidth="2" />)}
      </svg>
      <figcaption className="mt-1 flex flex-wrap items-center gap-x-4 text-[11px] text-slate-300">
        <span className="flex items-center gap-1.5"><span className="h-0.5 w-4 bg-[#22b8d6]" />Table</span>
        {reference.length > 0 && <span className="flex items-center gap-1.5"><span className="w-4 border-t-2 border-dashed border-slate-400" />Linear, from config</span>}
        <span className="flex items-center gap-1.5"><span className="size-2.5 border border-line bg-raised" />Allowed angles</span>
        <span className="num ml-auto" data-testid="curve-value">{hover ? `${hover.angle}° → ${hover.counts.toLocaleString('en')} counts` : ''}</span>
      </figcaption>
    </figure>
  );
}
