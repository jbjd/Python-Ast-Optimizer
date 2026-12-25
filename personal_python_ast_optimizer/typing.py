"""Module typing."""

import ast
from collections.abc import Callable
from types import EllipsisType
from typing import Protocol

type Constant = str | bytes | bool | int | float | complex | EllipsisType | None
type FoldableConstant = Constant | tuple[Constant, ...]

# Caller must ensure params to this call do not have side-effects
# Recommend to only pass calls with primitive args
type ConstantCall = Callable[..., FoldableConstant]


class Unparser(Protocol):
    def visit(self, node: ast.AST) -> str: ...
