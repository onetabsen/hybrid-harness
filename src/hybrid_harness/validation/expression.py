"""Syntax filter for owner-defined numerical examples. No proposal is executed on the host."""

import ast
import re

_NODES = (
    ast.Module, ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.If, ast.IfExp,
    ast.Compare, ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Constant, ast.Name, ast.Load,
    ast.Add, ast.Sub, ast.Mult, ast.FloorDiv, ast.Mod, ast.UAdd, ast.USub,
    ast.And, ast.Or, ast.Not, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
)


def plain_utf8(source: str) -> bool:
    """Prevent discrepancies between a checked Unicode string and Python source loaded as bytes."""
    header = source.replace("\r\n", "\n").replace("\r", "\n").split("\n", 2)[:2]
    return not source.startswith("\ufeff") and not any(
        re.match(r"^[ \t\f]*#.*?coding[:=]", line, flags=re.ASCII | re.IGNORECASE) for line in header
    )


def safe_function(source: str, function: str, arity: int) -> bool:
    if len(source.encode()) > 2048 or not 1 <= arity <= 4 or not plain_utf8(source):
        return False
    try:
        tree = ast.parse(source, filename="proposal.py")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return False
    fn = tree.body[0]
    params = fn.args
    if (fn.name != function or fn.decorator_list or fn.returns or fn.type_params
            or params.posonlyargs or params.vararg or params.kwarg or params.kwonlyargs or params.defaults
            or len(params.args) != arity or any(arg.annotation for arg in params.args)):
        return False
    names = {arg.arg for arg in params.args}
    if len(names) != arity or not all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,47}", n) for n in names):
        return False
    for index, node in enumerate(ast.walk(tree)):
        if index >= 180 or not isinstance(node, _NODES) or (isinstance(node, ast.FunctionDef) and node is not fn):
            return False
        if isinstance(node, ast.Name) and node.id not in names:
            return False
        if isinstance(node, ast.Constant) and (
            not isinstance(node.value, int) or abs(node.value) > 2**63
        ):
            return False
        if isinstance(node, ast.Return) and node.value is None:
            return False
    return True
