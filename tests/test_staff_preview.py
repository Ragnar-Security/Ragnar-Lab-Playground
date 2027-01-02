"""The preview of the account pages: the whole flow stays on the new pages. In a
process of its own, because the preview sets up its own environment."""

import json
import subprocess
import sys
from pathlib import Path

VISIT = """
import json
from tests.preview.app import create_preview_app
client = create_preview_app().test_client()
json.dump({path: [answer.status_code, answer.get_data(as_text=True), answer.headers.get('Referrer-Policy')]
           for path in ('/', '/register', '/reset-password') for answer in [client.get(path)]},
          __import__('sys').stdout)
"""


# Catches "Create an account" or a reset link that leads from a new page back to
# an old one.
def test_the_preview_serves_the_new_pages_at_their_real_addresses():
    done = subprocess.run([sys.executable, '-c', VISIT], capture_output=True, encoding='utf-8',
                          timeout=120, cwd=Path(__file__).resolve().parent.parent)
    assert done.returncode == 0, done.stderr
    pages = json.loads(done.stdout)
    for path, form in (('/', 'signin-form'), ('/register', 'register-form'),
                       ('/reset-password', 'reset-form')):
        status, html, _policy = pages[path]
        assert status == 200 and f'id="{form}"' in html, path
    assert pages['/reset-password'][2] == 'no-referrer'
