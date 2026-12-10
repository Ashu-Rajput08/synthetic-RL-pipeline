"""Deterministic, source-preserving AST mutation catalog."""
from __future__ import annotations

import ast
import difflib
import hashlib
import io
import itertools
import json
import re
import tokenize
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATOR_VERSION = "2.1.0"
MAX_COMPOSITES_PER_FILE = 20


@dataclass(frozen=True)
class Mutation:
    site_id: str
    kind: str
    lineno: int
    column: int
    function: str
    node_lineno: int
    node_column: int
    operator_index: int | None
    start: int
    end: int
    old: str
    new: str

    def public(self) -> dict:
        result = asdict(self)
        result.pop("start")
        result.pop("end")
        return result


class _Functions(ast.NodeVisitor):
    def __init__(self) -> None:
        self.name = "module"
        self.names: dict[tuple[int, int], str] = {}

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        previous = self.name
        self.name = node.name
        self.generic_visit(node)
        self.name = previous

    visit_AsyncFunctionDef = visit_FunctionDef

    def generic_visit(self, node: ast.AST) -> None:
        if hasattr(node, "lineno"):
            self.names[(node.lineno, node.col_offset)] = self.name
        super().generic_visit(node)


def _offsets(source: str) -> list[int]:
    result = [0]
    for line in source.splitlines(keepends=True):
        result.append(result[-1] + len(line))
    return result


def _char_column(lines: list[str], lineno: int, byte_column: int) -> int:
    raw = lines[lineno - 1].encode("utf-8")[:byte_column]
    return len(raw.decode("utf-8"))


def _tokens(source: str) -> list[tokenize.TokenInfo]:
    return list(tokenize.generate_tokens(io.StringIO(source).readline))


def find_mutations(source: str, relative_path: str) -> list[Mutation]:
    tree = ast.parse(source, filename=relative_path)
    function_map = _Functions()
    function_map.visit(tree)
    lines = source.splitlines(keepends=True)
    starts = _offsets(source)
    tokens = _tokens(source)
    sites: list[Mutation] = []

    def add(kind: str, node: ast.AST, start: tuple[int, int], end: tuple[int, int], new_token: str, operator_index: int | None = None) -> None:
        sl, sc = start
        el, ec = end
        begin = starts[sl - 1] + sc
        finish = starts[el - 1] + ec
        old = source[begin:finish]
        site_key = f"{relative_path}:{sl}:{sc}:{kind}:{old}"
        node_col = _char_column(lines, node.lineno, node.col_offset)
        sites.append(Mutation(site_key, kind, sl, sc, function_map.names.get((node.lineno, node.col_offset), "module"), node.lineno, node_col, operator_index, begin, finish, old, new_token))

    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            left = node.left
            for op_index, (op, right) in enumerate(zip(node.ops, node.comparators)):
                supported = None
                if isinstance(op, ast.LtE):
                    supported = ("boundary_comparison", "<")
                elif isinstance(op, ast.GtE):
                    supported = ("boundary_comparison", ">")
                elif isinstance(op, ast.Eq):
                    supported = ("equality_guard", "!=")
                elif isinstance(op, ast.NotEq):
                    supported = ("equality_guard", "==")
                elif isinstance(op, ast.Is) and isinstance(right, ast.Constant) and right.value is None:
                    supported = ("none_guard", "is not")
                elif isinstance(op, ast.IsNot) and isinstance(right, ast.Constant) and right.value is None:
                    supported = ("none_guard", "is")
                if supported:
                    left_end = (left.end_lineno, _char_column(lines, left.end_lineno, left.end_col_offset))
                    right_start = (right.lineno, _char_column(lines, right.lineno, right.col_offset))
                    tok = next((t for t in tokens if t.string in {"<=", ">=", "==", "!=", "is"} and t.start >= left_end and t.end <= right_start), None)
                    if tok:
                        end = tok.end
                        old = tok.string
                        if isinstance(op, ast.IsNot):
                            not_token = next((t for t in tokens if t.string == "not" and t.start >= tok.end and t.end <= right_start and not source[starts[tok.end[0] - 1] + tok.end[1]:starts[t.start[0] - 1] + t.start[1]].strip()), None)
                            if not_token:
                                end = not_token.end
                                old = "is not"
                        add(supported[0], node, tok.start, end, supported[1], op_index)
                left = right

        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub)):
            left_end = (node.left.end_lineno, _char_column(lines, node.left.end_lineno, node.left.end_col_offset))
            right_start = (node.right.lineno, _char_column(lines, node.right.lineno, node.right.col_offset))
            tok = next((t for t in tokens if t.type == tokenize.OP and t.string in {"+", "-"} and t.start >= left_end and t.end <= right_start), None)
            if tok:
                add("arithmetic_offset", node, tok.start, tok.end, "+" if tok.string == "-" else "-")

        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            replacements = {
                "Europe/London": ("timezone_constant", "UTC"),
                "startTime": ("column_key", "start_time"),
                "publishTime": ("column_key", "publish_time"),
                "generation": ("column_key", "output"),
                "date": ("column_key", "day"),
                "localTime": ("column_key", "local_time"),
            }
            replacement = replacements.get(node.value)
            if replacement:
                start = (node.lineno, _char_column(lines, node.lineno, node.col_offset))
                end = (node.end_lineno, _char_column(lines, node.end_lineno, node.end_col_offset))
                token = next((t for t in tokens if t.type == tokenize.STRING and t.start == start and t.end == end), None)
                if token:
                    literal = token.string
                    match = re.match(r"(?i)^([rubf]*)(\"\"\"|'''|\"|')", literal)
                    prefix, quote = (match.group(1), match.group(2)) if match else ("", "'")
                    escaped = replacement[1].replace("\\", "\\\\").replace(quote[-1], "\\" + quote[-1])
                    new_literal = f"{prefix}{quote}{escaped}{quote}"
                    add(replacement[0], node, token.start, token.end, new_literal)

    return sorted(sites, key=lambda site: (site.start, site.end, site.kind))


