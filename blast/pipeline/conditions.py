"""Stage conditions (``when`` and ``stop_if``): a small expression over stage outputs.

The text is parsed with ``ast`` in eval mode and only the node types handled below are accepted; it
is interpreted here and never compiled, ``eval``'d or ``exec``'d.

    gate.verdict == 'keep' and not pre.skip          'x' in pre.tags or main.count >= 2

A dotted name reads a stage's output; a skipped stage or a missing key reads as ``null``. Literals are
strings, numbers, ``true``, ``false``, ``null`` and, after ``in``, a list of them. An ordering or
``in`` test whose values cannot be compared is false; evaluated with ``strict``, such a test between
two values that are not null raises TypeError instead.
"""
from __future__ import annotations

import ast
import operator
from dataclasses import dataclass
from typing import Any, Collection, Mapping

CONSTANTS = {"true": True, "false": False, "null": None}
_ORDER = {ast.Lt: operator.lt, ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}


@dataclass(frozen=True)
class Condition:
    text: str
    tree: ast.expr  # already checked against the grammar

    def evaluate(self, values: Mapping[str, Any], *, strict: bool = False) -> bool:
        """``values`` is {stage name: output}."""
        return bool(_value(self.tree, values, strict))


def parse_condition(text: Any, names: Collection[str], *, flat: bool = False) -> Condition:
    """The condition ``text`` over the stages ``names``; ValueError if it is outside the grammar.
    ``flat``: a name takes at most one key, the reference syntax of pipeline.yaml."""
    if not isinstance(text, str):
        raise ValueError(f"a condition is a string, got {text!r}")
    try:
        tree = ast.parse(text, mode="eval").body
        _check(tree, names)
        if flat and any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Attribute) for n in ast.walk(tree)):
            raise ValueError("a reference is <name> or <name>.<key>")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        raise ValueError(f"condition {text!r}: {e}") from e
    return Condition(text, tree)


def _check(node: ast.expr, names: Collection[str]) -> None:
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check(value, names)
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        _check(node.operand, names)
    elif isinstance(node, ast.Compare):
        if len(node.ops) != 1:
            raise ValueError("comparisons cannot be chained")
        op, right = node.ops[0], node.comparators[0]
        if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn, *_ORDER)):
            raise ValueError(f"operator {type(op).__name__} is not supported")
        _check(node.left, names)
        if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, ast.List):
            for item in right.elts:
                _check(item, names)
        else:
            _check(right, names)
    elif isinstance(node, ast.Constant):
        if type(node.value) not in (str, int, float):
            raise ValueError(f"literal {node.value!r} is not supported (use true, false, null)")
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        if not (isinstance(node.operand, ast.Constant) and type(node.operand.value) in (int, float)):
            raise ValueError("- only applies to a number")
    elif isinstance(node, ast.Name) and node.id in CONSTANTS:
        return
    else:
        _check_path(node, names)


def _check_path(node: ast.expr, names: Collection[str]) -> None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        raise ValueError(f"{type(node).__name__} is not supported")
    parts.append(node.id)
    if any(p.startswith("_") for p in parts):
        raise ValueError("names cannot start with an underscore")
    if node.id not in names:
        raise ValueError(f"{node.id!r} is not a stage this condition can read")


def _value(node: ast.expr, values: Mapping[str, Any], strict: bool) -> Any:
    if isinstance(node, ast.BoolOp):
        results = (bool(_value(v, values, strict)) for v in node.values)
        return all(results) if isinstance(node.op, ast.And) else any(results)
    if isinstance(node, ast.UnaryOp):
        operand = _value(node.operand, values, strict)
        return not operand if isinstance(node.op, ast.Not) else -operand
    if isinstance(node, ast.Compare):
        return _compare(node.ops[0], _value(node.left, values, strict),
                        _value(node.comparators[0], values, strict), strict)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.List):
        return [_value(v, values, strict) for v in node.elts]
    if isinstance(node, ast.Name):
        return CONSTANTS[node.id] if node.id in CONSTANTS else values.get(node.id)
    if isinstance(node, ast.Attribute):
        owner = _value(node.value, values, strict)
        return owner.get(node.attr) if isinstance(owner, Mapping) else None
    raise ValueError(f"{type(node).__name__} is not supported")  # unreachable after _check


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, bool) == isinstance(b, bool) and a == b  # true is not 1


def _compare(op: ast.cmpop, left: Any, right: Any, strict: bool) -> bool:
    if isinstance(op, (ast.Eq, ast.NotEq)):
        return _same(left, right) is isinstance(op, ast.Eq)
    try:
        if isinstance(op, ast.In):
            return left in right if isinstance(right, str) else any(_same(left, r) for r in right)
        if isinstance(op, ast.NotIn):
            return left not in right if isinstance(right, str) else not any(_same(left, r) for r in right)
        return bool(_ORDER[type(op)](left, right))
    except TypeError:  # null, or types that do not compare
        if strict and left is not None and right is not None:
            raise
        return False


__all__ = ["CONSTANTS", "Condition", "parse_condition"]
