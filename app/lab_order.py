"""Start order for the machines of one lab.

A machine may name other machines of its group in `start_after:`. Each
machine gets a wave: 0 without `start_after`, otherwise one more than the
highest wave it names. Wave k + 1 starts once every machine in waves up to k
that some machine names has passed its readiness check. A group without any
`start_after` has no order, and its machines start as they are created.
"""

from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Sequence

from .concurrency import Outcome, map_outcomes
from . import lab_readiness
from .lab_readiness import ReadyCheck, ReadyResult, StartOrderFailed

# Every start and readiness wait of one deploy ends within this many seconds.
LAB_START_STAGE_SECONDS = 900


def machine_block(template: Mapping) -> Mapping:
    """A machine's effective Proxmox block, the one a Proxmox clone is built
    from. A malformed nested block is the backend check's error; the flat
    keys stand in for it here."""
    from .backends.template_spec import backend_block
    from .template_manager import TemplateConfigError
    try:
        return backend_block(template, 'proxmox')
    except TemplateConfigError:
        return template


def machine_label(block: Mapping) -> str:
    """The name the start order knows a machine by."""
    return str(block.get('name', '<unnamed>'))


def named_machines(templates: Sequence[Mapping]) -> List[str]:
    """Machines some other machine names in start_after, in catalog order."""
    named = set()
    for template in templates:
        after = machine_block(template).get('start_after')
        if isinstance(after, list):
            named.update(str(name) for name in after)
    names = [machine_label(machine_block(t)) for t in templates]
    return [name for name in names if name in named]


def _cycle(graph: Dict[str, List[str]]) -> Optional[List[str]]:
    """The first start_after cycle in catalog order, as a closed chain."""
    state: Dict[str, int] = {}
    stack: List[str] = []

    def visit(node):
        state[node] = 1
        stack.append(node)
        for nxt in graph[node]:
            if state.get(nxt) == 1:
                return stack[stack.index(nxt):] + [nxt]
            if nxt not in state:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in graph:
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


def validate_start_order(group: Mapping) -> List[str]:
    """The start_after rules: names of the same group, no machine naming
    itself or a name twice, no cycle, and a `ready` on every machine named."""
    blocks = [machine_block(t) for t in group.get('templates') or []]
    names = [machine_label(block) for block in blocks]
    errors = []
    graph: Dict[str, List[str]] = {}
    for block, name in zip(blocks, names):
        after = block.get('start_after')
        graph[name] = []
        if after is None:
            continue
        if not isinstance(after, list) or not all(isinstance(n, str) for n in after):
            errors.append(f'machine {name}: start_after must be a list of machine names')
            continue
        for other in sorted({n for n in after if after.count(n) > 1}):
            errors.append(f'machine {name}: start_after names {other} twice')
        for other in dict.fromkeys(after):
            if other == name:
                errors.append(f'machine {name} names itself in start_after')
            elif other not in names:
                errors.append(f'machine {name}: start_after names unknown machine {other!r}')
            else:
                graph[name].append(other)
    cycle = _cycle(graph)
    if cycle:
        errors.append('start_after cycle: ' + ' -> '.join(cycle))
    for name in named_machines(blocks):
        if blocks[names.index(name)].get('ready') is None:
            errors.append(f'{name} is named in start_after but declares no ready')
    return errors


def plan_start_order(templates: Sequence[Mapping]) -> Optional[Dict[str, int]]:
    """Machine name -> wave, or None when no machine has start_after.
    Assumes validate_start_order() found nothing."""
    blocks = {machine_label(machine_block(t)): machine_block(t) for t in templates}
    if not any(block.get('start_after') for block in blocks.values()):
        return None
    waves: Dict[str, int] = {}

    def wave(name):
        if name not in waves:
            after = blocks[name].get('start_after') or []
            waves[name] = 1 + max(wave(other) for other in after) if after else 0
        return waves[name]

    return {name: wave(name) for name in blocks}


@dataclass(frozen=True)
class OrderMember:
    name: str
    wave: int
    ready: Optional[ReadyCheck]  # set on the machines some machine names


def start_in_order(members: Sequence[OrderMember], *,
                   start: Callable[[OrderMember, float], None],
                   wait_ready: Callable[[OrderMember, float], ReadyResult],
                   keeper_check: Callable[[], None], now=None) -> None:
    """Start the lab wave by wave within LAB_START_STAGE_SECONDS of this call.

    Each wave's members get a confirmed start (`start` raises
    StartOrderFailed otherwise); then every member of the wave with a ready
    check must pass it, all at once, before the next wave starts. Each
    check's deadline is the earlier of its own timeout from when its wave
    began waiting and the stage deadline. Raises StartOrderFailed for the
    first failed check.
    """
    now = now or lab_readiness.CLOCK.now
    stage_deadline = now() + LAB_START_STAGE_SECONDS
    for wave in sorted({member.wave for member in members}):
        keeper_check()
        in_wave = [member for member in members if member.wave == wave]
        for member in in_wave:
            start(member, stage_deadline)
        waiting = [member for member in in_wave if member.ready is not None]
        if not waiting:
            continue
        begin = now()
        deadlines = {member.name: min(begin + member.ready.timeout_seconds, stage_deadline)
                     for member in waiting}

        def check(member):
            result = wait_ready(member, deadlines[member.name])
            return Outcome(result.ok, result.reason)

        outcomes = map_outcomes(check, waiting, concurrency=len(waiting), label='readiness')
        for member, outcome in zip(waiting, outcomes):
            if not outcome.ok:
                raise StartOrderFailed(member.name, outcome.reason,
                                       seconds=round(deadlines[member.name] - begin))
