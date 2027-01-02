/* Dialogs: a question or a short form above the page.
 *
 * - confirmDialog  one question, yes or no
 * - formDialog     a few values, described as a list of fields
 * - openDialog     everything else: your own content, a result that stays open
 *
 * All three share one life: open, work, close. While the portal works on the
 * answer, nothing can be sent twice and nothing can be cancelled. When the
 * dialog closes, its content is deleted, so that a password or a link in it is
 * not left in the page. For a text that is always the same, write a <dialog>
 * into the page and open it with data-dialog, see shell.js. */

import { kindOf } from './connection.js';
import { html, render } from './dom.js';
import { addLiveRegion, announce } from './ui.js';

let dialogCount = 0;

/** Opens a dialog with your own content. Options:
 *
 * - title   heading
 * - body    html`...`; fields in it need a label and a name
 * - action  the verb on the button that sends. Without it there is only "Close".
 * - danger  true if the action cannot be undone or hits other people
 * - send    send(values, dialog) does the work, usually one request. Then the
 *           dialog closes, unless send has called dialog.show(). If it throws,
 *           the dialog shows the message and keeps what was typed.
 * - check   check(values) is asked after an answer got lost (error.lost), while
 *           nobody knows whether the change was made. Look at the portal and
 *           return true (it was: close), false (it was not: may be sent again)
 *           or null (still not clear: the button stays off). Without check it
 *           is always null. Nothing is ever sent again by itself.
 * - setup   setup(dialog) runs once at the start, to listen to your own buttons
 *
 * `dialog` has:
 * - element       the <dialog>
 * - show(markup)  replaces the content by a result and leaves only "Close", for
 *                 example a link that is shown once
 * - run(work)     does `await work()` the way send is done: one thing at a
 *                 time, with errors shown in the dialog. For your own buttons.
 *                 After a lost answer, nothing more can be sent from this
 *                 dialog; catch error.lost in `work` to decide otherwise.
 *
 * Resolves when the dialog closes: to null if the person cancelled, otherwise
 * to { values, answer, lost }. `answer` is what send returned, or null if the
 * answer got lost. `lost` is true as long as nobody knows: load the page's data
 * again then, because the change may have been made. */