class _AstMutation(ast.NodeTransformer):
    """Semantic mirror used to verify source-span edits before returning them."""

    def __init__(self, targets: set[str], source: str, relative_path: str):
        self.lines = source.splitlines(keepends=True)
        self.sites = {site.site_id: site for site in find_mutations(source, relative_path)}
        self.selected = {self.sites[key] for key in targets}
        self.nodes = {(site.node_lineno, site.node_column): site for site in self.selected}

    def _site(self, node: ast.AST) -> Mutation | None:
        column = _char_column(self.lines, node.lineno, node.col_offset)
        return self.nodes.get((node.lineno, column))

    def visit_Compare(self, node: ast.Compare):
        self.generic_visit(node)
        site = self._site(node)
        if site and site.kind in {"boundary_comparison", "equality_guard", "none_guard"} and site.operator_index is not None:
            mapping = {"<=": ast.Lt, ">=": ast.Gt, "==": ast.NotEq, "!=": ast.Eq, "is": ast.IsNot, "is not": ast.Is}
            node.ops[site.operator_index] = mapping[site.old]()
        return node

    def visit_BinOp(self, node: ast.BinOp):
        self.generic_visit(node)
        site = self._site(node)
        if site and site.kind == "arithmetic_offset":
            node.op = ast.Sub() if site.old == "+" else ast.Add()
        return node

    def visit_Constant(self, node: ast.Constant):
        site = self._site(node)
        if site and site.kind in {"timezone_constant", "column_key"}:
            node.value = ast.literal_eval(site.new)
        return node


