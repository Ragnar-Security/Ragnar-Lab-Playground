"""scripts/list_unsettled.py: what it says before the image is changed."""

import importlib.util
from pathlib import Path

from sqlalchemy import create_engine, event

from app.lab_jobs import Ended
from app.models import db
from tests.lab_portal import portal  # noqa: F401

SCRIPT = Path(__file__).parents[1] / 'scripts' / 'list_unsettled.py'
DEPLOYMENT = 'd' * 32


def _run(engine, capsys):
    spec = importlib.util.spec_from_file_location(SCRIPT.stem, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    status = module.main(engine)
    said = capsys.readouterr()
    return status, said.out.splitlines(), said.err


def test_what_is_not_settled_is_listed_and_nothing_written(portal, capsys):  # noqa: F811
    def lost(progress):
        progress.deployment(DEPLOYMENT, 'proxmox')
        portal.claim(DEPLOYMENT, 9102)
        return Ended('failed', 'not_recorded')
    portal.launch('Windows Desktop', lambda progress: Ended('failed', 'no_place'))
    with portal.app.app_context():
        engine, statements = db.engine, []
        assert _run(engine, capsys) == (0, [], '')
        portal.launch('Pivot Lab', lost)
        event.listen(engine, 'before_cursor_execute',
                     lambda _c, _cursor, statement, *_rest: statements.append(statement.split()[0]))
        status, lines, _error = _run(engine, capsys)
    assert status == 1 and set(statements) == {'SELECT'}
    job, claim = lines
    assert job.startswith('launch is not confirmed: Pivot Lab of student, started by student at ')
    assert claim.startswith('machine is not settled: VM 9102 on proxmox, Pivot Lab of student, ')


# Catches a database that is away, or from a release without jobs, being taken
# for one in which nothing is open.
def test_a_database_that_cannot_be_read_is_not_an_empty_one(capsys):
    status, lines, error = _run(create_engine('sqlite://'), capsys)
    assert (status, lines) == (2, []) and 'nothing is known' in error
