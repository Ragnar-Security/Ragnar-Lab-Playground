"""What the preview shows, one file per area.

app.py imports every module in this folder in the order of its name and calls
its `register(app)` once, inside an application context, after the accounts
"staff", "student" and LONG_LOGIN exist. A module adds and commits its own rows
there, and may add routes and hooks for the preview. It looks accounts up by
their login and leaves the numbers of its rows to the database, so that the
modules do not depend on each other.
"""
