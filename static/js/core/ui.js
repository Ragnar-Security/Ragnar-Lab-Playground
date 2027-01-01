/* Parts of the interface that more than one page needs.
 *
 * table, duration, countdown, elapsed and copyButton return markup or text and
 * touch nothing, so a view can use them and a test can run them in Node.
 * The others work on the page: notice, confirmDialog, formDialog, copyText. */

import { html, render } from './dom.js';


/* Tables ================================================================== */

function tableRow(row, columns, rowClass) {
  return html`<tr role="row" class="${rowClass(row)}">${columns.map((column) => html`
    <td role="cell" class="${columnClass(column)}" data-label="${column.head}">${column.cell(row)}</td>`)}
  </tr>`;
}

function columnClass({ class: name = '', wide = false }) {
  return [name, wide && 'only-wide'].filter(Boolean).join(' ');
}

/** Returns a table. Use it for every table: on a small screen each row becomes
 * a block, and only this function makes sure that every value then has its
 * heading.
 *
 *     table({
 *       label: 'Hosts of this lab',
 *       rows: lab.hosts,
 *       columns: [
 *         { head: 'host', cell: (host) => host.name },
 *         { head: 'size', cell: (host) => host.size, class: 'soft', wide: true },
 *         { head: 'actions', cell: () => html`<button ...>`, class: 'row-actions' },
 *       ],
 *       empty: 'This lab has no hosts.',
 *     })
 *
 * - label     what the table shows, for screen readers
 * - columns   head, and cell(row), which returns text or html`...`. Optional:
 *             class (short, num, text, soft, row-actions), and wide: true for a
 *             detail that small screens leave out. The heading of a column
 *             with row-actions is only read out.
 * - empty     the sentence to show when there are no rows
 * - rowClass  rowClass(row) returns is-mine, is-off or nothing
 * - stack     false for two or three short columns that fit on a phone
 * - headless  true if the values explain themselves; the headings are then
 *             only read out */
export function table({
  label, columns, rows, empty, rowClass = () => null, stack = true, headless = false,
}) {
  if (!rows.length) return html`<p class="panel__body prose">${empty}</p>`;
  /* The roles say what the elements are anyway. They are needed because
   * browsers forget it when the style sheet turns rows into blocks. */
  return html`
    <table class="table${stack && ' table--stack'}" role="table" aria-label="${label}">
      <thead role="rowgroup" class="${headless && 'visually-hidden'}">
        <tr role="row">${columns.map((column) => html`
          <th role="columnheader" scope="col" class="${columnClass(column)}">${
            column.class === 'row-actions'
              ? html`<span class="visually-hidden">${column.head}</span>`
              : column.head}</th>`)}
        </tr>
      </thead>
      <tbody role="rowgroup">${rows.map((row) => tableRow(row, columns, rowClass))}</tbody>
    </table>`;
}


/* Time ==================================================================== */

const twoDigits = (number) => String(number).padStart(2, '0');

/** Returns a number of seconds as text: "03:57:41", and "2d 03:57:41" from one
 * day on. With short, hours and minutes only: "03:57". Use it for a time that
 * stands still; countdown() and elapsed() are for one that runs. */
export function duration(seconds, { short = false } = {}) {
  const left = Math.max(0, Math.floor(seconds));
  const days = Math.floor(left / 86_400);
  const parts = [Math.floor(left / 3600) % 24, Math.floor(left / 60) % 60];
  if (!short) parts.push(left % 60);
  return `${days ? `${days}d ` : ''}${parts.map(twoDigits).join(':')}`;
}

/** Returns a time that counts down to zero, for example how long a lab still
 * runs. Takes the seconds that are left, not the time of the end: the clock
 * of the person's computer may be wrong. What happens at zero is up to the
 * page; the portal decides when a lab ends. */
export function countdown(seconds, { short = false } = {}) {
  return html`<span role="timer" data-seconds-left="${seconds}" ${short && 'data-short'}>${
    duration(seconds, { short })}</span>`;
}

/** Returns a time that counts up, for example how long a launch has been
 * running. `seconds` is how long it has been so far. */
