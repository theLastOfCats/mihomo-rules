#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.15"
# dependencies = [
#   "PyYAML>=6.0.5,<7",
#   "tree-sitter>=0.27,<0.28",
#   "tree-sitter-kotlin>=1.1,<2",
# ]
# ///
"""Generate Mihomo manga YAML and MRS rule providers from Kotatsu parser sources.

The script writes its outputs beside itself and reads parser sources from an explicit
Kotatsu checkout. Run it from this rule repository:

    uv run generate_manga_yaml.py \
        --source-root /path/to/kotatsu-parsers-redo \
        --mihomo /path/to/mihomo

Use ``--output`` and ``--mrs-output`` to write alternate provider paths.

Parser sources are parsed with tree-sitter (Kotlin grammar) and hosts are
extracted from the syntax tree: ``ConfigKey.Domain`` calls, template
constructor domains after ``MangaParserSource.X``, named ``domain =`` /
collection arguments, ``otherDomain`` properties, functional host variables and
http literals, and image URLs rewritten via ``String.replace``.
"""

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path

import tree_sitter_kotlin as kotlin_grammar
import yaml
from tree_sitter import Language, Node, Parser

RULES_ROOT = Path(__file__).resolve().parent
PARSER_SOURCE_RELATIVE_PATH = Path("src/main/kotlin/org/koitharu/kotatsu/parsers/site")
DEFAULT_OUTPUT = RULES_ROOT / "manga.yaml"
DEFAULT_MRS_OUTPUT = RULES_ROOT / "manga.mrs"

HOST_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}(?:\.[a-z]{2,})?$",
)
FILE_EXTENSION_RE = re.compile(
    r"\.(?:php|html?|jpg|jpeg|png|gif|webp|css|js|json|svg|xml|txt|asp|aspx)$",
    re.IGNORECASE,
)
SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
HTTP_URL_LITERAL_RE = re.compile(
    r'"(?P<value>https?://[a-z0-9][a-z0-9.-]*\.[a-z]{2,}[^"]*)"',
    re.IGNORECASE,
)
IDENTIFIER_TYPES = frozenset({"identifier", "simple_identifier"})
COLLECTION_CALLS = frozenset({"arrayOf", "listOf", "setOf"})
NAMED_COLLECTION_ARGUMENTS = frozenset({"siteDomains", "domains", "domainArray", "domainList"})
CALL_TYPES = frozenset({"call_expression", "constructor_invocation"})

# Public infrastructure belongs to unrelated applications too; do not route it all
# through the manga proxy. Narrow source-owned subdomains remain eligible.
GENERIC_INFRASTRUCTURE = frozenset(
    {
        "google.com",
        "googleapis.com",
        "gstatic.com",
        "ggpht.com",
        "googleusercontent.com",
        "googlevideo.com",
        "github.com",
        "githubusercontent.com",
        "github.io",
        "git.io",
        "wordpress.com",
        "wp.com",
        "weserv.nl",
        "statically.io",
        "b-cdn.net",
        "regru.cloud",
        "cloudfront.net",
        "jsdelivr.net",
        "cdnjs.net",
        "bootstrapcdn.com",
        "akamaihd.net",
        "akamaized.net",
    },
)
EXPLICIT_EXCLUSIONS = frozenset({"kotatsu.intercept", "sceneario.com"})
FUNCTIONAL_NAME_FRAGMENTS = ("api", "cdn", "image", "img", "static", "media", "asset", "base")


Source = tuple[Path, bytes]


def load_kotlin_sources(root: Path) -> list[Source]:
    """Read the parser tree once, in deterministic order."""
    return [
        (path, path.read_bytes())
        for path in sorted(root.rglob("*.kt"))
    ]


def _decode(node: Node, source: bytes) -> str:
    """Return the source text covered by a syntax node."""
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "'": "'", "\\": "\\", "$": "$"}


def _unescape(value: str) -> str:
    """Resolve Kotlin escape sequences in a regular string literal body."""
    if "\\" not in value:
        return value
    out: list[str] = []
    index = 0
    while index < len(value):
        char = value[index]
        if char != "\\" or index + 1 >= len(value):
            out.append(char)
            index += 1
            continue
        nxt = value[index + 1]
        if nxt == "u" and index + 6 <= len(value):
            try:
                out.append(chr(int(value[index + 2 : index + 6], 16)))
                index += 6
                continue
            except ValueError:
                pass
        out.append(_ESCAPES.get(nxt, nxt))
        index += 2
    return "".join(out)


