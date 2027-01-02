/* Requests to the portal: the one place that calls fetch().
 *
 * Each function returns the JSON answer. A refusal is an ApiError, also when it
 * came with status 200 and "success": false. So a page never looks at a
 * response itself:
 *
 *     try {
 *       const { labs } = await get('/api/labs', { signal });
 *     } catch (error) {
 *       if (isCancelled(error)) return;            // this page did it
 *       if (error.lost) keepWhatIsOnThePage();
 *       notice(error.message, kindOf(error));      // from connection.js
 *     }
 *
 * A change (post, put, patch, del) is only a success if the portal says so.
 * Anything unclear is `lost`: it may have worked. Nothing here ever sends a
 * change a second time; ask the portal what is true, then let the person
 * decide. */

import { isOffline, noAnswer } from './connection.js';

/* A question can be asked again, so the page stops waiting after this time. */
const READ_TIMEOUT_MS = 30_000;

/* The portal never answers with these; they come from a proxy in front of it. */
const GATEWAY_STATUSES = [502, 504];

const NOT_SENT = 'This device is offline, so nothing was sent.';

function lostMessage(isChange) {
  if (!isChange) return isOffline() ? noAnswer() : `${noAnswer()} Check your connection.`;
  return isOffline()
    ? `${noAnswer()} What you sent may have arrived: look before you try again.`
    : 'The portal did not confirm this. It may have worked: look before you try again.';
}

/** What went wrong with a request.
 *
 * - message  a sentence for the person, from the portal where it has sent one
 * - status   the HTTP status; 0 if no answer arrived
 * - body     the JSON answer, or null. Some answers say more than the
 *            message, for example how many machines are in the way.
 * - lost     true if nobody knows what happened. After a change, never call
 *            that "failed".
 * - unsent   true for a change that was not even sent, because this device is
 *            offline. Nothing has happened then. */
export class ApiError extends Error {
  constructor(message, { status = 0, body = null, lost = false, unsent = false } = {}) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
    this.lost = lost;
    this.unsent = unsent;
  }
}

/** Whether the page itself has cancelled this read, with the signal it gave to
 * get(). Nothing went wrong then, and there is nothing to show. */
export function isCancelled(error) {
  return error.name === 'AbortError';
}

/* The session is over. After signing in, the person comes back to this page;
 * the portal checks the address. Several requests can find out at the same
 * time, and only the first one leaves the page. */
let isLeaving = false;

function goToSignIn() {
  if (isLeaving) return;
  isLeaving = true;
  /* The Back button can bring this page back to life. */
  window.addEventListener('pageshow', () => { isLeaving = false; }, { once: true });
  window.location.assign(`/?next=${encodeURIComponent(window.location.pathname)}`);
}

/* Sends the request and reads the whole answer. Throws an AbortError if the
 * page cancelled, and returns null if no complete answer arrived in time. */
async function exchange(path, options, { signal, timeout }) {
  const controller = new AbortController();
  const stop = () => controller.abort();
  const timer = timeout && setTimeout(stop, timeout);
  signal?.addEventListener('abort', stop);
  if (signal?.aborted) stop();

  let answer = null;
  try {
    const response = await fetch(path, { ...options, signal: controller.signal });
    answer = { status: response.status, isOk: response.ok, text: await response.text() };
  } catch {
    /* Told apart below: cancelled, or no answer. */
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', stop);
  }
  if (signal?.aborted) throw new DOMException('Cancelled by the page', 'AbortError');
  return answer;
}

/* The JSON object in an answer, or null. The portal never sends anything else. */
function parseObject(text) {
  try {
    const value = JSON.parse(text);
    return typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

async function request(method, path, data, { signIn = true, ...limits }) {
  const isChange = method !== 'GET';
  const options = { method, headers: { Accept: 'application/json' } };
  if (data instanceof FormData) {
    options.body = data;
  } else if (data !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(data);
  }

  if (isChange && isOffline()) throw new ApiError(NOT_SENT, { unsent: true });

  const lost = (status) => new ApiError(lostMessage(isChange), { status, lost: true });
  const answer = await exchange(path, options, limits);
  if (!answer) throw lost(0);

  const { status, isOk, text } = answer;
  if (status === 204) return null;
  if (status === 401 && signIn) goToSignIn();

  const body = parseObject(text);
  if (isOk && body && body.success !== false) return body;

  /* A refusal of the portal names its reason. The portal uses 503 for that
   * too, for example while its limits cannot be checked. */
  const isRefusal = body && (isOk || body.error || body.errors) && !GATEWAY_STATUSES.includes(status);
  if (isRefusal || status === 401) {
    const message = typeof body?.error === 'string' ? body.error : `The portal refused this (${status}).`;
    throw new ApiError(message, { status, body });
  }

  /* Not an answer of the portal: a proxy, the sign-in page of a guest network,
   * or the portal broke down in the middle. For a question, the last one is
   * plainly an error; for a change, nobody knows how far it got. */
  if (isChange || isOk || status === 503 || GATEWAY_STATUSES.includes(status)) throw lost(status);
  throw new ApiError(`The portal answered with an error (${status}).`, { status });
}

/** Reads something. An answer without content (status 204) is null. Options:
 *
 * - signal   an AbortSignal, to cancel when the tab is hidden or a newer
 *            question makes this one useless; see isCancelled()
 * - timeout  milliseconds until the answer counts as lost, 30 seconds if not set
 * - signIn   false on pages that work without signing in: status 401 is then
 *            an ordinary refusal and does not lead to the sign-in form */
export function get(path, { timeout = READ_TIMEOUT_MS, ...options } = {}) {
  return request('GET', path, undefined, { timeout, ...options });
}

/** Starts or creates something. `data` is an object, which is sent as JSON, or
 * a FormData, for example with a file. Returns null for status 204. Options,
 * the same for put, patch and del:
 *
 * - timeout  milliseconds until the page stops waiting; none if not set. The
 *            portal goes on working, so the error is `lost`.
 * - signIn   as in get()
 *
 * A change cannot be cancelled, so there is no signal. */
export function post(path, data, { timeout, signIn } = {}) {
  return request('POST', path, data, { timeout, signIn });
}

/** Replaces something that exists. Options as in post(). */
export function put(path, data, { timeout, signIn } = {}) {
  return request('PUT', path, data, { timeout, signIn });
}

/** Changes single values of something that exists. Options as in post(). */
export function patch(path, data, { timeout, signIn } = {}) {
  return request('PATCH', path, data, { timeout, signIn });
}

/** Deletes something. Ask first, with confirmDialog(). Options as in post(). */
export function del(path, { timeout, signIn } = {}) {
  return request('DELETE', path, undefined, { timeout, signIn });
}
