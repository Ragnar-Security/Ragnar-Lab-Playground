"""Supply-chain rules for the GitHub Actions workflows.

The release workflow publishes an image and a deploy bundle that operators
run in production, and it gates on ci.yml. Its trust therefore rests on:

- every remote action pinned to a commit, since a moved tag can change what
  runs (and ci.yml runs next to the Docker Hub token);
- write permissions and the OIDC token only in jobs that run for a pushed,
  ruleset-protected v* tag and either wait for the maintainer-approved
  `release` environment or run only after jobs that did, so no branch run or
  manual dispatch can publish and one approval covers a release;
- one serialized queue for publishing runs, so two releases cannot race to
  move the `latest` / X.Y aliases;
- verification commands bound to release.yml and the release tag, because
  `-R <repo>` alone accepts an attestation from any workflow on any ref.
"""

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((REPO / '.github' / 'workflows').glob('*.yml'))
CI = REPO / '.github' / 'workflows' / 'ci.yml'
RELEASE = REPO / '.github' / 'workflows' / 'release.yml'
SIGNER = ('--signer-workflow '
          'Ragnar-Security/Ragnar-Lab-Playground/.github/workflows/release.yml')
TAG_PUSH_ONLY = "github.event_name == 'push' && github.ref_type == 'tag'"


def _load(path):
    data = yaml.safe_load(path.read_text())
    # PyYAML reads the bare key `on` as boolean True.
    data['on'] = data.pop(True, data.get('on'))
    return data


def _steps(workflow):
    for job_id, job in workflow['jobs'].items():
        for step in job.get('steps', []):
            yield job_id, step


def test_workflows_found():
    assert {path.name for path in WORKFLOWS} >= {'ci.yml', 'release.yml'}


@pytest.mark.parametrize('path', WORKFLOWS, ids=lambda path: path.name)
def test_remote_actions_are_pinned_to_a_commit_with_version_comment(path):
    uses = re.findall(r'^\s*(?:-\s+)?uses:\s*(\S+)(.*)$', path.read_text(),
                      re.MULTILINE)
    assert uses
    for ref, rest in uses:
        if ref.startswith('./'):
            continue
        assert re.fullmatch(r'[\w.-]+/[\w./-]+@[0-9a-f]{40}', ref), ref
        assert re.fullmatch(r'\s+#\s+v\d+(\.\d+)*\s*', rest), (ref, rest)


@pytest.mark.parametrize('path', WORKFLOWS, ids=lambda path: path.name)
def test_checkouts_do_not_persist_credentials(path):
    for job_id, step in _steps(_load(path)):
        if step.get('uses', '').startswith('actions/checkout@'):
            assert step.get('with', {}).get('persist-credentials') is False, job_id


def test_manual_dispatch_has_no_publish_switch():
    dispatch = _load(RELEASE)['on']['workflow_dispatch']
    assert not (dispatch or {}).get('inputs')


def test_tag_trigger_covers_stable_and_prerelease_tags():
    tags = _load(RELEASE)['on']['push']['tags']
    assert 'v[0-9]+.[0-9]+.[0-9]+' in tags
    assert 'v[0-9]+.[0-9]+.[0-9]+-*' in tags


def test_workflow_defaults_to_no_permissions():
    assert _load(RELEASE)['permissions'] == {}


def _tag_push_only(job):
    """The job's condition is exactly the tag-push condition, so a status
    function such as always() cannot remove the implicit success() check."""
    return ' '.join(str(job.get('if', '')).split()) == TAG_PUSH_ONLY


def _writes(job_id, job):
    permissions = job.get('permissions', {})
    assert isinstance(permissions, dict), (job_id, permissions)
    return {scope for scope, level in permissions.items() if level == 'write'}


def _environment(job):
    environment = job.get('environment')
    if isinstance(environment, dict):
        environment = environment.get('name')
    return environment


def _needs(job):
    needs = job.get('needs', [])
    return {needs} if isinstance(needs, str) else set(needs)


# Only these scopes may run in a job that inherits the approval instead of
# waiting for it: they publish nothing that is not already approved.
INHERITED_SCOPES = {'contents'}


def test_privileged_jobs_run_only_for_tag_pushes_after_release_approval():
    jobs = _load(RELEASE)['jobs']
    privileged = []
    for job_id, job in jobs.items():
        writes = _writes(job_id, job)
        if not writes:
            continue
        privileged.append(job_id)
        assert _tag_push_only(job), (job_id, job.get('if'))
        if _environment(job) == 'release':
            continue
        # A job outside the environment must need every job that pushes or
        # signs, so it can only run once that approval was given and they
        # succeeded, and it may hold no packages, OIDC or attestation write.
        approved = {other for other, spec in jobs.items()
                    if _environment(spec) == 'release'}
        assert approved and approved <= _needs(job), (job_id, _needs(job))
        assert writes <= INHERITED_SCOPES, (job_id, writes)
    assert {'publish-image', 'attest-bundle', 'release'} <= set(privileged)
    assert _environment(jobs['publish-image']) == 'release'
    assert _environment(jobs['attest-bundle']) == 'release'