export function elapsed(seconds) {
  return html`<span role="timer" data-seconds-since="${seconds}">${duration(seconds)}</span>`;
}

/* Moment on this computer's clock at which each running time was at zero */
const zeroPoints = new WeakMap();

/** Writes the current value into every running time of the page. shell.js calls
 * it once per second; a page does not have to. */
export function tick() {
  const now = Date.now() / 1000;
  for (const timer of document.querySelectorAll('[data-seconds-left], [data-seconds-since]')) {
    const { secondsLeft, secondsSince } = timer.dataset;
    if (!zeroPoints.has(timer)) {
      zeroPoints.set(timer, secondsLeft ? now + Number(secondsLeft) : now - Number(secondsSince));
    }
    const zero = zeroPoints.get(timer);
    const short = 'short' in timer.dataset;
    timer.textContent = duration(secondsLeft ? zero - now : now - zero, { short });
  }
}


/* Copying ================================================================= */

/** Returns a small button that copies `text`. Put it into a .command, next to
 * the text. Do not use it for a secret, because the text is in the page: give
 * such a button its own handler, which calls copyText(). */
export function copyButton(text) {
  return html`<button class="button button--inline" type="button" data-copy="${text}">copy</button>`;
}

/** Copies `text` and says so on the button for two seconds. Use it when the
 * text has to be fetched first; copyButton() covers the rest. */
export async function copyText(text, button) {
  button.dataset.word ??= button.textContent;
  const done = await writeToClipboard(text);
  button.textContent = done ? 'copied' : 'not copied';
  announce(done ? 'Copied' : 'Could not copy. Select the text and copy it yourself.');
  setTimeout(() => { button.textContent = button.dataset.word; }, 2000);
}

async function writeToClipboard(text) {
  /* Browsers offer the clipboard only over HTTPS and on localhost. */
  if (navigator.clipboard) {
    return navigator.clipboard.writeText(text).then(() => true, () => false);
  }
  const field = document.createElement('textarea');
  field.value = text;
  field.className = 'visually-hidden';
  /* In an open dialog, nothing outside of it can be selected. */
  (document.querySelector('dialog[open]') ?? document.body).append(field);
  field.select();
  const done = document.execCommand('copy');
  field.remove();
  return done;
}


/* Messages ================================================================ */

const NOTICE_WORDS = { ok: 'done', warn: 'note', bad: 'error' };

/** Shows the answer to what the person just did, below the title of the page.
 * `kind` is ok, warn or bad. It stays until the next one; notice('') removes
 * it. What a page shows all the time is not a notice: put it on the page. */
export function notice(text, kind = 'ok') {
  const place = document.getElementById('notice');
  render(place, text ? html`
    <div class="notice"><span class="${kind}">${NOTICE_WORDS[kind]}</span><p class="prose">${text}</p></div>` : html``);
}

/** Lets a screen reader say something that others can see, for example that a
 * button now says "copied". */
export function announce(text) {
  document.getElementById('announce').textContent = text;
}


/* Dialogs ================================================================= */

let dialogCount = 0;

/* Opens a dialog with a form and resolves when it closes: null if the person
 * cancelled, and what `read` returns if not. `body` gets a prefix for ids. */
function openDialog({ title, body, action, danger, read, send }) {
  dialogCount += 1;
  const id = `dialog-${dialogCount}`;
  const dialog = document.createElement('dialog');
  dialog.className = 'dialog';
  dialog.setAttribute('aria-labelledby', id);
  render(dialog, html`
    <form>
      <div class="panel__head"><h2 id="${id}">${title}</h2></div>
      <div class="panel__body">${body(id)}<p class="hint bad" role="alert" hidden></p></div>
      <div class="dialog__actions">
        <button class="button" type="button">Cancel</button>
        <button class="button ${danger ? 'button--danger' : 'button--main'}">${action}</button>
      </div>
    </form>`);
  document.body.append(dialog);

  const form = dialog.querySelector('form');
  const [cancel, submit] = dialog.querySelectorAll('.dialog__actions > button');
  const error = dialog.querySelector('[role="alert"]');
  let result = null;

  /* While the portal works on the answer, it is too late to cancel. */
  const setBusy = (busy) => { submit.disabled = cancel.disabled = busy; };
  dialog.addEventListener('cancel', (event) => { if (cancel.disabled) event.preventDefault(); });
  cancel.addEventListener('click', () => dialog.close());
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const values = read(form);
    setBusy(true);
    error.hidden = true;
    try {
      await send?.(values);
      result = values;
      dialog.close();
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
      setBusy(false);
      submit.focus();
    }
  });

  /* "close" also follows Escape. The browser then gives the focus back to the
   * button that opened the dialog. */
  return new Promise((resolve) => {
    dialog.addEventListener('close', () => {
      dialog.remove();
      resolve(result);
    });
    dialog.showModal();
  });
}

