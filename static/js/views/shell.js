/* Values inside a command that a person pastes into a shell.
 *
 * Escaping for HTML protects the page and not the shell: a user name with a
 * space, a backslash or a "$" would do something else than it says. Every value
 * that a script puts into a command goes through shellQuote(). */

/** Returns `value` as part of one word of a POSIX shell, with quotes only if it
 * needs them, like shlex.quote() in app/lab_start.py. Returns null if it holds a control character, such as the end of a
 * line, which a terminal may act on even inside quotes. Show no command then. */
export function shellQuote(value) {
  const text = String(value);
  if (/[\x00-\x1f\x7f-\x9f]/.test(text)) return null;
  if (/^[A-Za-z0-9@%+=:,./_-]+$/.test(text)) return text;
  return `'${text.replaceAll("'", `'"'"'`)}'`;
}