def _string_parts(node: Node, source: bytes) -> tuple[str, bool] | None:
    """Return (literal body, is_raw) for a string literal node, else None."""
    if node.type not in ("string_literal", "multiline_string_literal"):
        return None
    text = _decode(node, source)
    if text.startswith('"""') and text.endswith('"""') and len(text) >= 6:
        return text[3:-3], True
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        return _unescape(text[1:-1]), False
    return None


def _iter_nodes(root: Node) -> Iterator[Node]:
    """Yield every node of a syntax tree in preorder."""
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def _navigation_parts(node: Node, source: bytes) -> list[str]:
    """Split a navigation expression like ``ConfigKey.Domain`` into identifiers."""
    if node.type in IDENTIFIER_TYPES:
        return [_decode(node, source)]
    if node.type == "navigation_expression" and node.children:
        member = node.children[-1]
        member_parts = (
            [_decode(member, source)] if member.type in IDENTIFIER_TYPES else []
        )
        return _navigation_parts(node.children[0], source) + member_parts
    return []


def _member_name(node: Node, source: bytes) -> str | None:
    """Return the called member name of a callee node, if it has one."""
    if node.type in IDENTIFIER_TYPES:
        return _decode(node, source)
    if node.type == "navigation_expression" and node.children:
        member = node.children[-1]
        if member.type in IDENTIFIER_TYPES:
            return _decode(member, source)
    return None


def _is_collection_call(node: Node, source: bytes) -> bool:
    """Return whether the node is an arrayOf/listOf/setOf call."""
    if node.type != "call_expression":
        return False
    callee = node.children[0] if node.children else None
    return (
        callee is not None
        and callee.type in IDENTIFIER_TYPES
        and _decode(callee, source) in COLLECTION_CALLS
    )


def _value_arguments(call: Node) -> list[Node]:
    """Return the value_argument children of a call or constructor invocation."""
    for child in call.children:
        if child.type == "value_arguments":
            return [arg for arg in child.children if arg.type == "value_argument"]
    return []


def _argument_value(argument: Node, source: bytes) -> tuple[str | None, Node | None]:
    """Return (named-argument name, value node) for a value_argument."""
    parts = [child for child in argument.children if child.type != "*"]
    if not parts:
        return None, None
    first = parts[0]
    if len(parts) > 1 and first.type in IDENTIFIER_TYPES:
        return _decode(first, source), parts[-1]
    return None, first


def _property_parts(node: Node, source: bytes) -> tuple[str | None, Node | None]:
    """Return (variable name, initializer node) for a property declaration."""
    name: str | None = None
    initializer: Node | None = None
    for child in node.children:
        if child.type == "variable_declaration":
            for part in child.children:
                if part.type in IDENTIFIER_TYPES:
                    name = _decode(part, source)
                    break
        elif child.type != "modifiers":
            initializer = child
    return name, initializer


class _Constants:
    """String and collection constants indexed per file, with global fallback."""

    def __init__(self) -> None:
        self._file_strings: dict[str, dict[str, list[str]]] = {}
        self._file_collections: dict[str, dict[str, list[list[str]]]] = {}
        self._global_strings: dict[str, list[str]] = {}
        self._global_collections: dict[str, list[list[str]]] = {}

    def add_string(self, file_key: str, name: str, value: str) -> None:
        self._file_strings.setdefault(file_key, {}).setdefault(name, []).append(value)
        self._global_strings.setdefault(name, []).append(value)

    def add_collection(self, file_key: str, name: str, values: list[str]) -> None:
        self._file_collections.setdefault(file_key, {}).setdefault(name, []).append(values)
        self._global_collections.setdefault(name, []).append(values)

    def resolve(self, file_key: str, name: str) -> list[str]:
        """Resolve a name in the same file first, then by global union."""
        resolved: list[str] = []
        for value in self._file_strings.get(file_key, {}).get(name, []):
            resolved.append(value)
        for values in self._file_collections.get(file_key, {}).get(name, []):
            resolved.extend(values)
        if resolved:
            return resolved
        resolved.extend(self._global_strings.get(name, []))
        for values in self._global_collections.get(name, []):
            resolved.extend(values)
        return resolved


def _resolve_value(
    node: Node | None,
    source: bytes,
    file_key: str,
    constants: _Constants,
) -> Iterator[str]:
    """Resolve a value node: string literal, identifier, or collection call."""
    if node is None:
        return
    parts = _string_parts(node, source)
    if parts is not None:
        yield parts[0]
        return
    if node.type in IDENTIFIER_TYPES:
        yield from constants.resolve(file_key, _decode(node, source))
        return
    if _is_collection_call(node, source):
        for argument in _value_arguments(node):
            _, value_node = _argument_value(argument, source)
            yield from _resolve_value(value_node, source, file_key, constants)
        return
    if node.type in ("if_expression", "when_expression", "parenthesized_expression") or (
        node.type == "binary_expression"
        and any(_decode(child, source) == "?:" for child in node.children)
    ):
        for child in node.children:
            yield from _resolve_value(child, source, file_key, constants)


