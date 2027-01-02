# Frontend guide

Server templates, plain CSS and ES modules, no build step. Dark only. To reuse
the styles, copy the four sheets below and `static/fonts/` (with its licenses)
and keep the order. The portal's Content-Security-Policy allows only itself:
no inline `style`, `<style>`, inline script or `on*=` attribute.

## Files, in the order they load

| File | Holds |
|---|---|
| `static/css/tokens.css` | every color, font, size and distance, and the fonts |
| `static/css/base.css` | plain elements, text classes, focus, `[hidden]` |
| `static/css/layout.css` | top bar with the pages and "sign out", page, status bar with the labs and the keys, small-screen navigation |
| `static/css/components.css` | the parts below, each with a comment saying when to use it |
| `static/css/pages/*.css` | the few rules one page needs |

HTML is in `templates/` (`layout/`, `partials/`, `macros/ui.html`, `pages/`).
Scripts are in `static/js/`: `core/` (requests, escaping, tables, dialogs),
`views/` (JSON in, markup out, no `document` and no `fetch`) and `pages/`
(events and requests of one page).

## Tokens

- **Surfaces** `--bg`, `--bg-raised`, `--bg-active`. **Lines** `--line`,
  `--line-strong`, and `--line-control` for anything a person fills in or chooses.
- **Text** `--text`, `--text-soft`, `--text-weak`. **Meaning** `--accent`,
  `--accent-text`, `--ok`, `--warn`.
- **Type** `--mono`, `--sans`, `--size-fine` to `--size-clock` (in `rem`).
  **Space** `--space-1` (4px) to `--space-8`. `--radius`, `--page-width`.
- `--target` is the smallest height to click: 28px, 44px on touch and small screens.
- Team colors: `data-team="blue"` sets `--team`.

Rules: red is only for the one main action, "you are here" and what is switched
on. Color never carries meaning alone, so a word stands next to it. Mono for
navigation, names, addresses and commands; sans for sentences. One breakpoint:
`@media (width <= 960px)`.

## Components

Names are `block`, `block__part`, `block--variant`. A state is an attribute
(`disabled`, `aria-current`), or a class such as `.is-open`. Text classes:
`prose`, `text`, `soft`, `weak`, `ok`, `warn`, `bad`, `link`, `visually-hidden`,
`only-wide`, `only-small`.

```html
<!-- button: at most one --main per page; also --danger, --wide, --inline -->
<button class="button button--main">Launch</button>
<!-- label and field: one frame around input, select or textarea -->
<label class="label" for="id">login id</label>
<div class="field"><input id="id"></div><p class="hint bad">What is wrong.</p>
<!-- check -->
<label class="check"><input type="checkbox"><span>Show the scoreboard</span></label>
<!-- choice: real radio buttons; none needs to be checked -->
<div class="choice" role="radiogroup" aria-label="launch for">
  <label class="choice__option"><input type="radio" name="for">just me</label>
</div>

<!-- panel: head, body, table or log, foot; never one inside another -->
<section class="panel">
  <div class="panel__head"><h2>Title</h2><div class="actions">…</div></div>
  <div class="panel__body">…</div><div class="panel__foot"><p class="prose">…</p></div>
</section>
<!-- facts (one thing), meter (write the numbers next to it), clock -->
<dl class="facts"><dt>time</dt><dd>4 hours</dd></dl>
<meter class="meter" min="0" max="10" value="3"></meter> 3 of 10 machines
<p class="clock">00:42:10</p>
<!-- table: build it with table() in core/ui.js, which adds the headings -->
<table class="table table--stack"><thead><tr><th>host</th></tr></thead>
  <tbody><tr><td data-label="host">web01</td></tr></tbody></table>

<!-- steps: instructions a person follows -->
<ol class="steps"><li class="steps__item"><h3>Install</h3></li></ol>
<!-- command: text to copy; .command--block outside tables -->
<div class="command command--block"><code>tailscale status</code>
  <button class="button button--inline" data-copy="tailscale status">copy</button></div>
<!-- log: what the portal does; --now and --next for the running and coming step -->
<ol class="log" role="log">
  <li class="log__line log__line--now"><time>01:12</time><span class="warn">now</span>
    <span>start srv01<span class="log__cursor" aria-hidden="true"></span></span></li>
</ol>
<!-- path: a line means "connected"; --apart draws none, --pending is not running -->
<ol class="path">
  <li class="path__stop"><span class="path__host">you<small>vpn</small></span></li>
  <li class="path__stop"><span class="path__host path__host--target">srv01<small>10.0.0.12</small></span></li>
</ol>
<!-- team: always the team's name -->
<span class="team" data-team="blue">Night Shift</span>

<!-- dialog: fixed text, opened by data-dialog; built ones: core/dialog.js -->
<button class="button" data-dialog="help">help</button>
<dialog class="dialog" id="help"><form method="dialog">
  <div class="panel__body">…</div><div class="dialog__actions"><button class="button">Close</button></div>
</form></dialog>
<!-- notice: answer to what a person just did -->
<div class="notice"><span class="warn">note</span><p class="prose">…</p></div>
<!-- list with details: .is-open shows the details on a small screen -->
<div class="launch"><div class="launch__list"><ul class="lab-list">
  <li><button class="lab" aria-current="true"><span class="lab__mark">&gt;</span>
    <span class="lab__about">Pivot Lab</span><span class="lab__fact">3 hosts</span></button></li>
</ul></div><section class="panel launch__detail">…</section></div>
```

## Failed, connection, unknown

Three things look alike to a program and not to a person. Keep them apart.

| State | Looks | Use when | Say |
|---|---|---|---|
| failed | red, word "error" | the portal refused, or a job ended as failed | the portal's sentence |
| connection | amber, "connection" | no answer came; it may have happened anyway | never call it failed or an error |
| unknown | amber, "note" | the portal answers again and cannot show what became of it | what the person can do |

`kindOf(error)` in `core/connection.js` chooses between the first two, and
`notice(text, kind)` shows it. Never send a change again by yourself.

## Add a page

1. Add it to `PAGES` in `app/page_context.py` (name, path, label, number key,
   staff). That gives it its tab and lets sign-in send people back to it. All nine
   keys are in use.
2. Add the route in `app/routes/pages.py` with `page_login_required` or
   `page_admin_required`, and return `render_page(template, user, name)`.
3. `templates/pages/<name>.html` extends `layout/page.html` (blocks `title`,
   `actions`, `content`, `head`, `script`).
4. `static/js/pages/<name>.js` and `static/js/views/<name>.js`. Build HTML only
   with `html` from `core/dom.js`, and put it on the page with `render`.
5. Add it to `PAGES` in `tests/preview/check_pages.py`.

## Look at it in the preview

The preview is the portal with pretend providers. Its data is new at every start,
in a temporary folder `portal-preview-*` that it removes when it ends; a preview
that is killed leaves the folder behind.

```bash
docker compose -f docker-compose.preview.yml up --build   # or: uv run python -m tests.preview.app
uv run python tests/preview/check_pages.py --pages launch --pictures build/
```

Open http://localhost:5098 and sign in as `staff`, `student`, `player` or
`newcomer` (the password is the login). `/components` shows every part in every state, and
`tests/preview/templates/components.html` holds the markup to copy. `/preview/cases`
lists states that are hard to reach, and `?case=<name>` shows one. `check_pages.py`
reports sideways scrolling, clipped text, small targets, low contrast, lost focus,
console errors and requests to other hosts.
