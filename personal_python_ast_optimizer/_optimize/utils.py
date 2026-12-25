"""Utilities for AST optimization."""

import ast
import itertools
import string
from collections.abc import Iterator
from enum import Enum
from typing import Any, override

from personal_python_ast_optimizer._log import get_logger
from personal_python_ast_optimizer.config import TokensToFold, TokensToSkip
from personal_python_ast_optimizer.typing import ConstantCall, FoldableConstant

_logger = get_logger()


class NodeContext(Enum):
    NONE = 0
    CLASS = 1
    FUNCTION = 2


class UglyNameGenerator:
    """Tracks and generates shortened names."""

    __slots__ = ("_cached_name", "_generator", "_length", "excludes", "prefix")

    def __init__(
        self, prefix: str | None = None, excludes: set[str] | None = None
    ) -> None:
        self.prefix: str | None = prefix
        self.excludes: set[str] = excludes or set()
        self._cached_name: str | None = None
        self._length: int = 1
        self._generator = self._get_generator()

    def get_ugly_name(self, max_len: int | None = None) -> str | None:
        possible_name: str
        if self._cached_name is None:
            possible_name = self._get_generated_name()
        else:
            possible_name = self._cached_name
            self._cached_name = None

        while possible_name in self.excludes:
            possible_name = self._get_generated_name()

        if max_len is not None and len(possible_name) > max_len:
            self._cached_name = possible_name
            return None

        return possible_name

    def _get_generated_name(self) -> str:
        permutation: tuple[str, ...]
        try:
            permutation = next(self._generator)
        except StopIteration:
            self._length += 1
            self._generator = self._get_generator()
            permutation = next(self._generator)

        generated_name: str = "".join(permutation)
        return generated_name if self.prefix is None else self.prefix + generated_name

    def _get_generator(self) -> Iterator[tuple[str, ...]]:
        return itertools.product(string.ascii_letters, repeat=self._length)


def build_constant(constant: FoldableConstant) -> ast.Tuple | ast.Constant:
    """Returns constant as an ast.Constant or ast.Tuple.

    :param constant: Python constant to turn into an ast"""

    if isinstance(constant, tuple):
        return ast.Tuple([ast.Constant(c) for c in constant])

    return ast.Constant(constant)


def returns_literal_none(node: ast.Return) -> bool:
    """Checks if node is returning a literal None.

    :param node: A return node to check
    :returns: True if node returns literal None"""
    return isinstance(node.value, ast.Constant) and node.value.value is None


def returns_constant(node: ast.Return, expected_value: FoldableConstant) -> bool:
    """Checks if node is returning an ast constant value.

    :param node: A return node to check
    :expected_value: A constant value to compare against
    :returns: True if node returns `expected_value`"""
    return isinstance(node.value, ast.Constant) and node.value.value is expected_value


def get_name_or_full_attribute_id(node: ast.AST) -> str | None:
    """Returns id of Name nodes or full id of Attribute nodes.

    :param node: An AST node to check
    :returns: id or None if not a Name/Attribute"""
    if isinstance(node, ast.Name):
        return node.id

    if not isinstance(node, ast.Attribute):
        return None

    return get_full_attribute_id(node)


def get_full_attribute_id(node: ast.Attribute) -> str | None:
    """Returns full id of Attribute node.

    :param node: An Attribute node to check
    :returns: full id of Attribute or None if its value is not a Name/Attributes"""
    if not isinstance(node.value, (ast.Name, ast.Attribute)):
        return None

    all_attributes: list[ast.Attribute | ast.Name] = [node]

    child: ast.expr = node.value
    while isinstance(child, (ast.Name, ast.Attribute)):
        all_attributes.append(child)
        if isinstance(child, ast.Attribute):
            child = child.value
        else:
            break

    return ".".join(
        n.attr if isinstance(n, ast.Attribute) else n.id
        for n in reversed(all_attributes)
    )


