import { useEffect, useRef } from 'react';

type Draw = (c: CanvasRenderingContext2D, width: number, height: number) => void;

/** A canvas redrawn on every display frame, in CSS pixels at the screen's resolution. */
export function useCanvas(draw: Draw) {
  const ref = useRef<HTMLCanvasElement>(null);
  const latest = useRef(draw);
  useEffect(() => {
    latest.current = draw;
  });
  useEffect(() => {
    const canvas = ref.current!;
    const context = canvas.getContext('2d')!;
    let request = 0;
    const loop = () => {
      request = requestAnimationFrame(loop);
      const { clientWidth: w, clientHeight: h } = canvas;
      if (!w || !h) return;
      const ratio = devicePixelRatio;
      const [pw, ph] = [Math.round(w * ratio), Math.round(h * ratio)];
      if (canvas.width !== pw || canvas.height !== ph) Object.assign(canvas, { width: pw, height: ph });
      context.setTransform(ratio, 0, 0, ratio, 0, 0);
      context.clearRect(0, 0, w, h);
      latest.current(context, w, h);
    };
    loop();
    return () => cancelAnimationFrame(request);
  }, []);
  return ref;
}