def is_functional_host_variable(name: str) -> bool:
    """Recognize parser variables that identify an API, image, or CDN endpoint."""
    lower_name = name.lower()
    return any(fragment in lower_name for fragment in FUNCTIONAL_NAME_FRAGMENTS)


def normalize_host(value: str) -> str | None:
    """Normalize a host or URL literal and reject non-host values."""
    candidate = SCHEME_RE.sub("", value.strip().strip('"'))
    candidate = candidate.split("/", 1)[0]
    candidate = candidate.split("?", 1)[0]
    candidate = candidate.split("#", 1)[0]
    candidate = candidate.split(":", 1)[0].split("$", 1)[0].lower()

    if not candidate or " " in candidate:
        return None
    if FILE_EXTENSION_RE.search(candidate) or not HOST_RE.fullmatch(candidate):
        return None
    return candidate


def is_excluded(host: str) -> bool:
    """Return whether host belongs to broad generic infrastructure or explicit noise."""
    if host in EXPLICIT_EXCLUSIONS or host.endswith(".intercept"):
        return True
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in GENERIC_INFRASTRUCTURE
    )


def deduplicate_suffixes(hosts: Iterable[str]) -> list[str]:
    """Keep only the shortest suffix; it already covers each of its subdomains."""
    kept: set[str] = set()
    for host in sorted(set(hosts), key=lambda value: (value.count("."), value)):
        if not any(host.endswith("." + suffix) for suffix in kept):
            kept.add(host)
    return sorted(kept)


def collect_domain_suffixes(sources: Iterable[Source]) -> list[str]:
    """Collect, normalize, filter, and suffix-deduplicate all parser endpoints."""
    parsed: list[tuple[str, bytes, Node]] = []
    parser = Parser(Language(kotlin_grammar.language()))
    error_files = 0
    for path, source in sources:
        if isinstance(source, str):
            source = source.encode("utf-8")
        tree = parser.parse(source)
        if tree is None:
            error_files += 1
            continue
        if tree.root_node.has_error:
            error_files += 1
        parsed.append((str(path), source, tree.root_node))

    if error_files:
        print(
            f"Warning: Kotlin grammar reported errors in {error_files} file(s); "
            "extracting from recovered trees.",
            file=sys.stderr,
        )

    constants = _Constants()
    per_file_nodes: list[tuple[str, bytes, list[Node], list[Node], list[Node], list[Node]]] = []
    for file_key, source, root in parsed:
        properties: list[Node] = []
        calls: list[Node] = []
        arguments: list[Node] = []
        strings: list[Node] = []
        for node in _iter_nodes(root):
            if node.type == "property_declaration":
                properties.append(node)
            elif node.type in CALL_TYPES:
                calls.append(node)
            elif node.type == "value_argument":
                arguments.append(node)
            elif node.type in ("string_literal", "multiline_string_literal"):
                strings.append(node)
        per_file_nodes.append((file_key, source, properties, calls, arguments, strings))

        for prop in properties:
            name, initializer = _property_parts(prop, source)
            if name is None or initializer is None:
                continue
            parts = _string_parts(initializer, source)
            if parts is not None:
                constants.add_string(file_key, name, parts[0])
            elif _is_collection_call(initializer, source):
                values: list[str] = []
                for argument in _value_arguments(initializer):
                    _, value_node = _argument_value(argument, source)
                    arg_parts = (
                        _string_parts(value_node, source) if value_node is not None else None
                    )
                    if arg_parts is not None:
                        values.append(arg_parts[0])
                constants.add_collection(file_key, name, values)

    candidates: set[str] = set()

    for file_key, source, properties, calls, arguments, strings in per_file_nodes:
        for prop in properties:
            name, initializer = _property_parts(prop, source)
            if name is None or initializer is None:
                continue
            if (
                name == "otherDomain"
                or name in NAMED_COLLECTION_ARGUMENTS
                or is_functional_host_variable(name)
            ):
                candidates.update(
                    _resolve_value(initializer, source, file_key, constants)
                )

        for call in calls:
            if not call.children:
                continue
            callee = call.children[0]
            call_arguments = _value_arguments(call)

            if _navigation_parts(callee, source)[-2:] == ["ConfigKey", "Domain"]:
                for argument in call_arguments:
                    _, value_node = _argument_value(argument, source)
                    candidates.update(
                        _resolve_value(value_node, source, file_key, constants)
                    )

            source_index = None
            for index, argument in enumerate(call_arguments):
                _, value_node = _argument_value(argument, source)
                if value_node is None:
                    continue
                parts = _navigation_parts(value_node, source)
                if len(parts) >= 2 and parts[0] == "MangaParserSource":
                    source_index = index
                    break
            if source_index is not None:
                consumed_string = False
                for argument in call_arguments[source_index + 1 :]:
                    _, value_node = _argument_value(argument, source)
                    arg_parts = (
                        _string_parts(value_node, source) if value_node is not None else None
                    )
                    if arg_parts is None:
                        break
                    candidates.add(arg_parts[0])
                    consumed_string = True
                if not consumed_string and source_index + 1 < len(call_arguments):
                    _, value_node = _argument_value(
                        call_arguments[source_index + 1], source
                    )
                    candidates.update(
                        _resolve_value(value_node, source, file_key, constants)
                    )

            if _member_name(callee, source) == "replace" and len(call_arguments) >= 2:
                _, value_node = _argument_value(call_arguments[1], source)
                candidates.update(
                    _resolve_value(value_node, source, file_key, constants)
                )

        for argument in arguments:
            arg_name, value_node = _argument_value(argument, source)
            if arg_name == "domain":
                candidates.update(
                    _resolve_value(value_node, source, file_key, constants)
                )
            elif arg_name in NAMED_COLLECTION_ARGUMENTS:
                candidates.update(
                    _resolve_value(value_node, source, file_key, constants)
                )

        for node in strings:
            parts = _string_parts(node, source)
            if parts is None:
                continue
            value, is_raw = parts
            if value.startswith(("http://", "https://")):
                candidates.add(value)
            if is_raw:
                for match in HTTP_URL_LITERAL_RE.finditer(value):
                    candidates.add(match.group("value"))

    normalized: set[str] = set()
    for candidate in candidates:
        host = normalize_host(candidate)
        if host is None:
            continue
        host = host.removeprefix("www.")
        if not is_excluded(host):
            normalized.add(host)

    return deduplicate_suffixes(normalized)


