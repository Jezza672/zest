"""The syntax-tree transformation that makes top-level functions tasks (J9).

Every top-level function whose name doesn't start with `_` gets an implicit outermost decorator, so
`small = synth.bind(width=8)` works on the line after `def synth`. Line numbers don't change, and no name
is added to the Zestfile's namespace: the decorator reaches Zest through `__import__`.
"""

import ast

_DECORATOR = ast.parse("__import__('zest.frontend.declarations', fromlist=['_implicit'])._implicit", mode="eval").body


def _located(node: ast.expr, line: int, col: int) -> ast.expr:
    """Copy an expression with every node placed at one position.

    The position is that of the function it decorates, so the Zestfile's line numbers don't change.

    Args:
        node: The expression.
        line: The line to give every node.
        col: The column to give every node.

    Returns:
        The copy.
    """
    copy = ast.fix_missing_locations(ast.parse(ast.unparse(node), mode="eval")).body
    for sub in ast.walk(copy):
        if isinstance(sub, (ast.expr, ast.keyword)):
            sub.lineno = sub.end_lineno = line
            sub.col_offset = col
            sub.end_col_offset = col
    return copy


def transform(tree: ast.Module) -> ast.Module:
    """Make each top-level function whose name doesn't start with `_` a task by decorating it.

    Args:
        tree: The parsed Zestfile. It is changed in place.

    Returns:
        The same tree.
    """
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
            node.decorator_list.insert(0, _located(_DECORATOR, node.lineno, node.col_offset))
    return tree
