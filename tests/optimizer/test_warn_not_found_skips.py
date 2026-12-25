from unittest.mock import patch

from personal_python_ast_optimizer.config import (
    OptimizeConfig,
    PerfOptimizationsConfig,
    TokensToFold,
    TokensToSkip,
    TokensToSkipConfig,
)
from personal_python_ast_optimizer.run import optimize_source_and_minify


def test_warn_unused_skips() -> None:
    """Should warn when configured and input not found."""
    no_warn_source: str = """
import os

from bar import class_dec

SOME_CONST=1
OTHER_CONST=SOME_CONST

def foo():
    print(1)

@class_dec
class DEF(ABC):a=1
"""

    warn_source: str = "b=1"

    with patch(
        "personal_python_ast_optimizer._optimize.utils._logger.warning"
    ) as mock_logger_warning:
        config = OptimizeConfig(
            tokens_to_skip=TokensToSkipConfig(
                assignments_to_skip=TokensToSkip({"a"}, []),
                classes_to_skip=TokensToSkip({"ABC"}, []),
                decorators_to_skip=TokensToSkip({"class_dec"}, []),
                from_imports_to_skip=TokensToSkip({("bar", "class_dec")}, []),
                functions_to_skip=TokensToSkip({"foo"}, []),
                module_imports_to_skip=TokensToSkip({"os"}, []),
            ),
            perf_optimizations=PerfOptimizationsConfig(
                name_or_attr_to_fold=TokensToFold({"SOME_CONST": 1}, [])
            ),
        )

        optimize_source_and_minify(no_warn_source, config)
        mock_logger_warning.assert_not_called()

        optimize_source_and_minify(warn_source, config)
        assert mock_logger_warning.call_count == 7
