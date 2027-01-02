/* Sending what changes a lab: a launch from the launch page or from "Try again",
 * also on the page All active labs, and on My labs also extend, destroy and hide. */

import { post } from '../core/api.js';
import { confirmDialog } from '../core/dialog.js';

/* The portal accepts a change at once and works on it afterwards. If it has not
 * answered by then, the answer counts as lost: nobody knows what happened. */
const ANSWER_TIMEOUT_MS = 30_000;

/** Sends `fields` as a form and returns the answer. Errors are those of
 * post(); if error.lost is true, look at the portal, and do not send again. */
export function sendChange(path, fields = {}) {
  const data = new FormData();
  for (const [name, value] of Object.entries(fields)) data.append(name, value);
  return post(path, data, { timeout: ANSWER_TIMEOUT_MS });
}

/** Returns a new name for one launch, for its field request_key. The portal
 * writes it into the job for the person who has sent it. So after a lost answer
 * the page knows which job is its own, and not that of somebody else who has
 * launched the same lab. */
export function newRequestKey() {
  /* Not randomUUID(), which browsers offer over HTTPS only. */
  return [...crypto.getRandomValues(new Uint8Array(16))]
    .map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

/** Sends the form of a launch and returns the answer, which holds the job.
 *
 * If the person's old lab cannot be reached, the portal offers a replacement.
 * Then this asks with the sentence of the portal, and sends the same form with
 * its confirmation, which is good for exactly that question. Returns null if
 * the person does not want it. Errors are those of post(). */
export async function sendLaunch(fields) {
  let form = fields;
  for (;;) {
    try {
      return await sendChange('/create', form);
    } catch (error) {
      if (!error.body?.replacement_available) throw error;
      const isWanted = await confirmDialog({
        title: 'Start a replacement?', text: error.message, action: 'Start the replacement',
      });
      if (!isWanted) return null;
      form = { ...fields, replacement_confirmation: error.body.replacement_confirmation };
    }
  }
}

/** Returns the address of My labs that leads to this job. */
export function addressOfJob(job) {
  return `/labs#job=${encodeURIComponent(job.id)}`;
}
