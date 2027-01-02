/* The pages for people who are not signed in: /signin, /register and
 * /reset-password. Each form sends itself and shows what the portal answers.
 *
 * The buttons are off in the HTML and come on here: without this script, a form
 * must not be sent at all.
 *
 * What the portal answers is shown as text, never as markup, and the pages add
 * nothing to it: how much it tells about which accounts exist is up to it. Red
 * is for such an answer only; a missing one is amber, see core/connection.js. */

import { post } from '../core/api.js';
import { kindOf, noAnswer } from '../core/connection.js';
import { colorOf } from '../core/ui.js';

/* How long the message of a finished form stays before the next page */
const READ_TIME_MS = 2000;

/* The message below a form, in the color of its kind: 'bad', 'warn' or
 * 'connection'. */
function say(place, text, kind) {
  place.textContent = text;
  place.classList.remove('bad', 'warn');
  place.classList.add(colorOf(kind));
}

/* Sends `form` with `send`, one request at a time. `lost` says what the person
 * can do after a request without an answer, and done(answer) runs after a yes. */
function handle(form, { send, lost, done }) {
  if (!form) return;
  const error = form.querySelector('[data-part="error"]');
  const button = form.querySelector('button[type="submit"]');
  /* The button alone is no guard: a script can send a form without it. */
  let isSending = false;

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (isSending) return;
    const values = new FormData(form);
    const repeat = form.querySelector('[data-repeats]');
    error.textContent = '';
    if (repeat && repeat.value !== values.get(repeat.dataset.repeats)) {
      say(error, 'The two passwords are not the same.', 'warn');
      repeat.focus();
      return;
    }

    isSending = true;
    button.disabled = true;
    let answer;
    try {
      answer = await send(values);
    } catch (problem) {
      say(error, problem.lost ? `${noAnswer()} ${lost}` : problem.message, kindOf(problem));
      isSending = false;
      button.disabled = false;
      return;
    }
    done(answer);
  });
  button.disabled = false;
}

/* Replaces a form that has done its work by a sentence, and goes on, unless the
 * person has something to decide first. */
function finish(form, text, { waits = false } = {}) {
  form.hidden = true;
  const place = document.getElementById('account-done');
  place.querySelector('p').textContent = text;
  place.hidden = false;
  place.querySelector('a').focus();
  if (!waits) window.setTimeout(() => window.location.assign('/'), READ_TIME_MS);
}

/* The first field that can be seen is where the typing starts. */
function focusFirstField() {
  [...document.querySelectorAll('form input')].find((input) => input.checkVisibility())?.focus();
}


/* Somebody is signed in here ============================================== */

/* Only on the page for a new password: it can be for another account than the
 * one that is signed in, which stays signed in. */
const signedIn = document.getElementById('signed-in');
const signOut = document.getElementById('sign-out');
let isPasswordSet = false;

function showSignedIn(login) {
  signedIn.querySelector('[data-part="login"]').textContent = login ?? '';
  signedIn.hidden = !login;
}

/* Nothing is loaded again before the password is set: the token of a link is
 * only known to this page. */
signOut?.addEventListener('click', async () => {
  const error = signedIn.querySelector('[data-part="error"]');
  error.textContent = '';
  signOut.disabled = true;
  try {
    await post('/auth/logout', undefined, { signIn: false });
  } catch (problem) {
    say(error, problem.message, kindOf(problem));
    signOut.disabled = false;
    return;
  }
  if (isPasswordSet) {
    window.location.assign('/');
    return;
  }
  showSignedIn(null);
  focusFirstField();
});
if (signOut) signOut.disabled = false;

function finishReset(form, { signed_in_as: login }) {
  isPasswordSet = true;
  showSignedIn(login);
  if (login) {
    finish(form, `The new password is set. You are still signed in as ${login}: sign out to use it.`, { waits: true });
  } else {
    finish(form, 'Your new password is set. Sign in with it.');
  }
}


/* A link from an administrator ============================================ */

/* It is /reset-password#token=... The token is read once and then removed from
 * the address and the history, so that it cannot be copied or opened again from
 * there. */
const linkSection = document.getElementById('with-link');
const link = document.getElementById('link-form');
let token = null;

function readLink() {
  const found = linkSection && new URLSearchParams(window.location.hash.slice(1)).get('token');
  if (!found) return;
  token = found;
  window.history.replaceState(null, '', window.location.pathname + window.location.search);
  linkSection.hidden = false;
  document.getElementById('without-link').hidden = true;
  document.getElementById('account-done').hidden = true;
  link.hidden = false;
  link.reset();
  link.querySelector('[data-part="error"]').textContent = '';
  focusFirstField();
}


/* The forms =============================================================== */

const signIn = document.getElementById('signin-form');
handle(signIn, {
  send: (values) => post('/auth/login', values, { signIn: false }),
  lost: 'Check your connection and try again.',
  /* The same address again: the portal knows now who this is, and where they
   * wanted to go (?next=). */
  done: () => window.location.reload(),
});

const register = document.getElementById('register-form');
handle(register, {
  send: (values) => post('/auth/register', values, { signIn: false }),
  lost: 'Your account may exist now: try signing in before you register again.',
  done: () => finish(register, 'Your account is ready, and you are signed in.'),
});

const reset = document.getElementById('reset-form');
handle(reset, {
  send: (values) => post('/auth/reset-password', values, { signIn: false }),
  lost: 'Your new password may be set: try signing in with it.',
  done: (answer) => finishReset(reset, answer),
});

handle(link, {
  /* The token travels in the body, never in an address. */
  send: (values) => post('/auth/reset-password/link',
    { token, password: values.get('new_password') }, { signIn: false }),
  lost: 'Your new password may be set: try signing in with it.',
  done: (answer) => finishReset(link, answer),
});

focusFirstField();
readLink();
/* A second link opened in this tab changes only the fragment: nothing is
 * loaded again then. */
window.addEventListener('hashchange', readLink);
