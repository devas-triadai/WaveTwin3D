import { useEffect, useRef, useState, type ReactNode } from 'react';
import { ticks } from './CurvePreview';

const M = { left: 58, right: 16, top: 10, bottom: 34 };
const LINE = '#22b8d6';
const INK = '#cbd5e1';
const MUTED = '#94a3b8';
const GRID = '#2a3745';
const LIMIT = '#f2c230';

interface Props {
  title: string;
  note?: ReactNode;
  testId: string;
  x: number[];
  y: number[];
  xLabel: string;
  yLabel: string;
  /** The value under the pointer, shown in the title row. */
  read: (x: number, y: number) => string;
  limit?: number; // dashed lines at ± this value
  mark?: { x: number; label: string };
  empty: string; // shown instead of a curve when there are no points
  faded?: boolean;
}

/** One series on a canvas, redrawn only when its data, size or pointer changes. */
export function WaveChart(p: Props) {
  const ref = useRef<HTMLCanvasElement>(null);
  const [size, setSize] = useState({ w: 0, h: 0, ratio: 1 });
  const [hover, setHover] = useState<number | null>(null);
  const { x, y, limit, mark } = p;
  const at = hover !== null && hover < x.length ? hover : null;

  useEffect(() => {
    const canvas = ref.current!;
    const observer = new ResizeObserver(() =>
      setSize({ w: canvas.clientWidth, h: canvas.clientHeight, ratio: devicePixelRatio }));
    observer.observe(canvas);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const canvas = ref.current!;
    const { w: width, h: height, ratio } = size;
    if (!width || !height) return;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const c = canvas.getContext('2d')!;
    c.setTransform(ratio, 0, 0, ratio, 0, 0);
    if (x.length < 2) return;
    const w = width - M.left - M.right;
    const h = height - M.top - M.bottom;
    const [x0, x1] = [x[0]!, x.at(-1)!];
    let low = Math.min(0, ...y, -(limit ?? 0));
    let high = Math.max(0, ...y, limit ?? 0);
    if (low === high) high = 1;
    if (low < 0) low *= 1.08;
    high *= 1.08;
    const px = (v: number) => M.left + ((v - x0) / (x1 - x0)) * w;
    const py = (v: number) => M.top + ((high - v) / (high - low)) * h;
    const line = (ax: number, ay: number, bx: number, by: number, color: string, dash: number[] = []) => {
      c.strokeStyle = color;
      c.setLineDash(dash);
      c.beginPath();
      c.moveTo(ax, ay);
      c.lineTo(bx, by);
      c.stroke();
      c.setLineDash([]);
    };

    c.font = '11px Inter, sans-serif';
    c.lineWidth = 1;
    c.textBaseline = 'middle';
    c.textAlign = 'right';
    for (const v of ticks(low, high, Math.max(5, Math.round(h / 28)))) {
      line(M.left, py(v), M.left + w, py(v), v === 0 ? '#5b6b7c' : GRID);
      c.fillStyle = INK;
      c.fillText(String(+v.toPrecision(4)), M.left - 7, py(v));
    }
    c.textAlign = 'center';
    c.fillStyle = INK;
    for (const v of ticks(x0, x1, Math.max(3, Math.round(w / 90)))) {
      line(px(v), M.top + h, px(v), M.top + h + 4, MUTED);
      c.fillText(String(+v.toPrecision(5)), px(v), M.top + h + 12);
    }
    c.fillStyle = MUTED;
    c.fillText(p.xLabel, M.left + w / 2, height - 7);
    c.save();
    c.translate(11, M.top + h / 2);
    c.rotate(-Math.PI / 2);
    c.fillText(p.yLabel, 0, 0);
    c.restore();

    c.save();
    c.beginPath();
    c.rect(M.left, M.top, w, h);
    c.clip();
    c.strokeStyle = LINE;
    c.lineWidth = x.length > w ? 1.25 : 2;
    c.lineJoin = 'round';
    c.beginPath();
    x.forEach((v, i) => c.lineTo(px(v), py(y[i]!)));
    c.stroke();
    c.restore();

    c.lineWidth = 1;
    if (limit) {
      for (const v of [limit, -limit]) line(M.left, py(v), M.left + w, py(v), LIMIT, [6, 4]);
    }
    if (mark && mark.x >= x0 && mark.x <= x1) {
      line(px(mark.x), M.top, px(mark.x), M.top + h, MUTED, [3, 4]);
      c.fillStyle = INK;
      c.textAlign = 'left';
      c.fillText(mark.label, px(mark.x) + 6, M.top + h - 10); // under the peak, clear of the curve
    }
    if (at !== null) {
      const [hx, hy] = [px(x[at]!), py(y[at]!)];
      line(hx, M.top, hx, M.top + h, MUTED);
      c.fillStyle = LINE;
      c.strokeStyle = '#0f161e';
      c.lineWidth = 2;
      c.beginPath();
      c.arc(hx, hy, 4.5, 0, 2 * Math.PI);
      c.fill();
      c.stroke();
    }
  }, [x, y, limit, mark?.x, mark?.label, p.xLabel, p.yLabel, size, at]);

  const move = (e: React.MouseEvent<HTMLCanvasElement>) => {
    if (x.length < 2) return;
    const box = e.currentTarget.getBoundingClientRect();
    const share = (e.clientX - box.left - M.left) / (box.width - M.left - M.right);
    const target = x[0]! + share * (x.at(-1)! - x[0]!);
    let [a, b] = [0, x.length - 1];
    while (b - a > 1) {
      const middle = (a + b) >> 1;
      if (x[middle]! < target) a = middle;
      else b = middle;
    }
    setHover(target - x[a]! < x[b]! - target ? a : b);
  };

  return (
    <section className="panel min-h-[150px] flex-1 short:min-h-[108px]" aria-label={p.title}>
      <header className="panel-title py-1!">
        <h2 className="normal-case!">{p.title}</h2>
        <span className="num truncate text-xs text-slate-300" data-testid={`${p.testId}-value`}>
          {at !== null ? p.read(x[at]!, y[at]!) : p.note}
        </span>
      </header>
      <div className="relative min-h-0 flex-1 bg-well">
        <canvas
          ref={ref} data-testid={p.testId} data-points={x.length} role="img"
          aria-label={x.length > 1 ? `${p.title}, ${x.length} points. Export CSV gives the values.` : p.empty}
          className={`absolute inset-0 size-full ${p.faded ? 'opacity-35' : ''}`}
          onMouseMove={move} onMouseLeave={() => setHover(null)}
        />
        {x.length < 2 && (
          <p className="pointer-events-none absolute inset-0 grid place-items-center p-4 text-center text-slate-400">{p.empty}</p>
        )}
      </div>
    </section>
  );
}
