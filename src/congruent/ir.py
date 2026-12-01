"""AST -> normalized typed IR (pipeline stage 0).

Both the differential tester and (at M1) the symbolic engine consume this IR
rather than raw `ast` nodes, so the rules of the supported v1 subset live in
exactly one place.

Supported subset (v1):
    - `def` with type-annotated positional parameters (int, bool, str, list[int])
    - `return <expr>`
    - assignment to a name: `x = <expr>` (and augmented `x += <expr>`)
    - `if` / `elif` / `else`
    - conditional expressions: `a if c else b`
    - integer arithmetic: + - * // %   (and unary -)
    - comparisons: < <= > >= == !=   (including chained: a < b < c)
    - boolean logic: and / or / not
    - integer and boolean literals
    - `for <var> in range(...)` bounded loops, with `return`/`break`/`continue`
    - `list[int]` inputs: `len(xs)`, `xs[i]` (read), `for x in xs` iteration
    - building/returning `list[int]`: list literals `[a, b]` and `+` concatenation
    - bounded `str` (sequence of code points): literals, `len`, `==`/`!=`, `+`,
      indexing, and iteration; a character is a length-1 string

Out of scope (raise `UnsupportedConstruct` loudly — never ignored):
    while, recursion-via-call, floats, I/O, global mutation,
    list/attribute/subscript *assignment*, comprehensions, exceptions.
    Refusing to model a construct is what keeps verdicts honest.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass


class UnsupportedConstruct(Exception):
    """Raised when source uses a construct outside the supported v1 subset."""


# --- Expressions -----------------------------------------------------------

@dataclass(frozen=True)
class Name:
    """A variable read.

    Attributes:
        id: The variable's name.
    """
    id: str


@dataclass(frozen=True)
class Const:
    """An integer or boolean literal.

    Attributes:
        value: The value.
        type_name: "int" or "bool".
    """
    value: int | bool
    type_name: str  # "int" | "bool"


@dataclass(frozen=True)
class BinOp:
    """A binary arithmetic operation.

    Attributes:
        op: The operator: + - * // %, or C's truncating c/ and c% (from cfront.py).
        left: The left operand.
        right: The right operand.
    """
    op: str  # + - * // %   (plus c/ c% — C truncating div/rem, emitted by cfront.py)
    left: Expr
    right: Expr


@dataclass(frozen=True)
class UnaryOp:
    """A unary operation.

    Attributes:
        op: "-" or "not".
        operand: The operand.
    """
    op: str  # - | not
    operand: Expr


@dataclass(frozen=True)
class Compare:
    """A single comparison; chains are split into ``and``-ed pairs.

    Attributes:
        op: The operator: < <= > >= == !=.
        left: The left operand.
        right: The right operand.
    """
    op: str  # < <= > >= == !=
    left: Expr
    right: Expr


@dataclass(frozen=True)
class BoolOp:
    """An ``and`` or ``or`` over two or more operands.

    Attributes:
        op: "and" or "or".
        values: The operands.
    """
    op: str  # and | or
    values: tuple[Expr, ...]


@dataclass(frozen=True)
class IfExp:
    """A conditional expression, ``body if test else orelse``.

    Attributes:
        test: The condition.
        body: The value when it holds.
        orelse: The value otherwise.
    """
    test: Expr
    body: Expr
    orelse: Expr


@dataclass(frozen=True)
class Len:
    """`len(<value>)` — the length of a list.

    Attributes:
        value: The list.
    """

    value: Expr


@dataclass(frozen=True)
class Subscript:
    """`<value>[<index>]` — read an element of a list.

    Attributes:
        value: The list.
        index: The index.
    """

    value: Expr
    index: Expr


@dataclass(frozen=True)
class ListLit:
    """A list literal `[e0, e1, ...]` (including the empty list `[]`).

    Attributes:
        elements: The elements.
    """

    elements: tuple[Expr, ...]


@dataclass(frozen=True)
class StrLit:
    """A string literal `"..."` — modeled as a bounded sequence of code points.

    Attributes:
        value: The string.
    """

    value: str


Expr = Name | Const | BinOp | UnaryOp | Compare | BoolOp | IfExp | Len | Subscript | ListLit | StrLit


# --- Statements ------------------------------------------------------------

@dataclass(frozen=True)
class Return:
    """A ``return`` statement.

    Attributes:
        value: The returned expression.
    """
    value: Expr


@dataclass(frozen=True)
class Assign:
    """An assignment to a variable.

    Attributes:
        target: The variable.
        value: The assigned expression.
    """
    target: str
    value: Expr


@dataclass(frozen=True)
class If:
    """An ``if`` statement, with its ``else`` branch (empty when there is none).

    Attributes:
        test: The condition.
        body: The statements when it holds.
        orelse: The statements otherwise.
    """
    test: Expr
    body: tuple[Stmt, ...]
    orelse: tuple[Stmt, ...]


@dataclass(frozen=True)
class For:
    """`for <var> in range(<start>, <stop>)` — a bounded counting loop.

    `range(stop)` is normalized to start = literal 0. The loop is unrolled to
    `--bound` iterations (symbolic) / capped at `--bound` (concrete); inputs
    that would drive more iterations are out of scope for the verdict.

    Attributes:
        var: The loop variable.
        start: The first value.
        stop: The exclusive end.
        body: The loop's statements.
    """

    var: str
    start: Expr
    stop: Expr
    body: tuple[Stmt, ...]


@dataclass(frozen=True)
class ForEach:
    """`for <var> in <iterable>` — iteration over a list[int].

    List inputs are bounded to length `--bound`, so iterating one is always
    within the unroll bound by construction.

    Attributes:
        var: The loop variable.
        iterable: The list (or string) iterated over.
        body: The loop's statements.
    """

    var: str
    iterable: Expr
    body: tuple[Stmt, ...]


@dataclass(frozen=True)
class Break:
    """`break` — exit the nearest enclosing loop."""


@dataclass(frozen=True)
class Continue:
    """`continue` — skip to the next iteration of the nearest enclosing loop."""


Stmt = Return | Assign | If | For | ForEach | Break | Continue


@dataclass(frozen=True)
class Param:
    """A typed function parameter.

    Attributes:
        name: The parameter's name.
        type_name: "int", "bool", "str" or "list[int]".
    """
    name: str
    type_name: str  # "int" | "bool" | "str" | "list[int]"


@dataclass(frozen=True)
class Precondition:
    """An input precondition declared via a leading `assume(<expr>)` statement.

    Attributes:
        expr: The condition.
        text: Its source, for messages.
    """

    expr: Expr
    text: str  # source form, for verdict notes


@dataclass
class Function:
    """A function in the IR: its signature, its body and its preconditions.

    Attributes:
        name: The function's name.
        params: Its parameters.
        return_type: Its return type: "int", "bool", "str" or "list[int]".
        body: Its statements.
        preconditions: Its leading ``assume(...)`` conditions.
    """
    name: str
    params: list[Param]
    return_type: str
    body: tuple[Stmt, ...]
    preconditions: tuple[Precondition, ...] = ()


# --- Parsing / lowering ----------------------------------------------------

_BINOPS: dict[type, str] = {
    ast.Add: "+",
    ast.Sub: "-",
    ast.Mult: "*",
    ast.FloorDiv: "//",
    ast.Mod: "%",
}
_CMPOPS: dict[type, str] = {
    ast.Lt: "<",
    ast.LtE: "<=",
    ast.Gt: ">",
    ast.GtE: ">=",
    ast.Eq: "==",
    ast.NotEq: "!=",
}


def parse_function(source: str, name: str) -> Function:
    """Parse `source` and return the IR `Function` named `name`.

    A construct outside the v1 subset raises `UnsupportedConstruct` from the lowering.

    Args:
        source: The Python source.
        name: The function to parse.

    Returns:
        The function's IR.

    Raises:
        ValueError: If no function named `name` is found in `source`.
    """
    module = ast.parse(source)
    for node in module.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return _lower_function(node)
    raise ValueError(f"no function named {name!r} found in source")


def _lower_function(node: ast.FunctionDef) -> Function:
    if node.decorator_list:
        raise UnsupportedConstruct(f"{node.name}: decorators are not supported")
    a = node.args
    if a.vararg or a.kwarg or a.kwonlyargs:
        raise UnsupportedConstruct(f"{node.name}: only positional parameters are supported")

    params: list[Param] = []
    for arg in [*a.posonlyargs, *a.args]:
        if arg.annotation is None:
            raise UnsupportedConstruct(f"{node.name}: parameter {arg.arg!r} needs a type annotation")
        params.append(Param(arg.arg, _normalize_type(arg.annotation)))

    if node.returns is None:
        raise UnsupportedConstruct(f"{node.name}: a return type annotation is required")
    return_type = _normalize_type(node.returns)

    preconditions, rest = _extract_preconditions(_strip_docstring(node.body))
    body = _lower_block(rest)
    _check_loop_control(body, in_loop=False)
    return Function(node.name, params, return_type, body, preconditions)


def _check_loop_control(stmts: tuple[Stmt, ...], in_loop: bool) -> None:
    """`break`/`continue` are only legal inside a loop.

    Args:
        stmts: The statements to check, recursively.
        in_loop: Whether they are inside a loop.

    Raises:
        UnsupportedConstruct: If a ``break`` or ``continue`` is outside a loop.
    """
    for stmt in stmts:
        if isinstance(stmt, (Break, Continue)) and not in_loop:
            raise UnsupportedConstruct(f"{type(stmt).__name__.lower()} outside a loop")
        if isinstance(stmt, If):
            _check_loop_control(stmt.body, in_loop)
            _check_loop_control(stmt.orelse, in_loop)
        elif isinstance(stmt, (For, ForEach)):
            _check_loop_control(stmt.body, in_loop=True)


def _is_assume_call(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "assume"
    )


def _extract_preconditions(stmts: list[ast.stmt]) -> tuple[tuple[Precondition, ...], list[ast.stmt]]:
    """Peel leading `assume(<expr>)` statements off the body into preconditions.

    Args:
        stmts: The function's body.

    Returns:
        The preconditions, and the rest of the body.

    Raises:
        UnsupportedConstruct: If an ``assume`` takes anything but one argument.
    """
    preconds: list[Precondition] = []
    i = 0
    while i < len(stmts) and _is_assume_call(stmts[i]):
        node = stmts[i]
        assert isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)  # _is_assume_call
        call = node.value
        if len(call.args) != 1 or call.keywords:
            raise UnsupportedConstruct("assume(...) takes exactly one boolean argument")
        preconds.append(Precondition(_lower_expr(call.args[0]), ast.unparse(call.args[0])))
        i += 1
    return tuple(preconds), stmts[i:]


def parse_condition(source: str) -> Precondition:
    """Parse a single boolean expression (e.g. a CLI `--assume` string).

    Args:
        source: The expression.

    Returns:
        The precondition.
    """
    tree = ast.parse(source, mode="eval")
    return Precondition(_lower_expr(tree.body), source.strip())


def _strip_docstring(stmts: list[ast.stmt]) -> list[ast.stmt]:
    if (
        stmts
        and isinstance(stmts[0], ast.Expr)
        and isinstance(stmts[0].value, ast.Constant)
        and isinstance(stmts[0].value.value, str)
    ):
        return stmts[1:]
    return stmts


def _normalize_type(node: ast.expr) -> str:
    if isinstance(node, ast.Name) and node.id in {"int", "bool", "str"}:
        return node.id
    if (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id in {"list", "List"}
        and isinstance(node.slice, ast.Name)
        and node.slice.id == "int"
    ):
        return "list[int]"
    raise UnsupportedConstruct(f"unsupported type annotation: {ast.dump(node)}")


def _lower_block(stmts: list[ast.stmt]) -> tuple[Stmt, ...]:
    return tuple(_lower_stmt(s) for s in stmts)


def _lower_stmt(node: ast.stmt) -> Stmt:
    if _is_assume_call(node):
        raise UnsupportedConstruct("assume(...) is only allowed as a leading statement of the function")

    if isinstance(node, ast.Break):
        return Break()

    if isinstance(node, ast.Continue):
        return Continue()

    if isinstance(node, ast.Return):
        if node.value is None:
            raise UnsupportedConstruct("bare `return` is not supported; return a value")
        return Return(_lower_expr(node.value))

    if isinstance(node, ast.Assign):
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise UnsupportedConstruct("only single-name assignment is supported")
        return Assign(node.targets[0].id, _lower_expr(node.value))

    if isinstance(node, ast.AugAssign):
        if not isinstance(node.target, ast.Name):
            raise UnsupportedConstruct("only single-name augmented assignment is supported")
        op = _BINOPS.get(type(node.op))
        if op is None:
            raise UnsupportedConstruct(f"unsupported augmented operator: {type(node.op).__name__}")
        target = node.target.id
        return Assign(target, BinOp(op, Name(target), _lower_expr(node.value)))

    if isinstance(node, ast.If):
        return If(
            _lower_expr(node.test),
            _lower_block(node.body),
            _lower_block(node.orelse),
        )

    if isinstance(node, ast.For):
        return _lower_for(node)

    if isinstance(node, ast.Pass):
        # A no-op, but `Stmt` has no unit member and `_lower_block` maps 1:1,
        # so emit an if-False with empty branches: it encodes to nothing.
        return If(Const(False, "bool"), (), ())

    raise UnsupportedConstruct(f"unsupported statement: {type(node).__name__}")


def _lower_for(node: ast.For) -> Stmt:
    if node.orelse:
        raise UnsupportedConstruct("for/else is not supported")
    if not isinstance(node.target, ast.Name):
        raise UnsupportedConstruct("loop target must be a single name")

    body = _lower_block(node.body)  # `return` inside the loop is allowed
    it = node.iter
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range":
        if it.keywords or not 1 <= len(it.args) <= 2:
            raise UnsupportedConstruct("only range(stop) and range(start, stop) are supported")
        if len(it.args) == 1:
            start: Expr = Const(0, "int")
            stop = _lower_expr(it.args[0])
        else:
            start = _lower_expr(it.args[0])
            stop = _lower_expr(it.args[1])
        return For(node.target.id, start, stop, body)

    # Otherwise iterate an expression (expected to be a list[int]).
    return ForEach(node.target.id, _lower_expr(it), body)


def _lower_expr(node: ast.expr) -> Expr:
    if isinstance(node, ast.Name):
        return Name(node.id)

    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return Const(node.value, "bool")
        if isinstance(node.value, int):
            return Const(node.value, "int")
        if isinstance(node.value, str):
            return StrLit(node.value)
        raise UnsupportedConstruct(f"unsupported literal: {node.value!r}")

    if isinstance(node, ast.BinOp):
        op = _BINOPS.get(type(node.op))
        if op is None:
            raise UnsupportedConstruct(f"unsupported operator: {type(node.op).__name__}")
        return BinOp(op, _lower_expr(node.left), _lower_expr(node.right))

    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.USub):
            return UnaryOp("-", _lower_expr(node.operand))
        if isinstance(node.op, ast.Not):
            return UnaryOp("not", _lower_expr(node.operand))
        raise UnsupportedConstruct(f"unsupported unary operator: {type(node.op).__name__}")

    if isinstance(node, ast.BoolOp):
        op = "and" if isinstance(node.op, ast.And) else "or"
        return BoolOp(op, tuple(_lower_expr(v) for v in node.values))

    if isinstance(node, ast.Compare):
        return _lower_compare(node)

    if isinstance(node, ast.IfExp):
        return IfExp(_lower_expr(node.test), _lower_expr(node.body), _lower_expr(node.orelse))

    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "len":
            if len(node.args) != 1 or node.keywords:
                raise UnsupportedConstruct("len(...) takes exactly one argument")
            return Len(_lower_expr(node.args[0]))
        raise UnsupportedConstruct(f"unsupported call: {ast.dump(node)}")

    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Slice):
            raise UnsupportedConstruct("slice subscripts are not supported")
        return Subscript(_lower_expr(node.value), _lower_expr(node.slice))

    if isinstance(node, ast.List):
        return ListLit(tuple(_lower_expr(e) for e in node.elts))

    raise UnsupportedConstruct(f"unsupported expression: {type(node).__name__}")


def _lower_compare(node: ast.Compare) -> Expr:
    """Lower a comparison, desugaring chained `a < b < c` to `(a < b) and (b < c)`.

    Args:
        node: The comparison.

    Returns:
        The IR expression.

    Raises:
        UnsupportedConstruct: If an operator is outside the supported set.
    """
    operands = [node.left, *node.comparators]
    parts: list[Expr] = []
    for i, op_node in enumerate(node.ops):
        op = _CMPOPS.get(type(op_node))
        if op is None:
            raise UnsupportedConstruct(f"unsupported comparison: {type(op_node).__name__}")
        parts.append(Compare(op, _lower_expr(operands[i]), _lower_expr(operands[i + 1])))
    if len(parts) == 1:
        return parts[0]
    return BoolOp("and", tuple(parts))
