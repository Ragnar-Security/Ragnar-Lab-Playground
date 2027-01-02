/* When no answer comes: the decision what that means, and the words for it.
 *
 * Three things look alike to a program and not to a person, so every page keeps
 * them apart and says them with these sentences:
 *
 *   failed      red. Only if the portal says so: it has refused something, or a
 *               job has ended as failed.
 *   connection  amber. No answer: this device is offline, or the portal did not
 *               answer. What was asked for may have happened all the same, so
 *               it is never called failed or an error.
 *   unknown     amber ("note"). The portal answers again and still cannot show
 *               what became of it. Say what the person can do.
 *
 * kindOf() decides between the first two, for notice() in ui.js. */

/** Whether the browser knows that this device has no connection. If not, it may
 * still have none that leads to the portal. */
export function isOffline() {
  return globalThis.navigator?.onLine === false;
}

/** The first sentence about every missing answer. */
export function noAnswer() {
  return isOffline() ? 'This device is offline.' : 'The portal did not answer.';
}

/** For a change that was sent and got no answer, while the page looks for a sign
 * of it. `what` says what may have happened: "Pivot Lab may have started." */
export function changeUnderCheck(what) {
  return `${noAnswer()} ${what} This page is checking by itself.`;
}

/** For a list that is asked for again and again. `seenAt` is the Date of the
 * last answer, or null if there was none yet. */
export function listUnderCheck(seenAt) {
  return `${noAnswer()} ${seenAt ? `What you see was last seen at ${clockTime(seenAt)}. ` : ''}This page is checking by itself.`;
}

/** Returns the time of day on this device, for example "09:05". */
export function clockTime(date) {
  return [date.getHours(), date.getMinutes()].map((number) => String(number).padStart(2, '0')).join(':');
}

/** Returns 'connection' for an error that only says that no answer came, and
 * 'bad' for everything else:  notice(error.message, kindOf(error)) */
export function kindOf(error) {
  return error.lost || error.unsent ? 'connection' : 'bad';
}
