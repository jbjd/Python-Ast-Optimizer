"""Transformer classes to optimize Python ASTs."""

import ast
import sys
from collections.abc import Callable, Iterable
from enum import Enum
from typing import assert_never, override

from personal_python_ast_optimizer._log import get_logger
from personal_python_ast_optimizer._optimize.base import (
    AstTransformerBase,
)
from personal_python_ast_optimizer._optimize.typing import AstVisitorProtocol
from personal_python_ast_optimizer._optimize.utils import (
    NodeContext,
    TokensTracker,
    UglyNameGenerator,
    build_constant,
    get_full_attribute_id,
    get_name_or_full_attribute_id,
    returns_constant,
    returns_literal_none,
)
from personal_python_ast_optimizer._optimize.visitors import (
    CallAggregator,
    FunctionFoldableLocalsAggregator,
    NameAggregator,
    PrivateFunctionAggregator,
)
from personal_python_ast_optimizer.config import TypeHintsToSkip
from personal_python_ast_optimizer.typing import ConstantCall, FoldableConstant

_logger = get_logger()


class OptimizationPass(AstTransformerBase, AstVisitorProtocol):
    """Performs optimizations that may occur over multiple passes
    like constant folding or dead code elimination."""

    __slots__ = (
        "_call_finder",
        "additional_pass_needed",
        "fold_constants",
        "fold_simple_function_locals",
    )

    def __init__(
        self,
        fold_constants: bool,
        fold_simple_function_locals: bool,
        functions_safe_to_exclude_in_test_expr: set[str],
    ) -> None:
        self._call_finder = CallAggregator(functions_safe_to_exclude_in_test_expr)
        self.fold_constants: bool = fold_constants
        self.fold_simple_function_locals: bool = fold_simple_function_locals
        self.additional_pass_needed: bool = False

    def visit(self, node: ast.Module) -> None:
        self.additional_pass_needed = False
        self._generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> ast.AST | None:
        parsed_node = self._generic_visit(node)

        if isinstance(parsed_node, ast.JoinedStr) and all(
            isinstance(n, ast.Constant) for n in parsed_node.values
        ):
            return ast.Constant("".join(v.value for v in parsed_node.values))  # type: ignore[attr-defined]

        return parsed_node

    def visit_FormattedValue(self, node: ast.FormattedValue) -> ast.AST | None:
        parsed_node = self._generic_visit(node)

        if (
            isinstance(node, ast.FormattedValue)
            and isinstance(node.value, ast.Constant)
            and node.format_spec is None
        ):
            node.value.value = str(node.value.value)
            return self._generic_visit(node.value)

        return parsed_node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def _handle_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.AST | None:
        parsed_node: ast.AST | None = self._generic_visit(node)

        if self.fold_simple_function_locals and isinstance(
            parsed_node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            locals_folder = FunctionFoldableLocalsAggregator(
                {a.arg for a in node.args.args}
            )
            to_fold: dict[str, ast.Constant] = locals_folder.visit(parsed_node)

            if to_fold:
                _FunctionLocalsFolder(to_fold).visit(parsed_node)
                self.additional_pass_needed = True

        return parsed_node

    def visit_Try(self, node: ast.Try) -> ast.AST | list[ast.stmt] | None:
        return self._handle_try(node)

    def visit_TryStar(self, node: ast.TryStar) -> ast.AST | list[ast.stmt] | None:
        return self._handle_try(node)

    def _handle_try(
        self, node: ast.Try | ast.TryStar
    ) -> ast.AST | list[ast.stmt] | None:
        parsed_node = self._generic_visit(node)

        if isinstance(parsed_node, (ast.Try, ast.TryStar)) and self._body_is_only_pass(
            parsed_node.body
        ):
            return parsed_node.finalbody or None

        return parsed_node

    def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt] | None:
        parsed_node: ast.AST = self._generic_visit(node)

        if isinstance(parsed_node, ast.If):
            if isinstance(parsed_node.test, ast.Constant):
                if_body: list[ast.stmt] = (
                    parsed_node.body if parsed_node.test.value else parsed_node.orelse
                )
                return if_body or None

            if not parsed_node.orelse:
                if self._body_is_only_pass(parsed_node.body):
                    return self._get_exprs_in_conditional_node(parsed_node.test)

                if (
                    len(parsed_node.body) == 1
                    and isinstance(parsed_node.body[0], ast.If)
                    and not parsed_node.body[0].orelse
                ):
                    # These if conditions can be combine into one if
                    if isinstance(parsed_node.test, ast.BoolOp) and isinstance(
                        parsed_node.test.op, ast.And
                    ):
                        parsed_node.test.values.append(parsed_node.body[0].test)
                    else:
                        parsed_node.test = ast.BoolOp(
                            ast.And(), [parsed_node.test, parsed_node.body[0].test]
                        )

                    parsed_node.body = parsed_node.body[0].body

        return parsed_node

    def visit_For(self, node: ast.For) -> ast.AST | list[ast.stmt] | None:

        parsed_node: ast.AST = self._generic_visit(node)

        if (
            isinstance(parsed_node, ast.For)
            and not parsed_node.orelse
            and self._body_is_only_pass(parsed_node.body)
        ):
            return self._get_exprs_in_conditional_node(parsed_node.iter)

        return parsed_node

    def visit_Assign(self, node: ast.Assign) -> ast.AST | None:

        parsed_node = self._generic_visit(node)

        # Remove redundant assignments like ```fp = fp```
        if (
            isinstance(parsed_node, ast.Assign)
            and len(parsed_node.targets) == 1
            and isinstance(parsed_node.targets[0], ast.Name)
            and isinstance(parsed_node.value, ast.Name)
            and parsed_node.targets[0].id == parsed_node.value.id
        ):
            return None

        return parsed_node

    def visit_IfExp(self, node: ast.IfExp) -> ast.AST | None:
        parsed_node: ast.AST = self._generic_visit(node)

        if isinstance(parsed_node, ast.IfExp) and isinstance(
            parsed_node.test, ast.Constant
        ):
            if_body: ast.expr = (
                parsed_node.body if parsed_node.test.value else parsed_node.orelse
            )
            return if_body or None

        return parsed_node

    def visit_While(self, node: ast.While) -> ast.AST | None:
        parsed_node = self._generic_visit(node)

        if (
            isinstance(parsed_node, ast.While)
            and isinstance(parsed_node.test, ast.Constant)
            and not parsed_node.test.value
        ):
            return None

        return parsed_node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        parsed_node: ast.AST = self._generic_visit(node)

        if isinstance(parsed_node, ast.BoolOp) and isinstance(
            parsed_node.op, (ast.Or, ast.And)
        ):
            # For And nodes left values that are Truthy and const can be removed
            # and vice versa
            remove_if: bool = isinstance(parsed_node.op, ast.And)

            index: int = 0
            end: int = len(parsed_node.values) - 1
            while index < end:
                current_node: ast.expr = parsed_node.values[index]
                if (
                    isinstance(current_node, ast.Constant)
                    and bool(current_node.value) is remove_if
                ):
                    index += 1
                else:
                    break
            else:  # all values before last are skippable
                return parsed_node.values[-1]

            # 'False and some_func()' can be simplified to just 'False'
            left_value: ast.AST = parsed_node.values[index]
            if (
                isinstance(left_value, ast.Constant)
                and bool(left_value.value) is not remove_if
            ):
                return left_value

            if index > 0:
                parsed_node.values = parsed_node.values[index:]

        return parsed_node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        parsed_node: ast.AST = self._generic_visit(node)

        if isinstance(parsed_node, ast.UnaryOp) and isinstance(
            parsed_node.operand, ast.Constant
        ):
            if isinstance(parsed_node.op, ast.Not):
                parsed_node.operand.value = not parsed_node.operand.value
                return parsed_node.operand
            if isinstance(parsed_node.op, ast.UAdd):
                return parsed_node.operand
            if sys.version_info < (3, 16) and isinstance(parsed_node.op, ast.Invert):
                return ast.Constant(~parsed_node.operand.value)  # type: ignore[operator]

        return parsed_node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST | None:
        parsed_node: ast.AST = self._generic_visit(node)

        if (
            self.fold_constants
            and isinstance(parsed_node, ast.BinOp)
            and isinstance(parsed_node.left, ast.Constant)
            and isinstance(parsed_node.right, ast.Constant)
        ):
            return self._ast_constants_operation(
                parsed_node.left, parsed_node.right, parsed_node.op
            )

        return parsed_node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        parsed_node = self._generic_visit(node)

        if (
            isinstance(parsed_node, ast.Compare)
            and isinstance(parsed_node.left, ast.Constant)
            and len(parsed_node.comparators) == 1
            and isinstance(parsed_node.comparators[0], ast.Constant)
        ):
            return self._ast_constants_operation(
                parsed_node.left, parsed_node.comparators[0], parsed_node.ops[0]
            )

        return parsed_node

    def _get_exprs_in_conditional_node(self, expr: ast.expr) -> list[ast.stmt]:
        """Gets ast.Expr() nodes inside the If/For parent node.

        :param node: The conditional node to check."""

        return [ast.Expr(expr) for expr in self._call_finder.visit(expr)]

    @staticmethod
    def _ast_constants_operation(  # noqa: C901, PLR0912
        left: ast.Constant,
        right: ast.Constant,
        operation: ast.operator | ast.cmpop,
    ) -> ast.Constant:
        """Given two ast.Constant values, performs an operation on their underlying
        values and returns a new ast.Constant of the new value.

        :param left: ast.Constant in the left of the operation.
        :param right: ast.Constant in the right of the operation.
        :param operation: One of the ast classes representing an operation."""

        left_value: ast._ConstantValue = left.value
        right_value: ast._ConstantValue = right.value
        result: ast._ConstantValue

        match operation:
            case ast.Add():
                result = left_value + right_value  # type: ignore[operator]
            case ast.Sub():
                result = left_value - right_value  # type: ignore[operator]
            case ast.Mult():
                result = left_value * right_value  # type: ignore[operator]
            case ast.Div():
                result = left_value / right_value  # type: ignore[operator]
            case ast.FloorDiv():
                result = left_value // right_value  # type: ignore[operator]
            case ast.Mod():
                result = left_value % right_value  # type: ignore[operator]
            case ast.Pow():
                result = left_value**right_value  # type: ignore[operator]
            case ast.LShift():
                result = left_value << right_value  # type: ignore[operator]
            case ast.RShift():
                result = left_value >> right_value  # type: ignore[operator]
            case ast.BitOr():
                result = left_value | right_value  # type: ignore[operator]
            case ast.BitXor():
                result = left_value ^ right_value  # type: ignore[operator]
            case ast.BitAnd():
                result = left_value & right_value  # type: ignore[operator]
            case ast.Eq():
                result = left_value == right_value
            case ast.NotEq():
                result = left_value != right_value
            case ast.Lt():
                result = left_value < right_value  # type: ignore[operator]
            case ast.LtE():
                result = left_value <= right_value  # type: ignore[operator]
            case ast.Gt():
                result = left_value > right_value  # type: ignore[operator]
            case ast.GtE():
                result = left_value >= right_value  # type: ignore[operator]
            case ast.Is():
                result = left_value is right_value
            case ast.IsNot():
                result = left_value is not right_value
            case _:  # pragma: no cover
                assert_never(operation)  # type: ignore[arg-type]

        return ast.Constant(result)

    @staticmethod
    def _body_is_only_pass(node_body: Iterable[ast.AST]) -> bool:
        return all(isinstance(n, ast.Pass) for n in node_body)


