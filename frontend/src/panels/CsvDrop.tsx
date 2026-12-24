import { useRef, useState } from 'react';

const MAX_BYTES = 10_000_000;

/** Drop a CSV file here, or click to choose one. The backend judges its content. */
export function CsvDrop(p: {
  label: string;
  columns: string;
  loaded?: string | null;
  disabled?: boolean;
  onFile: (name: string, text: string) => Promise<string | null>; // an error to show, or null
}) {
  const input = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const locked = p.disabled || busy;

  const take = async (files: FileList | null) => {
    const file = files?.[0];
    if (!file || locked) return;
    if (files.length > 1) return setError('Drop one file at a time.');
    if (!/\.(csv|txt)$/i.test(file.name)) return setError(`${file.name} is not a .csv file.`);
    if (file.size > MAX_BYTES) return setError(`${file.name} is larger than 10 MB.`);
    setBusy(true);
    setError(null);
    try {
      const problem = await p.onFile(file.name, await file.text());
      setError(problem && `${file.name}: ${problem}`);
    } catch {
      setError(`${file.name} could not be read.`);
    }
    setBusy(false);
  };

  return (
    <div className="space-y-1.5">
      <button
        type="button" aria-label={p.label} disabled={locked}
        className={`w-full rounded border border-dashed px-2 py-2.5 text-center text-xs disabled:text-slate-500 ${
          over && !locked ? 'border-cyan-400 bg-cyan-950' : 'border-slate-500 bg-well enabled:hover:border-cyan-500'
        }`}
        onClick={() => input.current?.click()}
        onDragOver={(e) => { e.preventDefault(); setOver(true); }}
        onDragLeave={() => setOver(false)}
        onDrop={(e) => { e.preventDefault(); setOver(false); void take(e.dataTransfer.files); }}
      >
        <strong className="block break-all">{busy ? 'Checking the file…' : (p.loaded ?? 'Drop a CSV file, or click to choose')}</strong>
        <span className="text-[11px] text-slate-400">{p.loaded && !busy ? 'Drop another file to replace it' : `Columns: ${p.columns}`}</span>
      </button>
      <input
        ref={input} type="file" disabled={locked} accept=".csv,.txt,text/csv" className="hidden" tabIndex={-1} aria-hidden
        onChange={(e) => { void take(e.target.files).then(() => { if (input.current) input.current.value = ''; }); }}
      />
      {error && <p role="alert" className="break-words rounded border border-red-500 bg-red-950/60 p-2 text-xs text-red-100">{error}</p>}
    </div>
  );
}
