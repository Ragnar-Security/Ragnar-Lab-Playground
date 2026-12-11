"""Read catalog fragments without leaving the root catalog directory."""

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError
from yaml.events import AliasEvent, CollectionStartEvent
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from app.template_manager import TemplateConfigError

from .expand import _merge_documents, _validate_fragment
from .hints import LocatedMap

_MAX_YAML_WEIGHT = 100_000
_MERGE_TAG = 'tag:yaml.org,2002:merge'
_INT_TAG = 'tag:yaml.org,2002:int'
_STR_TAG = 'tag:yaml.org,2002:str'
# Plain scalars YAML 1.1 may read as octal or base-60 numbers, or that look
# like one (08, 0:30): refused in version 2 files before any type is chosen.
_LEADING_ZERO = re.compile(r'[-+]?0[0-9_]+(?:\.[0-9_]*)?')
_SEXAGESIMAL = re.compile(r'[-+]?[0-9][0-9_]*(?::[0-9_]+)+(?:\.[0-9_]*)?')


class StrictLoader(yaml.SafeLoader):
    """Version 2 catalog rules on top of SafeLoader.

    Duplicate keys are refused, alias and merge expansion is bounded, only
    true and false are booleans, and plain numbers with a leading zero or a
    colon are refused because YAML 1.1 reads them as octal or base 60.
    """

    # None: decided from the document's own catalog_version (the root file).
    strict = True

    def __init__(self, stream, name=None):
        super().__init__(stream)
        if name is not None:
            self.name = name
        self._flattened = set()
        self._merge_pairs = 0
        self._active_anchors = set()
        self._deferred = None

    def compose_scalar_node(self, anchor):
        event = self.peek_event()
        node = super().compose_scalar_node(anchor)
        # Only untagged plain scalars are read by YAML's implicit rules.
        node.plain = event.tag is None and event.style is None
        return node

    def compose_document(self):
        node = super().compose_document()
        if self.strict is None:
            self.strict = _declares_version_two(node)
        if not self.strict:
            return node
        if self._deferred is not None:
            raise self._deferred
        self._flattened.clear()
        self._merge_pairs = 0
        weights = {}

        def weight(child):
            if child in weights:
                return weights[child]
            if isinstance(child, MappingNode):
                size = 1 + sum(weight(key) + weight(value) for key, value in child.value)
            elif isinstance(child, SequenceNode):
                size = 1 + sum(weight(value) for value in child.value)
            else:
                self._check_plain(child)
                return 1
            if size > _MAX_YAML_WEIGHT:
                raise ComposerError(None, None, 'YAML expanded node budget exceeded', child.start_mark)
            weights[child] = size
            return size

        weight(node)
        return node

    def compose_node(self, parent, index):
        event = self.peek_event()
        if isinstance(event, AliasEvent) and event.anchor in self._active_anchors:
            error = ComposerError(None, None, f'recursive alias {event.anchor!r}', event.start_mark)
            if self.strict:
                raise error
            # The version is not known yet; a version 1 file keeps PyYAML's behaviour.
            self._deferred = self._deferred or error
            return super().compose_node(parent, index)
        if (not isinstance(event, CollectionStartEvent) or event.anchor is None
                or event.anchor in self._active_anchors):
            return super().compose_node(parent, index)
        self._active_anchors.add(event.anchor)
        try:
            return super().compose_node(parent, index)
        finally:
            self._active_anchors.remove(event.anchor)

    def flatten_mapping(self, node):
        if not self.strict:
            super().flatten_mapping(node)
            return
        if node in self._flattened:
            return
        # Check explicit duplicates before PyYAML applies legal merge overrides.
        self._check_keys(node)
        for key, value in node.value:
            if key.tag != _MERGE_TAG:
                continue
            sources = value.value if isinstance(value, SequenceNode) else (value,)
            for source in sources:
                if isinstance(source, MappingNode):
                    self.flatten_mapping(source)
                    self._merge_pairs += len(source.value)
                    if self._merge_pairs > _MAX_YAML_WEIGHT:
                        raise ConstructorError(None, None, 'YAML merge pair budget exceeded', key.start_mark)
        super().flatten_mapping(node)
        self._flattened.add(node)

    def _check_keys(self, node):
        seen = set()
        merge_key = object()
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                key, label = merge_key, '<<'
            elif key_node.tag == 'tag:yaml.org,2002:value':
                key = label = key_node.value
            else:
                key = label = self.construct_object(key_node)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError as exc:
                raise ConstructorError('while constructing a mapping', node.start_mark,
                                       'found an unhashable key', key_node.start_mark) from exc
            if duplicate:
                raise ConstructorError('while constructing a mapping', node.start_mark,
                                       f'duplicate key {label!r}', key_node.start_mark)

    @staticmethod
    def _check_plain(node):
        if not getattr(node, 'plain', False):
            return
        if _LEADING_ZERO.fullmatch(node.value) or _SEXAGESIMAL.fullmatch(node.value):
            raise ComposerError(None, None,
                                f'{node.value!r} is ambiguous: YAML may read it as an octal or '
                                'base-60 number; quote it if it is text, or write the number '
                                'without a leading zero or colon',
                                node.start_mark)

    def construct_yaml_bool(self, node):
        if self.strict and getattr(node, 'plain', False) and node.value.lower() not in ('true', 'false'):
            return self.construct_scalar(node)
        return super().construct_yaml_bool(node)

    def construct_yaml_map(self, node):
        if not self.strict:
            yield from super().construct_yaml_map(node)
            return
        # Remember where each key was written, for errors that name a line.
        data = LocatedMap()
        data.source = self.name
        data.line = node.start_mark.line + 1
        data.key_lines = {}
        yield data
        data.update(self.construct_mapping(node))
        # Merged keys come first in node.value, so a key written here wins.
        for key_node, _ in node.value:
            data.key_lines[self.construct_object(key_node)] = key_node.start_mark.line + 1


