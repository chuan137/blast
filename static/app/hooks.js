import { useEffect, useState } from 'preact/hooks';

// Re-render the calling component every `ms`, for text that depends on the clock
// ("5m ago"). Components own their text, so nothing outside has to patch the DOM.
export function useTick(ms) {
  const [, setN] = useState(0);
  useEffect(() => {
    if (typeof Worker === 'undefined') return;  // no-op in jsdom (Worker absent); lets Node exit cleanly
    const id = setInterval(() => setN((n) => n + 1), ms);
    return () => clearInterval(id);
  }, [ms]);
}
