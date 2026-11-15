import { pathToFileURL } from 'node:url';
const V = process.env.STATIC + '/vendor/';
const map = { preact: 'preact.js', 'preact/hooks': 'preact-hooks.js', htm: 'htm.js',
  '@preact/signals': 'preact-signals.js', '@preact/signals-core': 'signals-core.js' };
export async function resolve(spec, ctx, next) {
  if (map[spec]) return { url: pathToFileURL(V + map[spec]).href, shortCircuit: true };
  return next(spec, ctx);
}