def _upstream(jobs, job_id):
    """Every job job_id waits for, directly or through another job."""
    seen = set()
    todo = list(_needs(jobs[job_id]))
    while todo:
        other = todo.pop()
        if other not in seen:
            seen.add(other)
            todo.extend(_needs(jobs[other]))
    return seen


def _expression(value):
    if value is None:
        return None
    text = str(value).strip().removeprefix('${{').removesuffix('}}')
    return ' '.join(text.split())


def test_ci_reports_on_merge_queue_check_requests():
    assert _load(CI)['on'].get('merge_group') == {'types': ['checks_requested']}


@pytest.mark.parametrize(('check', 'job_id', 'suite'), [
    ('Unit Tests', 'unit-tests', 'unit-suite'),
    ('Integration Tests', 'integration-tests', 'integration-suite'),
])
def test_merge_queue_checks_run_with_their_required_jobs(check, job_id, suite):
    jobs = _load(CI)['jobs']
    assert jobs[job_id]['name'] == check
    assert _expression(jobs[job_id].get('if')) == 'always()'
    upstream = _upstream(jobs, job_id)
    assert {'changes', 'test-tiers', suite} <= upstream
    for dependency in upstream:
        # Only these jobs may skip on prose. None of the conditions may
        # exclude merge groups, and each check must run even if a need fails.
        expected = ("needs.changes.outputs.docs_only == 'false'"
                    if dependency in {'test-tiers', 'integration-suite'} else None)
        assert _expression(jobs[dependency].get('if')) == expected, dependency


def test_merge_queue_runs_do_not_share_or_cancel_ci_runs():
    concurrency = _load(CI)['concurrency']
    pr_only = "github.event_name == 'pull_request'"
    assert _expression(concurrency['cancel-in-progress']) == pr_only
    # A shared group can cancel a pending run even with cancellation off.
    assert _expression(concurrency['group']) == (
        pr_only + " && format('ci-pr-{0}', github.event.pull_request.number)"
        " || format('ci-run-{0}', github.run_id)"
    )


def test_docker_hub_job_is_only_eligible_on_main_pushes():
    condition = _expression(_load(CI)['jobs']['docker-push'].get('if'))
    assert condition == (
        "github.ref == 'refs/heads/main' && github.event_name == 'push'"
        " && needs.changes.outputs.docs_only == 'false' && vars.PUBLISH_DOCKERHUB == 'true'"
    )


def test_approved_jobs_reach_the_approval_together():
    """One approval covers every job in the environment only if they all
    become pending at the same moment: the same upstream jobs, none of them
    in the environment."""
    jobs = _load(RELEASE)['jobs']
    approved = sorted(job_id for job_id, job in jobs.items()
                      if _environment(job) == 'release')
    upstreams = {job_id: _upstream(jobs, job_id) for job_id in approved}
    first = upstreams[approved[0]]
    for job_id in approved:
        assert upstreams[job_id] == first, (job_id, upstreams)
        assert not upstreams[job_id] & set(approved), job_id


def test_dry_run_jobs_hold_read_only_permissions():
    jobs = _load(RELEASE)['jobs']
    for job_id, job in jobs.items():
        if _tag_push_only(job):
            continue
        assert job.get('permissions') == {'contents': 'read'}, job_id


def test_publishing_runs_share_one_serialized_queue():
    concurrency = _load(RELEASE)['concurrency']
    assert "'release-publish'" in concurrency['group']
    assert "github.event_name == 'push'" in concurrency['group']
    assert concurrency['cancel-in-progress'] is False
    # The default queue keeps one pending run and cancels it when another
    # arrives; a cancelled release would silently never publish.
    assert concurrency['queue'] == 'max'


def test_aliases_come_from_the_protected_tags():
    text = RELEASE.read_text()
    assert 'scripts/release_version.py aliases' in text
    assert ':latest' not in text


def _commands(text):
    """Every `gh attestation verify` command, continuation lines joined."""
    joined = re.sub(r'\\\n\s*', ' ', text)
    return [line for line in joined.splitlines() if 'gh attestation verify' in line]


@pytest.mark.parametrize('name', [
    'README.md', 'docs/RELEASING.md', 'docs/DEPLOY-FROM-RELEASE.md',
    'docs/PRODUCTION_DEPLOYMENT.md',
])
def test_documented_verification_is_bound_to_release_workflow_and_tag(name):
    commands = _commands((REPO / name).read_text())
    assert commands, name
    for command in commands:
        assert SIGNER in command, command
        assert re.search(r'--source-ref refs/tags/v', command), command


def test_release_notes_verification_binds_workflow_tag_and_commit():
    commands = _commands(RELEASE.read_text())
    assert commands
    for command in commands:
        for flag in ('--signer-workflow', '--source-ref', '--source-digest'):
            assert flag in command, command