def mutate(source: str, relative_path: str, mutations: list[Mutation]) -> str:
    edits = sorted(mutations, key=lambda item: item.start)
    for previous, current in zip(edits, edits[1:]):
        if previous.end > current.start:
            raise ValueError("Overlapping mutation sites are not allowed")
    mutated = source
    for site in reversed(edits):
        mutated = mutated[:site.start] + site.new + mutated[site.end:]
    original_tree = ast.parse(source, filename=relative_path)
    semantic_tree = _AstMutation({item.site_id for item in mutations}, source, relative_path).visit(original_tree)
    ast.fix_missing_locations(semantic_tree)
    parsed_tree = ast.parse(mutated, filename=relative_path)
    # Invoke ast.unparse as a syntax/AST round-trip check; keep the source-preserving text for patches.
    ast.parse(ast.unparse(semantic_tree), filename=relative_path)
    if ast.dump(semantic_tree, include_attributes=False) != ast.dump(parsed_tree, include_attributes=False):
        raise ValueError("Source edit does not match the AST mutation")
    return mutated


def _candidate(relative_path: str, clean: str, selected: list[Mutation]) -> dict:
    broken = mutate(clean, relative_path, selected)
    payload = {
        "generator_version": GENERATOR_VERSION,
        "target_file": relative_path,
        "clean_sha256": hashlib.sha256(clean.encode("utf-8")).hexdigest(),
        "mutations": [site.public() for site in selected],
        "broken_sha256": hashlib.sha256(broken.encode("utf-8")).hexdigest(),
    }
    candidate_id = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]
    diff = "".join(difflib.unified_diff(broken.splitlines(keepends=True), clean.splitlines(keepends=True), fromfile=f"a/{relative_path}", tofile=f"b/{relative_path}", n=3))
    return {"candidate_id": f"cand-{candidate_id}", "target_file": relative_path, "clean_code": clean, "broken_code": broken, "mutations": [site.public() for site in selected], "golden_patch": diff, "clean_sha256": payload["clean_sha256"], "broken_sha256": payload["broken_sha256"]}


def candidates(path: Path, max_composites: int = MAX_COMPOSITES_PER_FILE) -> list[dict]:
    clean = path.read_text(encoding="utf-8")
    relative_path = path.resolve().relative_to(ROOT).as_posix()
    sites = find_mutations(clean, relative_path)
    result = []
    seen: set[str] = set()
    for site in sites:
        item = _candidate(relative_path, clean, [site])
        if item["broken_sha256"] not in seen:
            seen.add(item["broken_sha256"])
            result.append(item)
    # Enumerate deterministic, balanced pairs across mutation kinds and functions.
    pairs = []
    for left, right in itertools.combinations(sites, 2):
        if left.site_id == right.site_id and left.kind == right.kind:
            continue
        if (left.start, left.end) == (right.start, right.end):
            continue
        if (left.node_lineno, left.node_column) == (right.node_lineno, right.node_column):
            continue
        pairs.append((left, right))
    pairs.sort(key=lambda pair: (pair[0].kind == pair[1].kind, pair[0].function == pair[1].function, pair[0].site_id, pair[1].site_id))
    for left, right in pairs[:max_composites]:
        item = _candidate(relative_path, clean, [left, right])
        if item["broken_sha256"] not in seen:
            seen.add(item["broken_sha256"])
            result.append(item)
    return result


def candidate_for_sites(path: Path, site_ids: list[str]) -> dict:
    """Create one explicit composite from previously ablated singleton sites."""
    clean = path.read_text(encoding="utf-8")
    relative_path = path.resolve().relative_to(ROOT).as_posix()
    by_id = {site.site_id: site for site in find_mutations(clean, relative_path)}
    if len(site_ids) < 2 or len(set(site_ids)) != len(site_ids):
        raise ValueError("A composite requires at least two distinct mutation sites")
    try:
        selected = [by_id[site_id] for site_id in site_ids]
    except KeyError as exc:
        raise ValueError(f"Mutation site not found in clean input: {exc.args[0]}") from exc
    if len({(site.node_lineno, site.node_column, site.kind) for site in selected}) != len(selected):
        raise ValueError("A composite cannot mutate the same AST node more than once")
    return _candidate(relative_path, clean, selected)
