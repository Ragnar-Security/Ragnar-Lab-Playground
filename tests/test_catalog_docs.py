"""docs/CATALOG.md and docs/DEPLOY-FROM-RELEASE.md describe the catalog
directory as one unit, in the words an operator needs to protect it."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _section(document, heading):
    """The body of a ## or ### section, up to the next heading of either level."""
    text = (REPO / document).read_text(encoding='utf-8')
    match = re.search(rf'^#{{2,3}} {re.escape(heading)}\n(.*?)(?=^#{{2,3}} |\Z)',
                      text, re.MULTILINE | re.DOTALL)
    assert match, f'{document} has no "{heading}" section'
    return match.group(1)


# Catches a catalog backup that covers only the root file, or a restore that
# puts back one fragment: the archive must name every part of the unit, be
# written outside the directory, preserve modes, and be restored as a whole.
def test_catalog_backup_section_covers_the_whole_directory():
    section = _section('docs/CATALOG.md', 'Back up and restore the catalog')

    for name in ('templates.yaml', 'catalog.d', 'images.d', 'validate', 'promote',
                 'rollback-snapshot'):
        assert name in section, name
    assert 'tar -cpzf' in section
    assert 'tar -xpzf' in section
    assert 'never restore a single fragment' in ' '.join(section.lower().split())
    # The archive is written outside the directory it archives.
    [create] = re.findall(r'^tar -cpzf (\S+)', section, re.MULTILINE)
    assert not create.startswith('site/catalog/')
    # Restoring swaps the directory in one rename after validating the copy.
    assert section.index('python -m app.catalog validate') < section.index('mv ')


# Catches the release deployment guide leaving out the overlay's directory
# variable, or implying the portal could write to the catalog.
def test_release_guide_composes_the_catalog_overlay_with_the_release_stack():
    text = (REPO / 'docs' / 'DEPLOY-FROM-RELEASE.md').read_text(encoding='utf-8')

    assert ('COMPOSE_FILE=docker-compose.prod.yml:docker-compose.release.yml'
            ':docker-compose.catalog.yml') in text
    assert 'CATALOG_DIR=' in text
    assert re.search(r'whole directory.{0,200}read-only at `/app/catalog`', text, re.DOTALL)
