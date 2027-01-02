"""What tests need to change a launch and to read what became of it.

/destroy and /extend ask for the key of a launch. A test knows the lab, and if
several people run it, whose it is. A job has ended before its request is
answered, because tests run its work in the same thread.
"""

from app.models import LabJob, VMRecord, db, launch_key

NO_LAUNCH = 'f' * 32


def key_of_lab(app, lab, owner=None, *, in_group=None) -> str:
    """The key of the one live launch of `lab`. `owner` is a login or a group's
    short name, and `in_group` says which of the two. A lab that does not run
    has a key nobody knows."""
    with app.app_context():
        keys = {launch_key(record) for record in VMRecord.query.filter_by(destroyed=False)
                if record.template_name.startswith(f'{lab}/') and record.replaced_at is None
                and owner in (None, record.student_name)
                and in_group in (None, record.owner_group_id is not None)}
    assert len(keys) <= 1, f'{lab} runs {len(keys)} times'
    return keys.pop() if keys else NO_LAUNCH


def destroy(client, lab, owner=None, **which):
    return client.post('/destroy', data={
        'launch': key_of_lab(client.application, lab, owner, **which)})


def extend(client, lab, owner=None, **which):
    return client.post('/extend', data={
        'launch': key_of_lab(client.application, lab, owner, **which)})


def chosen(app, *record_ids) -> dict:
    """What the staff page sends to change these machines: as they are now."""
    with app.app_context():
        records = [db.session.get(VMRecord, number) for number in record_ids]
        return {'machines': [{'id': record.id, 'vmid': record.vmid, 'launch': launch_key(record)}
                             for record in records]}


def job_of(app, answer) -> LabJob:
    """The stored job of an answer, with the raw errors that only staff read."""
    with app.app_context():
        job = db.session.get(LabJob, answer['job']['id'])
        db.session.expunge(job)
        return job


def reason_of(app, answer):
    """Why the launch or destroy of this answer failed, one of lab_jobs.REASONS."""
    assert answer['success'] is False, answer
    return job_of(app, answer).reason