/** Asks before something that cannot be undone or that hits other people.
 * Resolves to true or false. `text` says what will happen, with numbers and
 * names; `action` is the verb on the button ("Destroy", never "OK").
 *
 *     if (await confirmDialog({
 *       title: 'Destroy this lab?', text: 'Its 3 machines are deleted.',
 *       action: 'Destroy', danger: true,
 *     })) { ... } */
export async function confirmDialog({ title, text, action, danger = false }) {
  const answer = await openDialog({
    title, action, danger, body: () => html`<p class="prose">${text}</p>`, read: () => true,
  });
  return answer === true;
}

function formField(field, id) {
  const {
    name, label, type = 'text', value = '', options = [], hint, required = false,
    disabled = false, attributes = {},
  } = field;
  const shared = html`id="${id}" name="${name}" ${required && 'required'} ${disabled && 'disabled'}
    ${hint && html`aria-describedby="${id}-hint"`}
    ${Object.entries(attributes).map(([key, setting]) => html`${key}="${setting}" `)}`;
  const hintLine = hint && html`<p class="hint weak" id="${id}-hint">${hint}</p>`;

  if (type === 'checkbox') {
    return html`<label class="check"><input type="checkbox" ${shared} ${value && 'checked'}>
      <span>${label}</span></label>${hintLine}`;
  }
  let control;
  if (type === 'select') {
    control = html`<select ${shared}>${options.map((option) => html`
      <option value="${option.value}" ${String(option.value) === String(value) && 'selected'}>${option.label}</option>`)}</select>`;
  } else if (type === 'textarea') {
    control = html`<textarea ${shared}>${value}</textarea>`;
  } else {
    control = html`<input type="${type}" value="${value}" ${shared}>`;
  }
  return html`<label class="label" for="${id}">${label}</label>
    <div class="field">${control}</div>${hintLine}`;
}

function formValues(form) {
  const values = {};
  for (const control of form.elements) {
    if (!control.name || control.disabled) continue;
    if (control.type === 'checkbox') values[control.name] = control.checked;
    else if (control.type === 'file') values[control.name] = control.files[0] ?? null;
    else values[control.name] = control.value;
  }
  return values;
}

/** Asks for a few values. Resolves to an object with one entry per field, or to
 * null if the person cancelled. For one yes-or-no question use confirmDialog(),
 * for more than about six fields a page.
 *
 *     const group = await formDialog({
 *       title: 'New group', action: 'Create',
 *       fields: [{ name: 'display_name', label: 'name', required: true }],
 *       send: (values) => post('/admin/groups', values),
 *     });
 *
 * - fields  name and label. Optional: type (any input type, select, textarea
 *           or checkbox), value, options ([{ value, label }]) for a select,
 *           hint, required, disabled, and attributes ({ min: 1 }) for the rest.
 *           The value is a string, for a check box true or false, for a file
 *           the File or null. A disabled field is left out.
 * - text    a sentence above the fields
 * - send    what to do with the values. If it fails, the dialog stays open,
 *           shows the message and keeps what was typed. */
export function formDialog({ title, text, fields, action, danger = false, send }) {
  return openDialog({
    title,
    action,
    danger,
    send,
    read: formValues,
    body: (id) => html`${text && html`<p class="prose">${text}</p>`}${
      fields.map((field, index) => formField(field, `${id}-field-${index}`))}`,
  });
}
