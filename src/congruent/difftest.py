"""Differential testing — Stage 1, the cheap prefilter.

Evaluate both functions on the same concrete inputs and compare. Boundary
inputs first (0, +/-1, INT_MIN/MAX for the width), then random sampling. A
disagreement is returned as a `Counterexample`; this stage never claims
equivalence (only the symbolic stage can — M1).

Crucially, evaluation uses a **fixed-width integer model**: every integer
result is wrapped to `int_width` two's-complement. That is what lets difftest
catch overflow bugs (e.g. the midpoint `(lo + hi) // 2` case) that would be
invisible under Python's unbounded ints. The concrete interpreter here walks
the same IR the symbolic interpreter will, so the two stages share semantics.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterable

from congruent import ir
from congruent.equiv import Counterexample
from congruent.ir import Function

# --- fixed-width integer model --------------------------------------------

def _wrap(value: int, width: int) -> int:
    """Reduce `value` to a signed `width`-bit two's-complement integer.

    Args:
        value: The integer.
        width: The bit width.

    Returns:
        The wrapped value.
    """
    mask = (1 << width) - 1
    value &= mask
    if value >> (width - 1):
        value -= 1 << width
    return value


def _int_min_max(width: int) -> tuple[int, int]:
    return -(1 << (width - 1)), (1 << (width - 1)) - 1


# --- concrete interpreter over the IR -------------------------------------

class _Return(Exception):
    def __init__(self, value: object) -> None:
        self.value = value


class _OutOfBound(Exception):
    """A loop would run more than `bound` iterations — outside the verdict's scope."""


class _Break(Exception):
    """`break` — unwinds to the enclosing loop."""


class _Continue(Exception):
    """`continue` — unwinds to the next iteration of the enclosing loop."""


class _Ctx:
    __slots__ = ("width", "bound")

    def __init__(self, width: int, bound: int) -> None:
        self.width = width
        self.bound = bound


def _truth(value: object) -> bool:
    return value != 0 if isinstance(value, int) and not isinstance(value, bool) else bool(value)


def _as_int(value: object) -> int:
    """Require an int where Python requires one (index, unary minus, range bound).

    A str/list here is a Python TypeError — do NOT `int()`-coerce it (`int('5')`
    would succeed and fabricate a divergence where real Python raises).

    Args:
        value: The value.

    Returns:
        The value, as an int.

    Raises:
        TypeError: If it isn't an int (a bool counts as one, as in Python).
    """
    if isinstance(value, int):  # bool is an int, and is valid in these positions
        return int(value)
    raise TypeError(f"expected an integer, got {type(value).__name__}")


def _bind_params(fn: Function, values: list[object], width: int) -> dict[str, object]:
    return {
        p.name: (_wrap(v, width) if p.type_name == "int" else v)
        for p, v in zip(fn.params, values)
    }


def _eval_function(fn: Function, args: list[object], width: int, bound: int) -> object:
    env = _bind_params(fn, args, width)
    ctx = _Ctx(width, bound)
    try:
        _exec_block(fn.body, env, ctx)
    except _Return as r:
        return r.value
    return None  # fell off the end without returning -> Python yields None (a value,
    #              distinct from a raised exception)


def _preconditions_hold(
    functions: tuple[Function, ...], values: list[object], ctx: _Ctx
) -> bool:
    """True if every function's preconditions hold for `values`.

    Args:
        functions: The functions whose preconditions apply.
        values: The inputs, in parameter order.
        ctx: The run's settings.

    Returns:
        Whether they all hold.
    """
    for fn in functions:
        env = _bind_params(fn, values, ctx.width)
        for pc in fn.preconditions:
            try:
                if not _truth(_eval(pc.expr, env, ctx)):
                    return False
            except Exception:  # noqa: BLE001 — unevaluable precondition: exclude the input
                return False
    return True


def _exec_block(stmts: tuple[ir.Stmt, ...], env: dict[str, object], ctx: _Ctx) -> None:
    for stmt in stmts:
        _exec_stmt(stmt, env, ctx)


