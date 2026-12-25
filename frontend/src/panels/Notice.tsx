import { useHmi } from '../state/store';

/** The last refusal, in the backend's own words. Shown on every tab. */
export function Notice() {
  const notice = useHmi((s) => s.notice);
  if (!notice) return null;
  return (
    <div
      role="alert" data-testid="notice"
      className="flex max-h-24 shrink-0 items-start gap-2 overflow-y-auto rounded border border-red-500 bg-red-950/60 px-3 py-1.5"
    >
      <p className="flex-1 break-words"><strong className="mr-2">{notice.title}</strong>{notice.text}</p>
      <button aria-label="Dismiss message" className="px-1 text-sm" onClick={() => useHmi.setState({ notice: null })}>×</button>
    </div>
  );
}