def write_rule_provider(output: Path, domains: Iterable[str]) -> None:
    """Write the complete YAML provider from a regular Python mapping."""
    rule_provider = {"payload": [f"+.{domain}" for domain in domains]}
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as stream:
        yaml.safe_dump(
            rule_provider,
            stream,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        )


def write_mrs_rule_provider(mihomo: Path, yaml_output: Path, mrs_output: Path) -> None:
    """Convert a Mihomo YAML domain provider to its MRS representation."""
    mrs_output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            str(mihomo),
            "convert-ruleset",
            "domain",
            "yaml",
            str(yaml_output),
            str(mrs_output),
        ],
        check=True,
    )


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-root",
        type=Path,
        required=True,
        help="root of the Kotatsu parser checkout",
    )
    parser.add_argument(
        "--mihomo",
        type=Path,
        required=True,
        help="Mihomo executable used to convert YAML to MRS",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help="destination YAML file (default: manga.yaml beside this script)",
    )
    parser.add_argument(
        "--mrs-output",
        type=Path,
        default=DEFAULT_MRS_OUTPUT,
        help="destination MRS file (default: manga.mrs beside this script)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    source_root = arguments.source_root.expanduser().resolve()
    parser_root = source_root / PARSER_SOURCE_RELATIVE_PATH
    mihomo = arguments.mihomo.expanduser().resolve()

    if not parser_root.is_dir():
        print(f"Parser source directory does not exist: {parser_root}", file=sys.stderr)
        return 1
    if not mihomo.is_file():
        print(f"Mihomo executable does not exist: {mihomo}", file=sys.stderr)
        return 1

    sources = load_kotlin_sources(parser_root)
    domains = collect_domain_suffixes(sources)
    if not domains:
        print("No manga domain suffixes were extracted.", file=sys.stderr)
        return 1

    yaml_output = arguments.output.expanduser().resolve()
    mrs_output = arguments.mrs_output.expanduser().resolve()
    if yaml_output == mrs_output:
        print("YAML and MRS outputs must use distinct paths.", file=sys.stderr)
        return 1

    write_rule_provider(yaml_output, domains)
    try:
        write_mrs_rule_provider(mihomo, yaml_output, mrs_output)
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"Failed to generate MRS rule provider: {error}", file=sys.stderr)
        return 1

    for output in (yaml_output, mrs_output):
        try:
            display_path = output.relative_to(RULES_ROOT)
        except ValueError:
            display_path = output
        print(f"Wrote {len(domains)} domain suffixes to {display_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
