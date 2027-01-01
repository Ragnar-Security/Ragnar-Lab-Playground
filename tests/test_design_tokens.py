"""The style sheets keep their promises: readable colors, one place for every
value, and no rule that nothing uses."""

import re
from pathlib import Path

import pytest

from app.config import KOTH_TEAM_COLORS

ROOT = Path(__file__).resolve().parent.parent
CSS = ROOT / 'static' / 'css'
SHEETS = ('tokens.css', 'base.css', 'layout.css', 'components.css')
# Where a class name can be used: templates, scripts, and the components page.
MARKUP = ('templates/layout/*.html', 'templates/partials/*.html', 'templates/macros/*.html',
          'templates/pages/**/*.html', 'static/js/core/*.js', 'static/js/views/*.js',
          'static/js/pages/*.js', 'tests/preview/templates/*.html', 'tests/preview/static/*.js')
SURFACES = ('bg', 'bg-raised', 'bg-active')


def _css(name):
    """A style sheet without its comments."""
    return re.sub(r'/\*.*?\*/', '', (CSS / name).read_text(encoding='utf-8'), flags=re.S)


def _markup():
    return '\n'.join(path.read_text(encoding='utf-8')
                     for pattern in MARKUP for path in ROOT.glob(pattern))


TOKENS_CSS = _css('tokens.css')
COLORS = dict(re.findall(r'--([\w-]+):\s*(#[0-9a-f]{6});', TOKENS_CSS))
TEAMS = dict(re.findall(
    r"\[data-team='(\w+)'\]\s*\{\s*--team:\s*(#[0-9a-f]{6});\s*\}", TOKENS_CSS))


def _luminance(color):
    channels = [int(color[start:start + 2], 16) / 255 for start in (1, 3, 5)]
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                        for c in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one, other):
    low, high = sorted((_luminance(one), _luminance(other)))
    return (high + 0.05) / (low + 0.05)


def test_contrast_is_computed_as_wcag_defines_it():
    assert _contrast('#ffffff', '#000000') == pytest.approx(21)
    assert _contrast('#777777', '#ffffff') == pytest.approx(4.48, abs=0.01)


# Catches a darker tone that looks fine on one surface and is unreadable on
# the highlighted row.
@pytest.mark.parametrize('surface', SURFACES)
def test_text_is_readable_on_every_surface(surface):
    tones = {name: COLORS[name] for name in (
        'text', 'text-soft', 'text-weak', 'accent-text', 'ok', 'warn')}
    tones.update({f'team {name}': tone for name, tone in TEAMS.items()})
    weak = {name: round(_contrast(tone, COLORS[surface]), 2) for name, tone in tones.items()
            if _contrast(tone, COLORS[surface]) < 4.5}
    assert not weak


@pytest.mark.parametrize('surface', SURFACES)
def test_controls_stand_out_on_every_surface(surface):
    for name in ('line-control', 'accent'):
        assert _contrast(COLORS[name], COLORS[surface]) >= 3, name


def test_text_on_the_main_button_is_readable():
    for fill in ('accent', 'accent-hover'):
        assert _contrast(COLORS['on-accent'], COLORS[fill]) >= 4.5, fill


# Catches a team color added to the game without a readable tone: the team's
# name would silently lose its color.
def test_every_team_color_has_a_tone():
    assert set(TEAMS) == set(KOTH_TEAM_COLORS)


# Catches a color, font size or distance written into a rule instead of a token.
@pytest.mark.parametrize('sheet', SHEETS[1:])
def test_rules_take_their_values_from_the_tokens(sheet):
    found = []
    for name, value in re.findall(r'([\w-]+):\s*([^;{}]+);', _css(sheet)):
        if re.search(r'#[0-9a-f]{3,8}\b|\b(rgb|hsl)a?\(', value, re.I):
            found.append(f'{name}: {value}')
        if re.match(r'(margin|padding|gap|column-gap|row-gap|font-size|font$)', name):
            # A column as wide as one button is a measure, not a distance.
            if re.search(r'\d(px|rem|em)\b', value) and (name, value) != ('padding-right', '7rem'):
                found.append(f'{name}: {value}')
    assert not found


def test_every_token_is_defined_and_used():
    everything = '\n'.join(_css(sheet) for sheet in SHEETS)
    defined = set(re.findall(r'(?<![\w-])(--[\w-]+):', everything))
    used = set(re.findall(r'var\((--[\w-]+)', everything))
    assert used == defined


# Catches rules left behind after their markup is gone, and a part that the
# components page does not show.
def test_every_class_in_the_style_sheets_is_used():
    defined = {name for sheet in SHEETS for name in re.findall(r'\.([a-z][\w-]*)', re.sub(
        r"url\([^)]*\)", '', _css(sheet)))}
    markup = _markup()
    # The button macro puts the name of a variant together.
    variants = {f'button--{name}' for name in re.findall(r"\bbutton\([^)]*?'([a-z ]+)'", markup)
                for name in name.split()}
    unused = {name for name in defined - variants
              if not re.search(rf'(?<![\w-]){re.escape(name)}(?![\w-])', markup)}
    assert not unused


def test_only_shipped_weights_and_one_important():
    everything = '\n'.join(_css(sheet) for sheet in SHEETS)
    assert not re.search(r'font-weight:\s*(bold|[789]00)|font:\s*[789]00', everything)
    assert re.findall(r'[^{}]*\{[^{}]*!important[^{}]*\}', everything)[0].split()[0] == '[hidden]'
    assert everything.count('!important') == 1


# Catches a second width at which the layout changes, which no check looks at.
def test_all_style_sheets_change_at_the_same_width():
    conditions = ' '.join(re.findall(r'@media([^{]+)', '\n'.join(
        path.read_text(encoding='utf-8') for path in CSS.glob('*.css')
        if path.name in SHEETS)))
    assert set(re.findall(r'\d+px', conditions)) == {'960px'}


def test_fonts_are_in_the_repository_with_their_licenses():
    sources = re.findall(r"url\('([^']+)'\)", TOKENS_CSS)
    assert len(sources) == 5
    for source in sources:
        font = (CSS / source).resolve()
        assert font.read_bytes()[:4] == b'wOF2', source
        [license_file] = font.parent.glob('*.txt')
        assert 'SIL OPEN FONT LICENSE' in license_file.read_text(encoding='utf-8')
        assert license_file.relative_to(ROOT).as_posix() in (
            ROOT / 'NOTICE').read_text(encoding='utf-8')
