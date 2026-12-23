# The reader app. The makefile builds the PDFs.
default:
    @just --list

check:
    uv run ruff format --check .
    uv run ruff check .
    uv run basedpyright
    uv run pytest -q -n auto

format:
    uv run ruff format .
    uv run ruff check --fix .

# Check, restart and verify the live app; goes back on failure
deploy:
    ~/app-standard/deploy.sh tsumego