StrictLoader.add_constructor('tag:yaml.org,2002:bool', StrictLoader.construct_yaml_bool)
StrictLoader.add_constructor('tag:yaml.org,2002:map', StrictLoader.construct_yaml_map)


class _RootLoader(StrictLoader):
    strict = None


def _declares_version_two(node) -> bool:
    """True only for a root mapping with exactly one plain `catalog_version`
    key whose value is the plain scalar 2."""
    if not isinstance(node, MappingNode):
        return False
    declarations = [(key, value) for key, value in node.value
                    if isinstance(key, ScalarNode) and key.value == 'catalog_version']
    if len(declarations) != 1:
        return False
    key, value = declarations[0]
    return (getattr(key, 'plain', False) and key.tag == _STR_TAG and isinstance(value, ScalarNode)
            and getattr(value, 'plain', False) and value.tag == _INT_TAG and value.value == '2')


def parse_root(text: str, name: str) -> tuple[Any, bool]:
    """Parse the root catalog once: (document, whether version 2 rules applied).

    Version 2 rules apply only when the root declares `catalog_version: 2`
    directly; anything else is read exactly as yaml.safe_load reads it, and a
    caller must not expand such a document as version 2.
    """
    loader = _RootLoader(text, name)
    try:
        return loader.get_single_data(), bool(loader.strict)
    finally:
        loader.dispose()


@dataclass(frozen=True)
class CatalogSource:
    root: Mapping
    files: tuple[tuple[str, Mapping], ...]
    root_name: str = 'root catalog'
    # The resolved file behind each entry of `files`, in the same order.
    paths: tuple[Path, ...] = ()


def _pattern_parts(pattern: str, root_path: Path) -> tuple[str, ...]:
    # Recognize both flavors on every host, including drive-relative Windows paths.
    path = PureWindowsPath(pattern)
    if path.anchor or not path.parts or any(part == '..' or ':' in part for part in path.parts):
        raise TemplateConfigError(f'{root_path}: include pattern must be relative without drive or .. components: {pattern!r}')
    return path.parts


def _confined(path: Path, root: Path, relative: str) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise TemplateConfigError(f'{relative}: include path escapes catalog root {root}')
    return resolved


def _wildcard(part: str) -> bool:
    return any(char in part for char in '*?[')


def _name_matches(name: str, part: str) -> bool:
    # A wildcard never matches a hidden name unless the pattern part is hidden too.
    if _wildcard(part):
        return (part.startswith('.') or not name.startswith('.')) and fnmatch(name, part)
    return name == part


def _parts_match(names: tuple[str, ...], parts: tuple[str, ...]) -> bool:
    if not parts:
        return not names
    if parts[0] == '**':
        # Zero directories, or one more visible directory (never the file itself).
        return _parts_match(names, parts[1:]) or (
            len(names) > 1 and not names[0].startswith('.') and _parts_match(names[1:], parts))
    return bool(names) and _name_matches(names[0], parts[0]) and _parts_match(names[1:], parts[1:])


