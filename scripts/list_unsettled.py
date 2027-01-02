#!/usr/bin/env python3
"""List what the portal is still working on, before its image is changed.

    docker compose exec vm-automation python scripts/list_unsettled.py
    docker compose run --rm vm-automation python scripts/list_unsettled.py

The first while the portal serves, the second once it is stopped, to see what
began in between. One line for each launch or destroy that runs or whose end is
not known, for each machine that may have been started without a record, and for a
game whose arena is being set up.

Exit status 0: nothing, and the image can be changed. 1: something; leave the
portal running until it has settled that. 2: the database could not be read, so
nothing is known.

It only reads. Another release, older ones above all, may not finish what is
listed here.
"""

import os
import sys
from datetime import datetime

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

JOBS = """
    SELECT j.kind, j.state, j.lab_name, j.owner_name, u.login_id AS starter, j.created_at
    FROM lab_jobs AS j LEFT JOIN users AS u ON u.id = j.created_by_user_id
    WHERE j.state NOT IN ('done', 'failed') ORDER BY j.created_at, j.id"""
CLAIMS = """
    SELECT vmid, backend, student_name, template_name, sent_at
    FROM launch_claims ORDER BY sent_at, vmid"""
GAMES = """
    SELECT name FROM koth_games WHERE status = 'deploying' ORDER BY id"""
LEFTOVER = 'failed-deploy-leftover/'


def unsettled(conn) -> list:
    """One line for each thing that is not settled, the jobs first. A game that is
    deployed again removes its old machines before it asks for new ones, so for a
    while only its state says that the portal is at work."""
    lines = [
        f"{job.kind} {'runs' if job.state == 'running' else 'is not confirmed'}: {job.lab_name}"
        + (f' of {job.owner_name}' if job.owner_name else '')
        + f', started by {job.starter} at {str(job.created_at)[:16]}'
        for job in conn.execute(text(JOBS))]
    for claim in conn.execute(text(CLAIMS)):
        lab = claim.template_name.removeprefix(LEFTOVER).rpartition('/')[0]
        sent_at = datetime.fromtimestamp(claim.sent_at).strftime('%Y-%m-%d %H:%M')
        lines.append(f'machine is not settled: VM {claim.vmid} on {claim.backend}, {lab} of '
                     f'{claim.student_name}, requested at {sent_at}')
    lines += [f'game is being deployed: {game.name}' for game in conn.execute(text(GAMES))]
    return lines


def main(engine=None) -> int:
    # MYSQL_HOST may have a port. The rest is set as it is, whatever is in it.
    engine = engine or create_engine(
        make_url(f"mysql+pymysql://{os.environ.get('MYSQL_HOST', 'mysql')}").set(
            username=os.environ.get('MYSQL_USER', 'proxmox_user'),
            password=os.environ.get('MYSQL_PASSWORD', 'proxmox_password'),
            database=os.environ.get('MYSQL_DATABASE', 'proxmox_automation')),
        connect_args={'connect_timeout': 10})
    try:
        with engine.connect() as conn:
            lines = unsettled(conn)
    except SQLAlchemyError as error:
        print(f'The database could not be read, so nothing is known: {error}', file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == '__main__':
    sys.exit(main())
