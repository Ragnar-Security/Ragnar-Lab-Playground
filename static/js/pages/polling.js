/* Asking the portal again and again, as long as somebody can see the page.
 *
 * While the tab is hidden, nothing is asked. When it comes back, or when the
 * device is online again, the page asks at once. After errors it waits longer
 * each time, so that a portal in trouble is not asked by every open tab every
 * two seconds. */

import { get, isCancelled } from '../core/api.js';

/* Pauses after the first, second, third and every later error in a row */
const AFTER_ERRORS_MS = [4000, 8000, 16_000, 30_000];

/** Prepares to ask for `path` again and again. It can be a function that returns
 * the path for the next question. Nothing happens before ask().
 *
 * - timeout  as in get()
 * - take     take(answer) gets each answer
 * - fail     fail(error) is called if there was none
 * - pause    pause() says how many milliseconds to wait after an answer
 *
 * ask() asks at once and goes on from there. It cancels the question that is
 * still open, so an old answer never comes after a newer one. stop() ends it. */
export function repeat(path, { timeout, take, fail = () => {}, pause }) {
  let isOn = false;
  let current = null;
  let timer;
  let errors = 0;

  function cancel() {
    clearTimeout(timer);
    current?.abort();
    current = null;
  }

  async function ask() {
    cancel();
    isOn = true;
    if (document.hidden) return;
    const mine = new AbortController();
    current = mine;
    let answer = null;
    let problem = null;
    try {
      answer = await get(typeof path === 'function' ? path() : path, { signal: mine.signal, timeout });
    } catch (error) {
      if (isCancelled(error)) return;
      problem = error;
    }
    errors = problem ? errors + 1 : 0;
    if (problem) fail(problem);
    else take(answer);
    /* take() may have asked again, or stopped. */
    if (current !== mine) return;
    timer = setTimeout(ask, errors ? AFTER_ERRORS_MS[Math.min(errors, AFTER_ERRORS_MS.length) - 1] : pause());
  }

  document.addEventListener('visibilitychange', () => {
    if (!isOn) return;
    if (document.hidden) cancel();
    else ask();
  });
  /* Going offline is a reason to ask too: the answer that does not come lets
   * the page say at once how things are. */
  for (const change of ['online', 'offline']) {
    window.addEventListener(change, () => {
      errors = 0;
      if (isOn) ask();
    });
  }

  return {
    ask,
    stop() {
      isOn = false;
      cancel();
    },
  };
}
