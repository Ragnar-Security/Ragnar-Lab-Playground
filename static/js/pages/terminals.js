/* Terminals: keeps the lines of each lab, and lets a person read them while more
 * are added. Used by My labs and by the machines page; views/terminal.js writes
 * the markup.
 *
 * Lines are only ever added at the end. The portal sends each of them once, with
 * a number, and is asked for what is new only. */

import { clockTime, isOffline } from '../core/connection.js';
import { copyText } from '../core/ui.js';

/* The names of more boxes do not fit into an address. Those that are left out
 * are sent in full, which changes nothing. */
const MAX_NAMED = 40;

/** Returns the terminals of one page:
 *
 * - address(path)  `path` with what the page has already, so that the portal
 *                  leaves it out
 * - take(answer)   takes the `terminals` of an answer. One that is not in it was
 *                  hidden or is over, and leaves the page.
 * - expect(job)    makes an empty one for a job that has just begun
 * - lose()         the portal does not answer. Writes that once into each one in
 *                  which something can still happen. The next answer writes that
 *                  the connection is back. These lines are only on this page.
 * - list()         all of them in the order of the portal, each with its `lines` */
export function keepTerminals() {
  let boxes = new Map();
  let isLost = false;
  let pageLines = 0;

  function write(box, kind, text) {
    pageLines += 1;
    box.lines.push({ key: `page-${pageLines}`, kind, text });
  }

  function add({ lines: news, ...facts }) {
    const box = { lines: [], last: 0, ...boxes.get(facts.id), ...facts };
    if (box.isLost) {
      write(box, 'ok', `connected again at ${clockTime(new Date())}`);
      box.isLost = false;
    }
    for (const line of news) {
      if (line.n <= box.last) continue;
      box.lines.push({ ...line, key: line.n });
      box.last = line.n;
    }
    return box;
  }

  return {
    address(path) {
      const known = [...boxes.values()].filter((box) => box.last > 0).slice(0, MAX_NAMED)
        .map((box) => `after=${encodeURIComponent(`${box.id}:${box.last}`)}`);
      return known.length ? `${path}${path.includes('?') ? '&' : '?'}${known.join('&')}` : path;
    },

    take(answer) {
      isLost = false;
      boxes = new Map(answer.map((one) => [one.id, add(one)]));
    },

    expect({ terminal: id, launch, lab, group }) {
      if (boxes.has(id)) return;
      const box = { id, launch, lab, group, ended: false, can_hide: false, lines: [], last: 0 };
      boxes = new Map([[id, box], ...boxes]);
    },

    lose() {
      if (isLost) return;
      isLost = true;
      for (const box of boxes.values()) {
        if (box.ended) continue;
        box.isLost = true;
        write(box, 'connection', `${isOffline() ? 'this device is offline' : 'the portal does not answer'
        } since ${clockTime(new Date())}; this page is checking by itself`);
      }
    },

    list: () => [...boxes.values()],
  };
}


/* Following the text ====================================================== */

/* A few pixels: with enlarged pages, the browser rounds. */
const NEAR_THE_END = 8;

const linesOf = (terminal) => terminal.querySelector('.terminal__lines');

function toTheEnd(terminal) {
  const lines = linesOf(terminal);
  lines.scrollTop = lines.scrollHeight;
}

/** Makes every terminal in `place`, also later ones, show its last line as long
 * as the person is at the end. Whoever has scrolled up stays there, and gets the
 * button "to the end": the attribute data-away shows it. Also does what the two
 * buttons say. */
export function followTerminals(place) {
  const followAll = () => place.querySelectorAll('.terminal:not([data-away])').forEach(toTheEnd);

  /* This event does not rise to the elements around, so listen on its way down. */
  place.addEventListener('scroll', ({ target }) => {
    if (!target.matches?.('.terminal__lines')) return;
    const isAway = target.scrollHeight - target.scrollTop - target.clientHeight > NEAR_THE_END;
    target.closest('.terminal').toggleAttribute('data-away', isAway);
  }, { capture: true, passive: true });

  new MutationObserver(followAll).observe(place, { childList: true, subtree: true });
  /* Lines wrap in another way then. */
  window.addEventListener('resize', followAll);

  place.addEventListener('click', ({ target }) => {
    const button = target.closest('[data-action^="terminal-"]');
    if (!button) return;
    const terminal = button.closest('.terminal');
    if (button.dataset.action === 'terminal-end') {
      toTheEnd(terminal);
      /* The button goes, so the focus needs another place. */
      linesOf(terminal).focus({ preventScroll: true });
      return;
    }
    const lines = [...linesOf(terminal).children].map((line) => line.textContent);
    const { report } = button.dataset;
    copyText([...(report ? [report] : []), ...lines].join('\n'), button);
  });
}
