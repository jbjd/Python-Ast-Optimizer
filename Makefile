format:
	ruff check . --fix

validate:
	ruff check .
	ruff format --check
	ty check .
	codespell -I .codespellignore personal_python_ast_optimizer tests setup.py CHANGELOG.md README.md

test: export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
test:
	coverage run --source=personal_python_ast_optimizer -m pytest
	@coverage report -m
