/* Network map of a game: one zone per network, from the outside to the inside,
 * with the hosts on it and the team that holds each. Plain HTML, so it can be
 * read out and searched; css/pages/koth.css draws the lines.
 *
 * It takes /koth/api/state and draws the networks that are in there, in their
 * order. How many there are and what they are called comes from the portal. */

import { html } from '../core/dom.js';

/* The network that players reach from outside. */
const OUTERMOST = 'entry';

/* More zones than this do not fit side by side: they go below each other. */
const MAX_COLUMNS = 5;

/** How a host's address is shown: its ending if the name of the zone already
 * says the rest, otherwise every address in full. */
function addressOf(box, network) {
  if (box.masked) return 'address hidden';
  const text = network?.subnet
    ? box.addresses[network.key]?.replace(/^.*\./, '.')
    : Object.values(box.addresses).join(', ');
  return text || 'address not known yet';
}

function hostView(box, { network, next, teams, networks }) {
  const team = teams.find((one) => one.id === box.owner_team_id);
  /* While the hosts are hidden, the portal names only one network per host, so
   * nothing leads anywhere. */
  const inward = networks.filter((one) => one !== network && box.networks?.includes(one.key));
  const classes = ['host', !team && 'host--free', inward.includes(next) && 'host--bridge'];
  return html`
    <li class="${classes.filter(Boolean).join(' ')}" ${team && html`data-team="${team.color}"`}>
      <h3>${box.name}</h3>
      <p class="host__address">${addressOf(box, network)}</p>
      <p class="host__team">${team ? team.display_name : 'nobody'}</p>
      ${network && inward.length > 0 && html`<p class="host__leads">leads to ${inward.map((one) => one.name).join(', ')}</p>`}
    </li>`;
}

/** The whole map. `access` says how players get to the first network: "through
 * the vpn". A host stands in its outermost network. Hosts whose networks are
 * not known stand apart at the end, without a line to anything. */
export function mapView(state, access) {
  const { networks, boxes, teams, hidden } = state;
  const zoneOf = (box) => networks.find((network) => box.networks?.includes(network.key));
  const apart = boxes.filter((box) => !zoneOf(box));
  /* With hidden hosts, the map only shows what the team holds, not the way. */
  const hasOutside = !hidden.network_map;
  const columns = networks.length + (hasOutside ? 1 : 0) + (apart.length ? 1 : 0);

  return html`
    <div class="map ${columns > MAX_COLUMNS && 'map--tall'}">
      ${hasOutside && html`
        <div class="zone">
          <h2 class="zone__name">internet</h2>
          <ul class="zone__hosts">
            <li class="host host--free ${networks[0]?.key === OUTERMOST && 'host--bridge'}">
              <h3>all teams</h3><p class="host__address">${access}</p>
            </li>
          </ul>
        </div>`}
      ${networks.map((network, index) => html`
        <div class="zone zone--network">
          <h2 class="zone__name">${network.name} ${network.subnet && html`<small>${network.subnet}</small>`}</h2>
          <ul class="zone__hosts">${boxes.filter((box) => zoneOf(box) === network).map((box) => hostView(
            box, { network, next: networks[index + 1], teams, networks }))}</ul>
        </div>`)}
      ${apart.length > 0 && html`
        <div class="zone">
          <h2 class="zone__name"><span class="visually-hidden">network not known</span></h2>
          <ul class="zone__hosts">${apart.map((box) => hostView(box, { teams, networks }))}</ul>
        </div>`}
    </div>`;
}