class _SimplifyNamedTuple(Enum):
    NO = 0
    YES = 1
    FOUND = 2

    def __bool__(self) -> bool:
        return self != _SimplifyNamedTuple.NO


class FirstPassOptimizer(OptimizationPass):
    """Removes All nodes that only need to be removed once and can't be
    optimized into removal later. Intened to be called once as a first pass."""

    __slots__ = (
        "_node_context",
        "_unneeded_futures",
        "collection_concat_to_unpack",
        "simplify_conditional_bool_return",
        "simplify_named_tuple",
        "skip_asserts",
        "skip_dangling_expressions",
        "skip_generics_and_alias",
        "skip_overload_functions",
        "skip_type_hints",
        "skip_typing_cast",
        "skip_useless_else",
        "tokens_to_skip",
    )

    def __init__(
        self,
        tokens_to_skip: TokensTracker,
        fold_constants: bool,
        fold_simple_function_locals: bool,
        functions_safe_to_exclude_in_test_expr: set[str],
        collection_concat_to_unpack: bool,
        simplify_conditional_bool_return: bool,
        simplify_named_tuple: bool,
        skip_dangling_expressions: bool,
        skip_type_hints: TypeHintsToSkip,
        skip_generics_and_alias: bool,
        skip_asserts: bool,
        skip_typing_cast: bool,
        skip_overload_functions: bool,
        skip_useless_else: bool,
    ) -> None:
        super().__init__(
            fold_constants,
            fold_simple_function_locals,
            functions_safe_to_exclude_in_test_expr,
        )
        self.collection_concat_to_unpack: bool = collection_concat_to_unpack
        self.simplify_conditional_bool_return: bool = simplify_conditional_bool_return
        self.simplify_named_tuple: _SimplifyNamedTuple = _SimplifyNamedTuple(
            simplify_named_tuple
        )
        self.tokens_tracker: TokensTracker = tokens_to_skip
        self.skip_dangling_expressions: bool = skip_dangling_expressions
        self.skip_type_hints: TypeHintsToSkip = skip_type_hints
        self.skip_generics_and_alias: bool = skip_generics_and_alias and bool(
            skip_type_hints
        )
        self.skip_asserts: bool = skip_asserts
        self.skip_typing_cast: bool = skip_typing_cast
        self.skip_overload_functions: bool = skip_overload_functions
        self.skip_useless_else: bool = skip_useless_else
        self._node_context: NodeContext = NodeContext.NONE

        if skip_type_hints:
            self.tokens_tracker.from_imports_to_skip.add(
                ("__future__", "annotations"), True
            )

    @override
    def visit(self, node: ast.Module) -> None:
        self._generic_visit(node)

        if self.simplify_named_tuple == _SimplifyNamedTuple.FOUND:
            handled: bool = False
            alias = ast.alias("namedtuple")
            for n in node.body:
                if isinstance(n, ast.ImportFrom) and n.module == "collections":
                    if not any(alias.name == "namedtuple" for alias in n.names):
                        n.names.append(alias)
                    handled = True
                    break

            if not handled:
                node.body.insert(0, ast.ImportFrom("collections", [alias], 0))

    @override
    def _add_node_to_body(self, new_nodes: list[ast.AST], node: ast.AST) -> None:
        if self.simplify_conditional_bool_return:
            if (
                isinstance(node, ast.If)
                and self._if_with_only_return_true(node)
                and len(node.orelse) == 1
                and isinstance(node.orelse[0], ast.Return)
                and returns_constant(node.orelse[0], False)
            ):
                new_nodes.append(ast.Return(node.test))
                return

            if (
                isinstance(node, ast.Return)
                and new_nodes
                and isinstance(last_node := new_nodes[-1], ast.If)
                and self._if_with_only_return_true(last_node)
                and not last_node.orelse
                and returns_constant(node, False)
            ):
                new_nodes[-1] = ast.Return(last_node.test)
                return

        if (
            not self.skip_dangling_expressions
            or not isinstance(node, ast.Expr)
            or not isinstance(node.value, ast.Constant)
        ):
            new_nodes.append(node)

    @staticmethod
    def _if_with_only_return_true(node: ast.If) -> bool:
        return (
            len(node.body) == 1
            and isinstance(last_if_node := node.body[0], ast.Return)
            and isinstance(last_if_node.value, ast.Constant)
            and last_if_node.value.value is True
        )

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def _handle_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.AST | None:
        if (
            self.skip_overload_functions and self._is_overload_function(node)
        ) or self.tokens_tracker.functions_to_skip.has(node.name):
            return None

        if self.skip_type_hints:
            node.returns = None

        self._skip_decorators(node)

        parsed_node: ast.AST | None = self._visit_with_context(
            node, NodeContext.FUNCTION, super()._handle_function
        )

        if (
            isinstance(parsed_node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and isinstance(parsed_node.body[-1], ast.Return)
            and (
                returns_literal_none(parsed_node.body[-1])
                or parsed_node.body[-1].value is None
            )
        ):
            if len(parsed_node.body) > 1:
                parsed_node.body.pop()
            else:
                parsed_node.body[0] = ast.Pass()

        return parsed_node

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST | None:
        if self.tokens_tracker.classes_to_skip:
            if self.tokens_tracker.classes_to_skip.has(node.name):
                return None

            node.bases = [
                base
                for base in node.bases
                if not self.tokens_tracker.classes_to_skip.has(
                    get_name_or_full_attribute_id(base)
                )
            ]
            node.keywords = [
                kw
                for kw in node.keywords
                if not self.tokens_tracker.classes_to_skip.has(
                    get_name_or_full_attribute_id(kw.value)
                )
            ]

        self._skip_decorators(node)

        if (
            self.simplify_named_tuple
            and isinstance(node, ast.ClassDef)
            and (
                len(node.bases) == 1
                and isinstance(node.bases[0], ast.Name)
                and node.bases[0].id == "NamedTuple"
                and not node.keywords
                and not node.decorator_list
                and all(
                    isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                    for n in node.body
                )
            )
        ):
            self.simplify_named_tuple = _SimplifyNamedTuple.FOUND
            named_tuple: ast.Call = self._build_named_tuple(node)
            return ast.Assign([ast.Name(node.name)], named_tuple)

        return self._visit_with_context(node, NodeContext.CLASS, self._generic_visit)

    def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt] | None:
        parsed_node: ast.AST | list[ast.stmt] | None = super().visit_If(node)

        if (
            isinstance(parsed_node, ast.If)
            and self.skip_useless_else
            and isinstance(parsed_node.body[-1], (ast.Raise, ast.Return))
        ):
            denested_else: list[ast.stmt] = parsed_node.orelse
            parsed_node.orelse = []
            return [parsed_node, *denested_else]

        return parsed_node

    def visit_Import(self, node: ast.Import) -> ast.AST | None:
        node.names = [
            alias
            for alias in node.names
            if not self.tokens_tracker.module_imports_to_skip.has(
                alias.name if alias.asname is None else alias.asname
            )
        ]

        return node if node.names else None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | None:
        node.names = [
            alias
            for alias in node.names
            if not self.tokens_tracker.from_imports_to_skip.has(
                (
                    ("." * node.level) + (node.module or ""),
                    alias.name if alias.asname is None else alias.asname,
                )
            )
        ]

        return node if node.names else None

    def visit_arg(self, node: ast.arg) -> ast.AST | None:
        if self.skip_type_hints:
            node.annotation = None

        return node

    def visit_Call(self, node: ast.Call) -> ast.AST | None:
        if (
            self.skip_typing_cast
            and isinstance(node.func, ast.Name)
            and node.func.id == "cast"
            and len(node.args) == 2  # noqa: PLR2004
        ):
            return self._generic_visit(node.args[1])

        parsed_node = self._generic_visit(node)

        if not isinstance(parsed_node, ast.Call):
            return parsed_node

        node_id: str | None = get_name_or_full_attribute_id(node.func)
        if node_id is not None and self.tokens_tracker.calls_to_fold.has(node_id):
            constant_or_callable: FoldableConstant | ConstantCall = (
                self.tokens_tracker.calls_to_fold.get(node_id)
            )

            if callable(constant_or_callable):
                if (
                    all(isinstance(n, ast.Constant) for n in node.args)
                    and not node.keywords
                ):
                    args: list[FoldableConstant] = [n.value for n in node.args]  # type: ignore[attr-defined]
                    try:
                        const_eval: FoldableConstant = constant_or_callable(*args)
                    except Exception:
                        _logger.warning(
                            "Failed to call %s to get fold value",
                            node_id,
                            exc_info=True,
                        )
                    else:
                        return build_constant(const_eval)
            else:
                return build_constant(constant_or_callable)

        return parsed_node

    def visit_Assign(self, node: ast.Assign) -> ast.AST | None:
        node.targets = [
            t
            for t in node.targets
            if not self.tokens_tracker.name_or_attr_to_fold.has(
                t_name := get_name_or_full_attribute_id(t)
            )
            and not self.tokens_tracker.assignments_to_skip.has(t_name)
        ]

        return super().visit_Assign(node) if node.targets else None

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:
        node_name: str | None = get_name_or_full_attribute_id(node.target)
        if self.tokens_tracker.name_or_attr_to_fold.has(
            node_name
        ) or self.tokens_tracker.assignments_to_skip.has(node_name):
            return None

        if self.skip_type_hints == TypeHintsToSkip.ALL or (
            self.skip_type_hints == TypeHintsToSkip.ALL_BUT_CLASS_VARS
            and self._node_context != NodeContext.CLASS
        ):
            return (
                None
                if node.value is None
                else self._generic_visit(ast.Assign([node.target], node.value))
            )

        return self._generic_visit(node)

    def visit_Return(self, node: ast.Return) -> ast.AST | None:
        if returns_literal_none(node):
            node.value = None
            return node

        return self._generic_visit(node)

    def visit_Assert(self, node: ast.Assert) -> ast.AST | None:
        return None if self.skip_asserts else self._generic_visit(node)

    def visit_TypeVar(self, node: ast.TypeVar) -> ast.AST | None:
        return None if self.skip_generics_and_alias else self._generic_visit(node)

    def visit_ParamSpec(self, node: ast.ParamSpec) -> ast.AST | None:
        return None if self.skip_generics_and_alias else self._generic_visit(node)

    def visit_TypeVarTuple(self, node: ast.TypeVarTuple) -> ast.AST | None:
        return None if self.skip_generics_and_alias else self._generic_visit(node)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> ast.AST | None:
        return None if self.skip_generics_and_alias else self._generic_visit(node)

    # Removes duplicate passes. Super class handles adding them back if needed
    # such as an empty if body
    def visit_Pass(self, _: ast.Pass) -> ast.AST | None:
        return None

    def visit_Expr(self, node: ast.Expr) -> ast.AST | None:
        if isinstance(
            node.value, ast.Call
        ) and self.tokens_tracker.functions_to_skip.has(
            get_name_or_full_attribute_id(node.value.func)
        ):
            return None

        return self._generic_visit(node)

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST | None:
        parsed_node: ast.AST | None = super().visit_BinOp(node)

        if (
            isinstance(parsed_node, ast.BinOp)
            and isinstance(parsed_node.op, ast.Add)
            and (
                isinstance(parsed_node.left, (ast.Tuple, ast.List))
                or isinstance(parsed_node.right, (ast.Tuple, ast.List))
            )
        ):
            if type(parsed_node.left) is type(parsed_node.right):
                parsed_node.left.elts += parsed_node.right.elts  # type: ignore[attr-defined]
                return parsed_node.left

            if self.collection_concat_to_unpack:
                if isinstance(parsed_node.left, (ast.Tuple, ast.List)):
                    parsed_node.left.elts.append(ast.Starred(parsed_node.right))
                    return parsed_node.left

                parsed_node.right.elts.insert(0, ast.Starred(parsed_node.left))  # type: ignore[attr-defined]
                return parsed_node.right

        return parsed_node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:

        full_attr_id: str | None = get_full_attribute_id(node)
        if (
            not hasattr(node, "no_check_fold")
            and full_attr_id is not None
            and self.tokens_tracker.name_or_attr_to_fold.has(full_attr_id)
        ):
            return build_constant(
                self.tokens_tracker.name_or_attr_to_fold.get(full_attr_id)
            )

        if isinstance(node.value, (ast.Attribute, ast.Name)):
            node.value.no_check_fold = True  # type: ignore[union-attr]

        return self._generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.AST:

        if not hasattr(
            node, "no_check_fold"
        ) and self.tokens_tracker.name_or_attr_to_fold.has(node.id):
            return build_constant(self.tokens_tracker.name_or_attr_to_fold.get(node.id))

        return node

    def _visit_with_context[P, R](
        self, node: P, context: NodeContext, visitor: Callable[[P], R]
    ) -> R:
        previous_value: NodeContext = self._node_context
        self._node_context = context
        try:
            return visitor(node)
        finally:
            self._node_context = previous_value

    def _skip_decorators(
        self,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        if self.tokens_tracker.decorators_to_skip:
            node.decorator_list = [
                n
                for n in node.decorator_list
                if not self.tokens_tracker.decorators_to_skip.has(
                    get_name_or_full_attribute_id(n)
                )
            ]

    @staticmethod
    def _build_named_tuple(node: ast.ClassDef) -> ast.Call:
        assert node.body, "Empty node body during NamedTuple simplification"

        defaults: list[ast.expr] = (
            [node.body[0].value] if node.body[0].value is not None else []  # type: ignore[attr-defined]
        )

        for i in range(1, len(node.body)):
            assign: ast.AnnAssign = node.body[i]  # type: ignore[assignment]
            if assign.value is not None:
                defaults.append(assign.value)
            elif node.body[i - 1].value is not None:  # type: ignore[attr-defined]
                raise ValueError(
                    f'namedtuple "{node.name}" has '
                    "non-default following a default field"
                )

        keywords: list[ast.keyword] = (
            [ast.keyword("defaults", ast.List(defaults))] if defaults else []
        )

        return ast.Call(
            ast.Name("namedtuple"),
            [
                ast.Constant(node.name),
                ast.List([ast.Constant(n.target.id) for n in node.body]),  # type: ignore[attr-defined]
            ],
            keywords,
        )

    @staticmethod
    def _is_overload_function(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
        return (
            len(node.decorator_list) == 1
            and isinstance(node.decorator_list[0], ast.Name)
            and node.decorator_list[0].id == "overload"
        )


class LastPassOptimizer(AstTransformerBase, AstVisitorProtocol):
    """Removes unused import nodes from AST and other final touches."""

    __slots__ = ("_names_and_attrs", "_skip_unused_imports")

    def __init__(
        self, skip_unused_imports: bool, imports_to_preserve: Iterable[str]
    ) -> None:
        self._skip_unused_imports: bool = skip_unused_imports
        self._names_and_attrs: set[str] = set(imports_to_preserve)

    def visit(self, node: ast.Module) -> None:
        self._generic_visit(node)

    @override
    def _add_node_to_body(self, new_nodes: list[ast.AST], node: ast.AST) -> None:
        if new_nodes:
            previous_node: ast.AST = new_nodes[-1]
            if (
                isinstance(node, ast.Import) and isinstance(previous_node, ast.Import)
            ) or (
                isinstance(node, ast.ImportFrom)
                and isinstance(previous_node, ast.ImportFrom)
                and node.module == previous_node.module
                and node.level == previous_node.level
            ):
                node.names += previous_node.names
                new_nodes[-1] = node
                return

        new_nodes.append(node)

    @override
    @staticmethod
    def _alter_node_list_visit_order(ast_list: list[ast.AST]) -> Iterable[ast.AST]:
        return reversed(ast_list)

    def visit_Import(self, node: ast.Import) -> ast.Import | None:
        if not self._skip_unused_imports:
            return node

        self._filter_imports(node)

        return node if node.names else None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.ImportFrom | None:
        if not self._skip_unused_imports:
            return node

        if node.module != "__future__":
            self._filter_imports(node)

        return node if node.names else None

    def visit_Name(self, node: ast.Name) -> ast.Name:
        self._names_and_attrs.add(node.id)
        return node

    def visit_Attribute(self, node: ast.Attribute) -> ast.AST:
        self._names_and_attrs.add(node.attr)
        return self._generic_visit(node)

    def _filter_imports(self, node: ast.Import | ast.ImportFrom) -> None:
        node.names = [
            alias
            for alias in node.names
            if (alias.asname or alias.name) in self._names_and_attrs
        ]

    def visit_While(self, node: ast.While) -> ast.AST:
        if isinstance(node.test, ast.Constant) and node.test.value:
            # 1 is faster than True in python 2
            # They are the same in python 3, but less size
            node.test.value = 1

        return self._generic_visit(node)


class _FunctionLocalsFolder(AstTransformerBase, AstVisitorProtocol):
    __slots__ = ("_folds",)

    def __init__(self, folds: dict[str, ast.Constant]) -> None:
        self._folds: dict[str, ast.Constant] = folds

    def visit(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> ast.AST | None:
        node.targets = [
            target
            for target in node.targets
            if not isinstance(target, ast.Name) or target.id not in self._folds
        ]

        return self._generic_visit(node) if node.targets else None

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:

        if isinstance(node.target, ast.Name) and node.target.id in self._folds:
            return None

        return self._generic_visit(node)

    def visit_Name(self, node: ast.Name) -> ast.Name | ast.Constant:
        if node.id in self._folds:
            return self._folds[node.id]

        return node


class Uglifier(AstTransformerBase, AstVisitorProtocol):
    """Compresses certain tokens."""

    __slots__ = (
        "_name_remapper",
        "names_to_uglify",
        "shorten_private_functions",
    )

    def __init__(
        self,
        names_to_uglify: Iterable[str],
        shorten_private_functions: bool,
    ) -> None:
        self.names_to_uglify: Iterable[str] = names_to_uglify
        self.shorten_private_functions: bool = shorten_private_functions

    def visit(self, node: ast.Module) -> None:
        if not self.names_to_uglify and not self.shorten_private_functions:
            return

        names: set[str] = NameAggregator().visit(node)
        name_generator = UglyNameGenerator(excludes=names)
        self._name_remapper = {
            n: new_name
            for n in sorted(self.names_to_uglify)
            if (new_name := name_generator.get_ugly_name(len(n) - 1)) is not None
        }

        if self.shorten_private_functions:
            private_name_generator = UglyNameGenerator("_", names)

            # TODO: Deterministic toggle
            private_functions: set[str] = PrivateFunctionAggregator().visit(node)
            private_functions_map: dict[str, str] = {
                old_name: new_name
                for old_name in sorted(private_functions)
                if (new_name := private_name_generator.get_ugly_name(len(old_name) - 1))
                is not None
            }
            self._name_remapper |= private_functions_map

        self._generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> ast.Attribute:
        parsed_node: ast.Attribute = self._generic_visit(node)  # type: ignore[assignment]

        if parsed_node.attr in self._name_remapper:
            parsed_node.attr = self._name_remapper[parsed_node.attr]

        return parsed_node

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if node.id in self._name_remapper:
            node.id = self._name_remapper[node.id]

        return node

    def visit_arg(self, node: ast.arg) -> ast.arg:
        if node.arg in self._name_remapper:
            node.arg = self._name_remapper[node.arg]

        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST | None:
        return self._handle_function(node)

    def _handle_function(
        self, node: ast.AsyncFunctionDef | ast.FunctionDef
    ) -> ast.AST | None:
        if node.name in self._name_remapper:
            node.name = self._name_remapper[node.name]

        return self._generic_visit(node)
