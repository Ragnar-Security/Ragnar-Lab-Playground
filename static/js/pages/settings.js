/* Page /settings: where labs run, test alerts, and what is wrong with the lab
 * catalog. The markup comes from views/deploy_order.js and views/settings.js. */

import { get, post } from '../core/api.js';
import { kindOf } from '../core/connection.js';
import { html, render } from '../core/dom.js';
import { announce, colorOf } from '../core/ui.js';
import { deployOrderView } from '../views/deploy_order.js';
import { loadError } from '../views/load_error.js';
import { alertResults, catalogView } from '../views/settings.js';


/* Where labs run ========================================================== */

const order = document.getElementById('deploy-order');

/* The panel is only there for a site that has a deploy_order. */
async function loadOrder() {
  try {
    render(order, deployOrderView(await get('/admin/deploy-order')) ?? html``);
  } catch (error) {
    render(order, html`
      <section class="panel" aria-labelledby="order-title">
        <div class="panel__head"><h2 id="order-title">Where labs run</h2></div>
        ${loadError(error.message, kindOf(error))}
      </section>`);
  }
}

order.addEventListener('click', (event) => {
  if (event.target.closest('[data-action="retry"]')) loadOrder();
});

loadOrder();


/* Test alerts ============================================================= */

const channels = document.getElementById('alert-channels');
const send = document.getElementById('send-test');
const results = document.getElementById('alert-results');

function showResults(markup) {
  results.hidden = false;
  render(results, markup);
}

async function sendTest() {
  const asked = ['email', 'webhook'].filter((name) => channels.elements[name].checked);
  if (!asked.length) {
    showResults(html`<p class="panel__body prose warn">Choose email, webhook or both.</p>`);
    announce('Choose email, webhook or both.');
    return;
  }

  const data = new FormData();
  data.append('test_email', String(asked.includes('email')));
  data.append('test_webhook', String(asked.includes('webhook')));
  send.disabled = true;
  showResults(html`<p class="panel__body weak">Sending.</p>`);
  announce('Sending the test');

  let answer;
  try {
    answer = await post('/admin/test-alerts', data);
  } catch (error) {
    /* A channel that failed makes the answer a refusal that has the results. */
    answer = error.body;
    if (!answer?.results) {
      showResults(html`<p class="panel__body prose ${colorOf(kindOf(error))}">${error.message}</p>`);
      announce(error.message);
      return;
    }
  } finally {
    send.disabled = false;
  }
  showResults(alertResults(answer.results, asked));
  announce('The results of the test are below');
}

send.addEventListener('click', sendTest);


/* Lab catalog ============================================================= */

const catalog = document.getElementById('catalog');

async function loadCatalog() {
  try {
    const { config_errors: errors, config_notes: notes } = await get('/templates');
    /* /templates also answers who is not signed in, and then says nothing
     * about errors. That is not the same as having none. */
    if (errors) render(catalog, catalogView(errors, notes));
    else render(catalog, loadError('The portal did not say whether the catalog has errors. Reload the page.', 'warn'));
  } catch (error) {
    render(catalog, loadError(error.message, kindOf(error)));
  }
}

catalog.addEventListener('click', (event) => {
  if (event.target.closest('[data-action="retry"]')) loadCatalog();
});

loadCatalog();
