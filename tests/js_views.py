"""Runs the view modules of the pages (static/js/views) in Node.

A view takes JSON and returns markup or text, and touches neither the document
nor the network, so a test needs no browser:

    markup = render_view('jobs', 'jobView', case('jobs', 'running_create')['job'])
"""

import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

VIEWS = Path(__file__).resolve().parent.parent / 'static' / 'js' / 'views'


def render_view(module, function, *args) -> str:
    """What `function` of static/js/views/<module>.js returns for `args`, which
    reach it the way an answer of the portal does: as JSON."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    script = f"""
      let input = '';
      for await (const part of process.stdin.setEncoding('utf8')) input += part;
      const view = await import({json.dumps((VIEWS / f'{module}.js').as_uri())});
      process.stdout.write(String(view[{json.dumps(function)}](...JSON.parse(input))));"""
    # Through stdin: a command line is too short for a long list of labs.
    done = subprocess.run([node, '--input-type=module', '-e', script], input=json.dumps(args),
                          capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def clock_time(instant: str) -> str:
    """How a page shows an instant from an answer of the portal: the time of day
    on the device of the person, here on this computer."""
    return datetime.fromisoformat(instant).astimezone().strftime('%H:%M')
