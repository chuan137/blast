// The JSON request both long-term memory panels make: GET, or POST when there is a payload.
// A refusal throws the server's own words, with the HTTP status on the error.
export async function call(fetcher, url, payload) {
  const options = payload === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  };
  const response = await fetcher(url, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw Object.assign(new Error(body.error || 'Request failed (' + response.status + ')'), { status: response.status });
  }
  return body;
}

export const request = (...args) => fetch(...args);
export const day = (ts) => ts ? new Date(ts * 1000).toISOString().slice(0, 10) : '';
