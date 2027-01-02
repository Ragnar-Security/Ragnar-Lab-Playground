/* Fills the help for Remote Desktop (templates/partials/rdp_help.html) with the
 * values of one host. shell.js opens the dialog, for every button with
 * data-dialog="rdp-help". Values are written as text, never as markup. */

import { linuxCommand } from '../views/rdp.js';

const dialog = document.getElementById('rdp-help');
const part = (name) => dialog.querySelector(`[data-rdp="${name}"]`);

export function isRdpHelpOpen() {
  return dialog.open;
}

/** Closes the help, because what it says is not true any more. */
export function closeRdpHelp() {
  dialog.close();
  fillRdpHelp({});
}

/** Takes what rdpAccess() in views/rdp.js returns. Before a launch there is no
 * address yet: give { user } only. */
export function fillRdpHelp({ target = null, user = null, command = '' }) {
  part('address').textContent = target ?? 'shown on My labs once the lab runs';
  part('user').textContent = user ?? 'the one your instructor gave you';
  part('copy').hidden = target === null;
  part('target').textContent = target ?? '';
  part('copy-target').dataset.copy = target ?? '';
  part('command').textContent = command;
  part('copy-command').dataset.copy = command;
  const linux = linuxCommand(target, user);
  part('linux').textContent = linux ?? '';
  part('linux').closest('.command').hidden = linux === null;
}