def _exec_stmt(stmt: ir.Stmt, env: dict[str, object], ctx: _Ctx) -> None:
    if isinstance(stmt, ir.Return):
        raise _Return(_eval(stmt.value, env, ctx))
    if isinstance(stmt, ir.Assign):
        env[stmt.target] = _eval(stmt.value, env, ctx)
        return
    if isinstance(stmt, ir.If):
        branch = stmt.body if _truth(_eval(stmt.test, env, ctx)) else stmt.orelse
        _exec_block(branch, env, ctx)
        return
    if isinstance(stmt, ir.Break):
        raise _Break
    if isinstance(stmt, ir.Continue):
        raise _Continue
    if isinstance(stmt, ir.For):
        start = _eval_int_nowrap(stmt.start, env, ctx)
        stop = _eval_int_nowrap(stmt.stop, env, ctx)
        # In scope iff the loop runs at most `bound` times AND every loop-variable
        # value (start .. stop-1) is representable in the width. An empty range
        # (stop <= start) runs 0 times and is in scope regardless of the endpoints.
        imin, imax = _int_min_max(ctx.width)
        trip = stop - start
        if trip > ctx.bound or (trip > 0 and not (imin <= start and stop - 1 <= imax)):
            raise _OutOfBound
        _run_loop((_wrap(i, ctx.width) for i in range(start, stop)), stmt, env, ctx)
        # NB: like Python, the loop variable persists with its last value after
        # the loop (or its prior binding if the loop ran zero times) — do NOT pop
        # it, or a later `return i` would fabricate a spurious NameError.
        return
    if isinstance(stmt, ir.ForEach):
        seq = _eval(stmt.iterable, env, ctx)
        if not isinstance(seq, (list, str)):
            raise TypeError(f"{stmt.iterable!r} is not iterable")
        if len(seq) > ctx.bound:
            raise _OutOfBound
        if isinstance(seq, str):
            values = iter(seq)  # each character is a 1-char string
        else:
            values = (_wrap(int(elem), ctx.width) for elem in seq)
        _run_loop(values, stmt, env, ctx)
        return
    raise AssertionError(f"unhandled statement node: {stmt!r}")


def _run_loop(
    values: Iterable[object], stmt: ir.For | ir.ForEach, env: dict[str, object], ctx: _Ctx
) -> None:
    """Run a loop body over `values`, honoring `break`/`continue`.

    `_Return` propagates out to the function level; `_OutOfBound` propagates to be
    skipped.

    Args:
        values: The loop variable's successive values.
        stmt: The loop.
        env: The variables in scope; updated in place.
        ctx: The run's settings.
    """
    for value in values:
        env[stmt.var] = value
        try:
            _exec_block(stmt.body, env, ctx)
        except _Continue:
            continue
        except _Break:
            break


def _eval(node: ir.Expr, env: dict[str, object], ctx: _Ctx) -> object:
    if isinstance(node, ir.Name):
        if node.id not in env:
            raise NameError(node.id)
        return env[node.id]

    if isinstance(node, ir.Const):
        return _wrap(node.value, ctx.width) if node.type_name == "int" else node.value

    if isinstance(node, ir.BinOp):
        left = _eval(node.left, env, ctx)
        right = _eval(node.right, env, ctx)
        if isinstance(left, (list, str)) or isinstance(right, (list, str)):
            if node.op == "+" and type(left) is type(right):
                return left + right  # list or string concatenation
            if node.op == "*" and (isinstance(left, (list, str)) != isinstance(right, (list, str))):
                # `seq * int` is valid Python (repetition) but the symbolic stage does
                # not model it; treat the input as out of model (skip) rather than
                # fabricate a runtime error, which would be a false counterexample.
                raise _OutOfBound("sequence repetition is not modeled")
            raise TypeError("unsupported operand types for sequence operation")
        return _wrap(_apply_binop(node.op, int(left), int(right)), ctx.width)

    if isinstance(node, ir.UnaryOp):
        operand = _eval(node.operand, env, ctx)
        if node.op == "-":
            return _wrap(-_as_int(operand), ctx.width)  # -str / -list is a TypeError
        return not _truth(operand)

    if isinstance(node, ir.Compare):
        return _apply_cmp(node.op, _eval(node.left, env, ctx), _eval(node.right, env, ctx))

    if isinstance(node, ir.BoolOp):
        # Python `and`/`or` return an operand value (with short-circuit), not a bool:
        # `A or B` is the first truthy operand (or the last), `A and B` the first falsy.
        result: object = None
        for v in node.values:
            result = _eval(v, env, ctx)
            if node.op == "or" and _truth(result):
                return result
            if node.op == "and" and not _truth(result):
                return result
        return result

    if isinstance(node, ir.IfExp):
        chosen = node.body if _truth(_eval(node.test, env, ctx)) else node.orelse
        return _eval(chosen, env, ctx)

    if isinstance(node, ir.Len):
        # A length is a fixed-width int, like any other; wrap it so `len(xs + xs)`
        # matches `len(xs) + len(xs)` under the same 2s-complement truncation.
        return _wrap(len(_eval(node.value, env, ctx)), ctx.width)  # type: ignore[arg-type]

    if isinstance(node, ir.Subscript):
        seq = _eval(node.value, env, ctx)
        index = _as_int(_eval(node.index, env, ctx))  # a str/list index is a TypeError
        n = len(seq)  # type: ignore[arg-type]
        if not -n <= index < n:  # genuinely out of range is a divergence
            raise IndexError(index)
        if index < 0:
            index += n  # Python negative indexing: xs[-1] is the last element
        if isinstance(seq, str):
            return seq[index]  # a 1-char string
        return _wrap(int(seq[index]), ctx.width)  # type: ignore[index]

    if isinstance(node, ir.ListLit):
        elements = [_eval(e, env, ctx) for e in node.elements]
        if any(isinstance(el, (list, str)) for el in elements):
            # A list of lists/strs is outside the list[int] model — treat as out of
            # model (skip) rather than fabricate an error (a false counterexample).
            raise _OutOfBound("nested sequences are not modeled")
        return [_wrap(int(el), ctx.width) for el in elements]

    if isinstance(node, ir.StrLit):
        return node.value

    raise AssertionError(f"unhandled expression node: {node!r}")


