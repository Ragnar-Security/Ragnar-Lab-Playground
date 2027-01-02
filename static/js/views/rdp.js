/* Remote Desktop: what a person needs to open the Windows desktop of a host. */

import { shellQuote } from './shell.js';

const IPV4 = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
const CONTROL_CHARACTER = /[\x00-\x1f\x7f]/;
const RDP_PORT = 3389;

/** What a person needs to open the desktop of a host, or null if the host has
 * none or its address is not known or hidden. Otherwise
 *
 * - target   the address, with the port if it is an unusual one
 * - user     the user name, or null if nobody has said it
 * - command  the line for the Run box of Windows
 * - file     the content of an .rdp file
 *
 * or { problem }, a sentence, if a value could add a line of its own to the
 * file, or cannot be an address. */
export function rdpAccess(host) {
  const { connect, address, masked } = host;
  if (connect?.protocol !== 'rdp' || !address || masked) return null;
  const { port, username } = connect;
  if ([address, port, username].some((value) => CONTROL_CHARACTER.test(value ?? ''))) {
    return { problem: 'No .rdp file: the login of this machine holds a character that is not allowed.' };
  }
  if (!IPV4.test(address)) return { problem: 'No .rdp file: this address cannot be used.' };
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    return { problem: 'No .rdp file: the port of this machine is not valid.' };
  }
  const target = port === RDP_PORT ? address : `${address}:${port}`;
  return {
    target,
    user: username,
    command: `mstsc /v:${target}`,
    file: [
      `full address:s:${target}`,
      ...(username ? [`username:s:${username}`] : []),
      /* The lab is deleted when its time is up. With the drives of the
       * person's own computer in it, work can be copied out. */
      'redirectdrives:i:1',
      'audiomode:i:2',
      'authentication level:i:2',
      'screen mode id:i:2',
    ].join('\r\n'),
  };
}

/** Returns the command for FreeRDP on Linux, with placeholders for what is not
 * known, or null if a value cannot stand in a command. */
export function linuxCommand(target, user) {
  const [userWord, targetWord] = [shellQuote(user ?? 'USER'), shellQuote(target ?? 'ADDRESS')];
  if (userWord === null || targetWord === null) return null;
  return `xfreerdp3 /u:${userWord} /v:${targetWord} /dynamic-resolution +clipboard`;
}
