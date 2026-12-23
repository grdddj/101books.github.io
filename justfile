# The reader app. The makefile builds the PDFs.

# List the recipes
default:
    @just --list

# Install everything needed for development
setup:
    uv sync

# Run the app locally with test data
dev *args:
    uv run python -m reader.server --port 8124 --data-dir dev-data {{ args }}

# Format and apply the safe lint fixes
format:
    uv run ruff format .
    uv run ruff check --fix .
    npx --yes @biomejs/biome@2.6.12 check --write .

lint:
    uv run ruff format --check .
    uv run ruff check .
    git ls-files '*.sh' | xargs -r uv run shellcheck
    npx --yes @biomejs/biome@2.6.12 check .

typecheck:
    uv run basedpyright

test *args:
    uv run pytest -q -n auto {{ args }}
    node --test tests/test_app.mjs

# Everything a deployment requires
check: lint typecheck test

# Check, restart and verify the live app; goes back on failure
deploy:
    ~/app-standard/deploy.sh tsumego

# Follow the live logs, e.g. `just logs -p warning --since today`
logs *args:
    journalctl -u tsumego -f {{ args }}