def _eval_int_nowrap(node: ir.Expr, env: dict[str, object], ctx: _Ctx) -> int:
    """Evaluate an integer loop-bound expression WITHOUT fixed-width wrapping.

    That way a bound that overflows the width (e.g. `n + 1` at n == imax) is detected as
    out of range rather than silently wrapping into a small or empty range.

    Args:
        node: The expression.
        env: The variables in scope.
        ctx: The run's settings.

    Returns:
        Its value.

    Raises:
        ZeroDivisionError: If it divides by zero.
    """
    if isinstance(node, ir.Const):
        return int(node.value)  # type: ignore[arg-type]
    if isinstance(node, ir.UnaryOp) and node.op == "-":
        return -_eval_int_nowrap(node.operand, env, ctx)
    if isinstance(node, ir.BinOp) and node.op in ("+", "-", "*", "//", "%"):
        a = _eval_int_nowrap(node.left, env, ctx)
        b = _eval_int_nowrap(node.right, env, ctx)
        if node.op == "+":
            return a + b
        if node.op == "-":
            return a - b
        if node.op == "*":
            return a * b
        if b == 0:
            raise ZeroDivisionError  # a /0 in the bound raises, exactly like Python
        return a // b if node.op == "//" else a % b  # Python floor division / modulo
    return _as_int(_eval(node, env, ctx))  # Name/Len/other: must be an int (range('1') is a TypeError)


def _apply_binop(op: str, a: int, b: int) -> int:
    if op == "+":
        return a + b
    if op == "-":
        return a - b
    if op == "*":
        return a * b
    if op == "//":  # Python floor division
        return a // b
    if op == "%":  # Python floor modulo
        return a % b
    if op == "c/":  # C truncating division
        return _trunc_div(a, b)
    if op == "c%":  # C truncating remainder
        return a - _trunc_div(a, b) * b
    raise AssertionError(f"unhandled binop {op!r}")


def _trunc_div(a: int, b: int) -> int:
    """Integer division truncating toward zero (C semantics).

    Args:
        a: The dividend.
        b: The divisor.

    Returns:
        The quotient.
    """
    quotient = abs(a) // abs(b)
    return quotient if (a < 0) == (b < 0) else -quotient


def _apply_cmp(op: str, a: object, b: object) -> bool:
    if op == "<":
        return a < b  # type: ignore[operator]
    if op == "<=":
        return a <= b  # type: ignore[operator]
    if op == ">":
        return a > b  # type: ignore[operator]
    if op == ">=":
        return a >= b  # type: ignore[operator]
    if op == "==":
        return a == b
    if op == "!=":
        return a != b
    raise AssertionError(f"unhandled comparison {op!r}")


# --- input generation ------------------------------------------------------

# A small alphabet keeps counterexamples readable but includes a non-ASCII
# character so the differential stage also probes beyond ASCII.
_STR_ALPHABET = "abé"