_UNVISITED = 0
_VISITED = 1


class TokensToSkipVisitCounter[T]:
    __slots__ = ("_tokens_to_skip",)

    def __init__(
        self, tokens_to_skip: TokensToSkip[T] | TokensToFold[T, Any] | None
    ) -> None:
        self._tokens_to_skip: dict[T, int]

        if tokens_to_skip is None:
            self._tokens_to_skip = {}
        elif tokens_to_skip.no_warn == "*":
            self._tokens_to_skip = {t: _VISITED for t in tokens_to_skip.tokens}
        else:
            self._tokens_to_skip = {
                t: _VISITED if t in tokens_to_skip.no_warn else _UNVISITED
                for t in tokens_to_skip.tokens
            }

    def __bool__(self) -> bool:
        return bool(self._tokens_to_skip)

    def get_unvisited_tokens(self) -> Iterator[str]:
        for k, v in self._tokens_to_skip.items():
            if v == 0:
                yield str(k)

    def add(self, key: T, already_visited: bool) -> None:
        self._tokens_to_skip[key] = already_visited

    def has(self, key: object) -> bool:
        if key in self._tokens_to_skip:
            self._tokens_to_skip[key] = _VISITED  # ty: ignore[invalid-assignment]
            return True

        return False


class TokensToFoldVisitCounter[T](TokensToSkipVisitCounter[str]):
    def __init__(self, tokens_to_fold: TokensToFold[str, T] | None) -> None:
        super().__init__(tokens_to_fold)
        self.map: dict[str, T] = {} if tokens_to_fold is None else tokens_to_fold.tokens

    @override
    def add(self, key: str, already_visited: bool) -> None:
        raise NotImplementedError  # pragma: no cover

    def get(self, key: str) -> T:
        return self.map[key]


class TokensTracker:
    __slots__ = (
        "assignments_to_skip",
        "calls_to_fold",
        "classes_to_skip",
        "decorators_to_skip",
        "from_imports_to_skip",
        "functions_to_skip",
        "module_imports_to_skip",
        "name_or_attr_to_fold",
    )

    def __init__(
        self,
        assignments_to_skip: TokensToSkip[str] | None,
        classes_to_skip: TokensToSkip[str] | None,
        decorators_to_skip: TokensToSkip[str] | None,
        from_imports_to_skip: TokensToSkip[tuple[str, str]] | None,
        functions_to_skip: TokensToSkip[str] | None,
        module_imports_to_skip: TokensToSkip[str] | None,
        calls_to_fold: TokensToFold[str, FoldableConstant | ConstantCall] | None,
        name_or_attr_to_fold: TokensToFold[str, FoldableConstant] | None,
    ) -> None:
        self.assignments_to_skip = TokensToSkipVisitCounter(assignments_to_skip)
        self.classes_to_skip = TokensToSkipVisitCounter(classes_to_skip)
        self.decorators_to_skip = TokensToSkipVisitCounter(decorators_to_skip)
        self.from_imports_to_skip = TokensToSkipVisitCounter(from_imports_to_skip)
        self.functions_to_skip = TokensToSkipVisitCounter(functions_to_skip)
        self.module_imports_to_skip = TokensToSkipVisitCounter(module_imports_to_skip)
        self.calls_to_fold = TokensToFoldVisitCounter(calls_to_fold)
        self.name_or_attr_to_fold = TokensToFoldVisitCounter(name_or_attr_to_fold)

    def warn_not_found_skips(self, file_name: str) -> None:
        for attribute in self.__slots__:
            access_counter: TokensToSkipVisitCounter[Any] = getattr(self, attribute)
            not_found: str = ", ".join(access_counter.get_unvisited_tokens())

            if not_found != "":
                _logger.warning(
                    "%sAsked to skip %s that were not found/needed: %s",
                    f"{file_name}: " if file_name != "" else "",
                    attribute,
                    not_found,
                )
