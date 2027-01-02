/* The network path of a lab: you, the router if there is one, and the hosts.
 *
 * It is drawn from what the portal knows and adds nothing. A line between two
 * stops says "there is a way from here to there", so a stop without a known way
 * stands apart. Used before a launch, while a lab starts, and while it runs. */

import { html } from '../core/dom.js';

/* What people call the networks. A name that is missing here is shown as the
 * portal sends it, so that more networks can come later. */
const NETWORK_NAMES = { entry: 'external', internal: 'internal' };

/** Returns the name of a network for people, or null if it is not known. */
export function networkName(network) {
  return network && (NETWORK_NAMES[network] ?? network);
}

/* The word for each state of a host and its color. `isPending` marks hosts that
 * are not known to run; their frame is dashed. */
const HOST_STATES = {
  waiting: { word: 'waiting', isPending: true },
  starting: { word: 'starting', color: 'warn', isPending: true },
  start_requested: { word: 'start requested', color: 'warn', isPending: true },
  started: { word: 'started', color: 'ok' },
  up: { word: 'up', color: 'ok' },
  failed: { word: 'failed', color: 'bad', isPending: true },
  off: { word: 'off', color: 'warn', isPending: true },
  no_address: { word: 'no address yet', color: 'warn' },
  unknown: { word: 'unknown', color: 'warn', isPending: true },
  broken: { word: 'problem', color: 'bad', isPending: true },
  destroying: { word: 'destroying', color: 'warn', isPending: true },
  gone: { word: 'gone', isPending: true },
  /* Did not start: what became of each host stands in the terminal. */
  ended: { isPending: true },
};

/** Returns { word, color, isPending } for the state of a host. */
export function hostState(state) {
  return HOST_STATES[state] ?? { word: state, isPending: true };
}

/* One host. Its second line is the address if it runs, otherwise its state.
 * Before a launch there is neither, so it names the network. */
function hostBox(name, host, network, isTarget) {
  const { word, color, isPending } = host ? hostState(host.state) : {};
  const variant = isPending ? ' path__host--pending' : isTarget && ' path__host--target';
  let line = null;
  if (host?.state === 'up' && host.address) line = html`<small>${host.address}</small>`;
  else if (word) line = html`<small${color && html` class="${color}"`}>${word}</small>`;
  else if (networkName(network)) line = html`<small>${networkName(network)}</small>`;
  return html`<span class="path__host${variant}">${name}${line}</span>`;
}

function otherBox({ kind, note }) {
  return html`<span class="path__host">${kind}${note && html`<small>${note}</small>`}</span>`;
}

/** Returns the path as a list, or nothing if it is empty.
 *
 * - path   the stops, as the portal sends them with a lab, a job or an offer
 * - hosts  [{ name, state }] with the state of each host, for running labs also
 *          its address; an empty list before a launch */
export function pathView(path, hosts = []) {
  if (!path.length) return html``;
  const byName = new Map(hosts.map((host) => [host.name, host]));
  /* The frame of the first way in is red: a lab begins there. */
  const target = path.flatMap((stop) => stop.hosts ?? []).find((host) => host.entry);

  return html`<ol class="path" aria-label="network path">${path.map((stop) => {
    if (stop.kind !== 'hosts') return html`<li class="path__stop">${otherBox(stop)}</li>`;
    return html`
      <li class="path__stop${!stop.joined && ' path__stop--apart'}">
        ${!stop.joined && html`<span class="visually-hidden">no known way from the stop before:</span>`}
        ${stop.hosts.map((host) =>
          hostBox(host.name, byName.get(host.name), stop.network, host === target))}
      </li>`;
  })}</ol>`;
}
