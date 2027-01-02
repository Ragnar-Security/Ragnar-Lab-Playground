/* Sending a launch: the launch page does it, and "Try again" on My labs. */

import { post } from '../core/api.js';
import { confirmDialog } from '../core/dialog.js';

/** Returns an object as form fields, which is what the portal expects for
 * launching, extending and destroying. */
export function formData(fields) {
  const data = new FormData();
  for (const [name, value] of Object.entries(fields)) data.append(name, value);
  return data;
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
      return await post('/create', formData(form));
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
