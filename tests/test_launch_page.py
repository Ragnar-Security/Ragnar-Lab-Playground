"""What the launch page says about the machines of a lab: the portal answers
GET /templates for a catalog, and the real view of the page shows the answer. So
a wrong value on either side shows up in the text that a person reads.

What the page does is in tests/integration/test_student_pages.py."""

import html
import importlib
import re

import pytest

from tests.js_views import render_view
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    catalog, machine, portal, staff_lab,
)

GCP = {'image': 'projects/example/global/images/lab', 'machine_type': 'e2-medium'}
AWS = {'image_id': 'ami-placeholder', 'instance_type': 't3.medium'}


def _text(markup):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', markup)).split())


def _lab(name, *machines, **extra):
    return {'display_name': name, 'enabled': True, 'templates': list(machines), **extra}


def _machines(lab):
    """What the details say about the place and the machines of one offer."""
    markup = render_view('launch', 'labDetail', {
        'lab': lab, 'position': 0, 'isStaff': True, 'hasNetworks': True, 'choice': None, 'groups': None,
        'groupsError': None, 'groupSlug': '', 'message': None, 'isSending': False})
    place = re.search(r'<dt>runs on</dt><dd>(.*?)</dd>', markup, re.S)
    machines = [_text(line) for line in re.findall(r'<li>(.*?)</li>', markup, re.S)]
    return _text(place.group(1)) if place else None, machines


def _offers(portal, *labs):  # noqa: F811
    portal.set_catalog(catalog(*labs))
    answer = portal.client('admin').get('/templates').get_json()
    return {lab['display_name']: _machines(lab) for lab in answer['deployment_groups']}


@pytest.fixture
def clouds(monkeypatch):
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS',
                        ('proxmox', 'aws', 'gcp'))


# Catches the Proxmox sizes of a machine that is described for several places
# being shown for the instance on a cloud, whose size they do not set.
def test_a_cloud_machine_has_the_type_of_its_provider(portal, clouds):  # noqa: F811
    box = dict(machine('box', entry_point=True), gcp=GCP)

    assert _offers(
        portal, _lab('Here', box), _lab('There', box, backend='gcp'),
        staff_lab('Google', [{'name': 'web', 'entry_point': True, 'gcp': GCP}], backend='gcp'),
        _lab('Amazon', {'name': 'web', 'entry_point': True, 'aws': AWS, 'backend': 'aws'})) == {
            'Here': ('Proxmox, 1 GB memory, 1 core', []),
            'There': ('Google Cloud, e2-medium', []),
            'Google': ('Google Cloud, e2-medium', []),
            'Amazon': ('AWS, t3.medium', [])}


def test_a_proxmox_machine_shows_only_what_the_catalog_has(portal):  # noqa: F811
    container = {'name': 'ct', 'entry_point': True, 'ostemplate': 'local:x', 'memory': 512, 'cores': 2}
    nested = {'name': 'generic', 'entry_point': True, 'memory': 512,
              'proxmox': {'name': 'renamed', 'type': 'qemu', 'memory': 4096, 'cores': 4}}

    assert _offers(portal, _lab('Several', container, {'name': 'vm', 'type': 'qemu'}, nested)) == {
        'Several': ('Proxmox', ['ct 512 MB memory, 2 cores', 'vm', 'renamed 4 GB memory, 4 cores'])}


# Catches a Proxmox-only name being shown for the machine that a cloud creates.
def test_a_proxmox_name_is_not_shown_for_a_cloud_machine(portal, clouds):  # noqa: F811
    boxes = [dict(machine(name, entry_point=True), gcp=GCP, proxmox={'name': f'{name}-here'})
             for name in ('one', 'two')]

    offers = _offers(portal, _lab('Here', *boxes), _lab('There', *boxes, backend='gcp'))

    assert offers['Here'][1] == ['one-here 1 GB memory, 1 core', 'two-here 1 GB memory, 1 core']
    assert offers['There'][1] == ['one e2-medium', 'two e2-medium']


# Catches a mistake in the catalog that hides every lab, or a guess about it.
def test_a_lab_without_a_usable_place_shows_the_names_only(portal, clouds):  # noqa: F811
    assert _offers(
        portal,
        _lab('Mixed', dict(machine('a'), backend='proxmox'), {'name': 'b', 'backend': 'aws'}),
        _lab('No block', {'name': 'c'}, {'name': 'd'}, backend='gcp')) == {
            'Mixed': (None, ['a', 'b']), 'No block': ('Google Cloud', ['c', 'd'])}


# Catches a lab that may land in several places being described as if it ran on
# Proxmox, also when its order names clouds only.
def test_a_lab_with_a_deploy_order_shows_each_machine_it_may_get(portal, clouds):  # noqa: F811
    box = dict(machine('box', entry_point=True), gcp=GCP, aws=AWS)

    offers = _offers(
        portal,
        _lab('Any', box, deploy_order=[{'backend': 'proxmox'}, {'backend': 'gcp'}]),
        _lab('Clouds', box, deploy_order=[{'backend': 'aws'}, {'backend': 'gcp'}]),
        _lab('Renamed', dict(box, proxmox={'name': 'renamed'}),
             deploy_order=[{'backend': 'proxmox'}, {'backend': 'gcp'}]),
        _lab('Broken', box, deploy_order=[{'backend': 'elsewhere'}]))

    assert {name: machines for name, (_place, machines) in offers.items()} == {
        'Any': ['box Proxmox, 1 GB memory, 1 core; or Google Cloud, e2-medium'],
        'Clouds': ['box AWS, t3.medium; or Google Cloud, e2-medium'],
        'Renamed': ['renamed Proxmox, 1 GB memory, 1 core; or Google Cloud, e2-medium, named box'],
        'Broken': []}
