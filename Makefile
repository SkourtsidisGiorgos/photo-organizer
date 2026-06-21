.PHONY: install lint format format-check typecheck test check run-gui run-cli

install:
	pip install -e ".[dev]"

lint:
	ruff check src tests

format:
	ruff format src tests

format-check:
	ruff format --check src tests

typecheck:
	mypy src

test:
	pytest

# Everything CI runs.
check: lint format-check typecheck test

run-gui:
	photorganizer-gui

run-cli:
	photorganizer --help
