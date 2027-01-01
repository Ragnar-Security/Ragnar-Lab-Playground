/* Requests to the portal: the one place that calls fetch().
 *
 * Each function returns the JSON answer. Everything else is an ApiError, also
 * an answer with status 200 that says "success": false. So a page needs one
 * try/catch and never looks at a response itself:
 *
 *     try {
 *       const { labs } = await get('/api/labs');
 *     } catch (error) {
 *       if (error.lost) keepWhatIsOnThePage();
 *       else notice(error.message, 'bad');
 *     }
 */

/* A question may be asked again, so the page stops waiting after this time.
 * A change has no limit: the portal may still be working on it. */
const READ_TIMEOUT_MS = 30_000;

/* What a proxy in front of the portal says when the portal did not answer */
const PROXY_STATUSES = [502, 503, 504];

const LOST_MESSAGE = 'The portal did not answer. Check your connection.';

/** What went wrong with a request.
 *
 * - message  a sentence for the person, from the portal where it has sent one
 * - status   the HTTP status; 0 if no answer arrived
 * - body     the JSON answer, or null. Some answers say more than the
 *            message, for example how many machines are in the way.
 * - lost     true if nobody knows what happened: the answer never arrived.
 *            After a change, never call that "failed": it may have worked. */
export class ApiError extends Error {
  constructor(message, { status = 0, body = null, lost = false } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
    this.lost = lost;
  }
}

/* The session is over. After signing in, the person comes back to this page;
 * the portal checks the address. */
function goToSignIn() {
  window.location.assign(`/?next=${encodeURIComponent(window.location.pathname)}`);
}

async function request(method, path, data) {
  const options = { method, headers: { Accept: 'application/json' } };
  if (method === 'GET') {
    options.signal = AbortSignal.timeout(READ_TIMEOUT_MS);
  }
  if (data instanceof FormData) {
    options.body = data;
  } else if (data !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(data);
  }

  let response;
  let text;
  try {
    response = await fetch(path, options);
    text = await response.text();
  } catch {
    throw new ApiError(LOST_MESSAGE, { lost: true });
  }

  const { status } = response;
  let body = null;
  let isJson = true;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    isJson = false;
  }

  /* Something in between has answered, not the portal: its proxy, or the
   * sign-in page of a guest network. */
  if ((response.ok && !isJson) || (body === null && PROXY_STATUSES.includes(status))) {
    throw new ApiError(LOST_MESSAGE, { status, lost: true });
  }
  if (status === 401) goToSignIn();
  if (!response.ok || body?.success === false) {
    const message = body?.error || `The portal answered with an error (${status}).`;
    throw new ApiError(message, { status, body });
  }
  return body;
}

/** Reads something. Gives up after 30 seconds, with `lost` set. An answer
 * without content (status 204) is null. */
export function get(path) {
  return request('GET', path);
}

/** Starts or creates something. `data` is an object, which is sent as JSON, or
 * a FormData, for example with a file. */
export function post(path, data) {
  return request('POST', path, data);
}

/** Replaces something that exists. */
export function put(path, data) {
  return request('PUT', path, data);
}

/** Changes single values of something that exists. */
export function patch(path, data) {
  return request('PATCH', path, data);
}

/** Deletes something. Ask first, with confirmDialog(). */
export function del(path) {
  return request('DELETE', path);
}