def _boundary_values(type_name: str, width: int) -> list[object]:
    imin, imax = _int_min_max(width)
    if type_name == "int":
        return [0, 1, -1, 2, -2, imax, imin, imax - 1, imin + 1]
    if type_name == "bool":
        return [True, False]
    if type_name == "list[int]":
        return [[], [0], [1], [-1], [imin], [imax], [imax, imin, 0]]
    if type_name == "str":
        return ["", "a", "b", "ab", "ba", "aa", "é"]
    raise AssertionError(f"no generator for type {type_name!r}")


def _random_value(type_name: str, width: int, bound: int, rng: random.Random) -> object:
    imin, imax = _int_min_max(width)
    if type_name == "int":
        return rng.randint(imin, imax)
    if type_name == "bool":
        return rng.random() < 0.5
    if type_name == "list[int]":
        return [rng.randint(imin, imax) for _ in range(rng.randint(0, bound))]
    if type_name == "str":
        return "".join(rng.choice(_STR_ALPHABET) for _ in range(rng.randint(0, bound)))
    raise AssertionError(f"no generator for type {type_name!r}")


def _boundary_inputs(types: list[str], width: int, cap: int) -> list[list[object]]:
    per_param = [_boundary_values(t, width) for t in types]
    out: list[list[object]] = []
    for combo in itertools.product(*per_param):
        out.append(list(combo))
        if len(out) >= cap:
            break
    return out


# --- the stage entry point -------------------------------------------------

def find_counterexample(
    original: Function,
    candidate: Function,
    *,
    bound: int = 8,
    int_width: int = 32,
    trials: int = 2000,
    seed: int = 0,
    boundary_cap: int = 4096,
) -> Counterexample | None:
    """Search for a concrete input on which `original` and `candidate` differ.

    Inputs are generated positionally from `original`'s typed signature
    (callers ensure the two signatures' types match). Returns a `Counterexample`
    on the first disagreement, else `None`. `None` means "no disagreement found
    by sampling" — NOT a proof of equivalence.

    Args:
        original: The original function.
        candidate: The rewrite.
        bound: The loop and sequence-length bound.
        int_width: The integer width, in bits.
        trials: How many random inputs to try after the boundary values.
        seed: The random seed.
        boundary_cap: The most boundary-value combinations to try.

    Returns:
        The first counterexample found, or None.
    """
    types = [p.type_name for p in original.params]
    rng = random.Random(seed)

    inputs = _boundary_inputs(types, int_width, boundary_cap)
    inputs.extend(
        [_random_value(t, int_width, bound, rng) for t in types] for _ in range(trials)
    )

    pc_ctx = _Ctx(int_width, bound)
    for values in inputs:
        # Only the original's precondition bounds the domain (see solver.py); a
        # candidate-added precondition is a behavioral change, not a filter.
        if not _preconditions_hold((original,), values, pc_ctx):
            continue  # input violates the reference precondition — out of scope
        cx = _compare(original, candidate, values, int_width, bound)
        if cx is not None:
            return cx
    return None


# outcome kinds
_VALUE = "value"
_ERROR = "error"
_OOB = "oob"  # a loop exceeded the bound on this input — out of scope, skip it


def _outcome(fn: Function, values: list[object], width: int, bound: int) -> tuple[str, object]:
    try:
        return _VALUE, _eval_function(fn, [_copy(v) for v in values], width, bound)
    except _OutOfBound:
        return _OOB, None
    except Exception:  # noqa: BLE001 — every runtime error is treated alike,
        return _ERROR, None  # matching the symbolic model's single guarded `error` condition


def _copy(value: object) -> object:
    return list(value) if isinstance(value, list) else value


def _compare(
    original: Function, candidate: Function, values: list[object], width: int, bound: int
) -> Counterexample | None:
    kind_o, out_o = _outcome(original, values, width, bound)
    kind_c, out_c = _outcome(candidate, values, width, bound)

    if kind_o == _OOB or kind_c == _OOB:
        return None  # at least one function runs past the bound here — not in scope
    if kind_o == _VALUE and kind_c == _VALUE and out_o == out_c:
        return None
    if kind_o == _ERROR and kind_c == _ERROR:
        return None  # both raise — treated as equivalent behavior on this input

    inputs = {p.name: _copy(v) for p, v in zip(original.params, values)}
    return Counterexample(
        inputs=inputs,
        original_output=out_o if kind_o == _VALUE else "<raises>",
        candidate_output=out_c if kind_c == _VALUE else "<raises>",
    )