def include_reads(root_path: Path, root_doc: Mapping, relative: str) -> bool:
    """Whether the root's include patterns read the file at `relative` (a POSIX
    path inside the catalog directory) once it exists, as load_source would."""
    names = PurePosixPath(relative).parts
    return any(_parts_match(names, _pattern_parts(pattern, root_path))
               for pattern in root_doc.get('include') or ())


def _matches(root: Path, parts: tuple[str, ...]) -> dict[str, Path]:
    matches = {}

    def visit(directory: Path, prefix: str, index: int, ancestors: tuple[Path, ...]) -> None:
        if index == len(parts):
            matches[prefix or '.'] = directory
            return
        part = parts[index]
        if part == '**':
            visit(directory, prefix, index + 1, ancestors)
            for child in sorted(directory.iterdir(), key=lambda path: os.fsencode(path.name)):
                if child.name.startswith('.') or not child.is_dir():
                    continue
                relative = f'{prefix}/{child.name}' if prefix else child.name
                resolved = _confined(child, root, relative)
                if resolved not in ancestors:
                    visit(resolved, relative, index, (*ancestors, resolved))
            return
        if _wildcard(part):
            children = sorted(
                (child for child in directory.iterdir() if _name_matches(child.name, part)),
                key=lambda path: os.fsencode(path.name),
            )
        else:
            child = directory / part
            try:
                child.lstat()
            except FileNotFoundError:
                return
            children = (child,)
        for child in children:
            relative = f'{prefix}/{child.name}' if prefix else child.name
            resolved = _confined(child, root, relative)
            if index == len(parts) - 1:
                matches[relative] = resolved
            elif resolved.is_dir():
                visit(resolved, relative, index + 1, (*ancestors, resolved))

    visit(root, '', 0, (root,))
    return matches


def _open_nonblocking(path, flags):
    return os.open(path, flags | getattr(os, 'O_NONBLOCK', 0))


def _read_fragment(path: Path, name: str) -> Mapping:
    try:
        with open(path, encoding='utf-8', opener=_open_nonblocking) as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise TemplateConfigError(f'{name}: include target is not a regular file')
            loader = StrictLoader(stream, name)
            try:
                document = loader.get_single_data()
            finally:
                loader.dispose()
    except (OSError, ValueError, OverflowError, RecursionError, yaml.YAMLError) as exc:
        raise TemplateConfigError(f'{name}: unable to read catalog fragment: {exc}') from exc
    if not isinstance(document, Mapping):
        raise TemplateConfigError(f'{name}: catalog fragment must contain a YAML mapping')
    _validate_fragment(document, name)
    return document


def load_source(root_path: Path, root_doc: Mapping) -> CatalogSource:
    """Resolve, order and parse includes for an already-parsed root document."""
    if 'include' not in root_doc:
        return CatalogSource(root_doc, (), str(root_path), ())
    patterns = root_doc['include']
    if not isinstance(patterns, list) or not patterns or any(
        not isinstance(pattern, str) or not pattern or '\0' in pattern for pattern in patterns
    ):
        raise TemplateConfigError(f'{root_path}: include must be a nonempty list of relative glob patterns')
    try:
        root = root_path.parent.resolve(strict=True)
        root_file = root_path.resolve()
    except (OSError, RuntimeError) as exc:
        raise TemplateConfigError(f'{root_path}: unable to resolve catalog root: {exc}') from exc
    files = []
    paths = []
    seen = set()
    for pattern in patterns:
        parts = _pattern_parts(pattern, root_path)
        try:
            matches = _matches(root, parts)
            matches = {name: path for name, path in matches.items() if path != root_file}
            if not matches:
                raise TemplateConfigError(
                    f'{root_path}: include pattern {pattern!r} matches no files (the root file is never included)')
            for name in sorted(matches, key=os.fsencode):
                path = matches[name]
                if path in seen:
                    continue
                if not stat.S_ISREG(path.stat().st_mode):
                    raise TemplateConfigError(f'{name}: include target is not a regular file')
                files.append((name, _read_fragment(path, name)))
                paths.append(path)
                seen.add(path)
        except (OSError, RuntimeError) as exc:
            raise TemplateConfigError(f'{root_path}: unable to resolve include pattern {pattern!r}: {exc}') from exc
    return CatalogSource(root_doc, tuple(files), str(root_path), tuple(paths))


def merge_sources(source: CatalogSource) -> dict[str, Any]:
    """Combine declarations in source order into a standalone v2 document."""
    document, _, _ = _merge_documents(source.root, source.files, root_name=source.root_name)
    document.pop('include', None)
    return document