export function openDialog({ title, body, action, danger = false, send, check, setup }) {
  dialogCount += 1;
  const id = `dialog-${dialogCount}`;
  const element = document.createElement('dialog');
  element.className = 'dialog';
  element.setAttribute('aria-labelledby', id);
  render(element, html`
    <form>
      <div class="panel__head"><h2 id="${id}">${title}</h2></div>
      <div class="panel__body" data-part="body">${body}</div>
      <div class="dialog__error" role="alert"></div>
      <div class="dialog__actions">
        <button class="button" type="button" data-part="cancel">${action ? 'Cancel' : 'Close'}</button>
        ${action && html`
          <button class="button ${danger ? 'button--danger' : 'button--main'}" data-part="submit">${action}</button>`}
      </div>
    </form>`);
  addLiveRegion(element);
  document.body.append(element);

  const form = element.querySelector('form');
  const cancel = element.querySelector('[data-part="cancel"]');
  const submit = element.querySelector('[data-part="submit"]');
  const bodyPlace = element.querySelector('[data-part="body"]');
  const errorPlace = element.querySelector('.dialog__error');

  let result = null;     // what the promise resolves to
  let isBusy = false;    // the portal is working
  let isShowing = false; // show() was called
  let isUnclear = false; // an answer got lost, and nobody knows what happened

  function setBusy(busy) {
    isBusy = busy;
    cancel.disabled = busy;
    if (submit) submit.disabled = busy || isUnclear;
    form.setAttribute('aria-busy', String(busy));
    if (busy) announce('Please wait');
  }

  /* Amber if only the answer is missing, or if it is clear now that nothing was
   * done; red if the portal has refused. */
  function showError(text, kind = 'bad') {
    render(errorPlace, text ? html`<p class="hint ${kind === 'bad' ? 'bad' : 'warn'}">${text}</p>` : html``);
  }

  const dialog = {
    element,

    show(markup) {
      if (!element.open) return;
      isShowing = true;
      render(bodyPlace, markup);
      submit?.remove();
      cancel.textContent = 'Close';
      cancel.disabled = false;
      cancel.focus();
    },

    async run(work) {
      if (isBusy || isUnclear) return false;
      setBusy(true);
      showError('');
      try {
        await work();
        return true;
      } catch (error) {
        showError(error.message, kindOf(error));
        if (error.lost) {
          isUnclear = true;
          result ??= { values: null, answer: null, lost: true };
        }
        return false;
      } finally {
        setBusy(false);
      }
    },
  };

  /* Asks the page whether a change was made whose answer got lost. */
  async function settle(values) {
    setBusy(true);
    let wasMade = null;
    try {
      wasMade = await check?.(values) ?? null;
    } catch {
      /* No answer to this question either: still not clear. */
    }
    isUnclear = wasMade === null;
    setBusy(false);
    if (wasMade) {
      result.lost = false;
      element.close();
    } else if (isUnclear) {
      cancel.textContent = 'Close';
      cancel.focus();
    } else {
      showError('This was not done. You can try again.', 'warn');
    }
  }

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!submit || isBusy || isUnclear || isShowing) return;
    const values = formValues(form);
    /* Until the portal has answered, this is the truth. */
    result = { values, answer: null, lost: true };
    const isSent = await dialog.run(async () => {
      result.answer = await send?.(values, dialog) ?? null;
      result.lost = false;
    });
    if (isSent) {
      if (!isShowing) element.close();
      return;
    }
    if (isUnclear) await settle(values);
    if (!isUnclear && element.open) {
      result = null;
      submit.focus();
    }
  });

  /* Escape. Not while the portal works: it is too late to cancel then. */
  element.addEventListener('cancel', (event) => { if (isBusy) event.preventDefault(); });
  cancel.addEventListener('click', () => element.close());

  /* The browser gives the focus back to the button that opened the dialog. */
  return new Promise((resolve) => {
    element.addEventListener('close', () => {
      element.replaceChildren();
      element.remove();
      resolve(result);
    });
    setup?.(dialog);
    element.showModal();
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
  const answer = await openDialog({ title, action, danger, body: html`<p class="prose">${text}</p>` });
  return answer !== null;
}


/* Forms =================================================================== */

/* What a field may say about itself. A name of an attribute is never data. */
const FIELD_ATTRIBUTES = [
  'accept', 'autocapitalize', 'autocomplete', 'inputmode', 'max', 'maxlength', 'min', 'minlength',
  'pattern', 'placeholder', 'rows', 'spellcheck', 'step',
];

function fieldAttributes(attributes) {
  return Object.entries(attributes).map(([name, value]) => {
    if (!FIELD_ATTRIBUTES.includes(name)) throw new Error(`not an attribute of a field: ${name}`);
    return html`${name}="${value}" `;
  });
}

function formField(field, id) {
  const {
    name, label, type = 'text', value = '', options = [], hint, required = false,
    disabled = false, attributes = {},
  } = field;
  const shared = html`id="${id}" name="${name}" ${required && 'required'} ${disabled && 'disabled'}
    ${hint && html`aria-describedby="${id}-hint"`} ${fieldAttributes(attributes)}`;
  const hintLine = hint && html`<p class="hint weak" id="${id}-hint">${hint}</p>`;

  if (type === 'checkbox') {
    return html`<label class="check"><input type="checkbox" ${shared} ${value && 'checked'}>
      <span>${label}</span></label>${hintLine}`;
  }
  let control;
  if (type === 'select') {
    control = html`<select ${shared}>${options.map((option) => html`
      <option value="${option.value}" ${String(option.value) === String(value) && 'selected'}>${
        option.label}</option>`)}</select>`;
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
    if (control.type === 'radio') {
      if (control.checked) values[control.name] = control.value;
    } else if (control.type === 'checkbox') {
      values[control.name] = control.checked;
    } else if (control.type === 'file') {
      values[control.name] = control.files[0] ?? null;
    } else {
      values[control.name] = control.value;
    }
  }
  return values;
}

/** Returns the markup of form fields, for the body of openDialog(). Each field
 * has a name and a label. Optional:
 *
 * - type        any input type, select, textarea or checkbox
 * - value       what is in it at the start
 * - options     [{ value, label }] for a select
 * - hint        one sentence below the field
 * - required, disabled
 * - attributes  the rest, for example { min: 1, autocomplete: 'off' }
 *
 * Its value is a string, for a check box true or false, for a file the File or
 * null. A disabled field has no value. */
export function formFields(fields) {
  /* openDialog() counts on, so the ids are unique on the page. */
  return html`${fields.map((field, index) => formField(field, `dialog-${dialogCount + 1}-field-${index}`))}`;
}

/** Asks for a few values. Takes the options of openDialog(), but `fields` (see
 * formFields()) and a sentence `text` above them instead of `body`. For more
 * than about six fields use a page.
 *
 *     const done = await formDialog({
 *       title: 'New group', action: 'Create',
 *       fields: [{ name: 'display_name', label: 'name', required: true }],
 *       send: (values) => post('/admin/groups', values),
 *     });
 *     if (done) loadGroups();   // also if done.lost: then it may exist */
export function formDialog({ text, fields, ...options }) {
  return openDialog({
    ...options,
    body: html`${text && html`<p class="prose">${text}</p>`}${formFields(fields)}`,
  });
}
