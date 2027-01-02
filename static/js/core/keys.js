/* Keyboard shortcuts: which key press means which shortcut.
 *
 * To give something a key, write data-shortcut on it: "1" to "9" for the
 * pages, "/" for the filter, "Enter" for the main action. shell.js clicks the
 * element, or puts the cursor into it if it is a field. "?" opens the help.
 * A key must never be the only way: what it does is also there to click. */

const SHORTCUTS = /^([1-9/?]|Enter)$/;
const FIELDS = 'input, select, textarea, [contenteditable]';
const CONTROLS = `${FIELDS}, a, button, summary`;

/** Returns the shortcut that a keydown event stands for, or null.
 *
 * Null while a dialog is open, while the person types in a field, for a key
 * that is held down, and together with Ctrl, Alt or Cmd, which belong to the
 * browser. Shift is fine: many keyboards need it for "?" and "/". Enter on a
 * link or a button does what that link or button does, so it is not a shortcut
 * there. */
export function shortcutOf(event, { isDialogOpen }) {
  if (isDialogOpen || event.ctrlKey || event.altKey || event.metaKey) return null;
  if (event.repeat || event.isComposing || event.defaultPrevented) return null;
  if (!SHORTCUTS.test(event.key)) return null;
  const busy = event.key === 'Enter' ? CONTROLS : FIELDS;
  return event.target.closest(busy) ? null : event.key;
}
