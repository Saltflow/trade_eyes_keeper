# Contributing

## Development Setup

```bash
python -m venv venv
source venv/bin/activate  # or venv\Scripts\activate on Windows
pip install -r requirements.txt
# Linux: install system dependencies for PDF generation
sudo apt install -y texlive-xetex poppler-utils
```

## Running Tests

```bash
pytest tests/ -p no:capture -q
pytest tests/ --cov=src --cov-report=term
```

Individual test files:

```bash
python -m pytest tests/validation tests/test_scope_boundary.py tests/test_reference_config.py
python -m pytest tests/test_import_smoke.py tests/triggers/test_core.py
```

## Code Style

- Line length: 88 characters
- Double quotes for strings
- Type hints required for function signatures
- Import order: standard library → third-party → local
- Run `ruff check src/` before committing

## Commit Convention

```
feat:     New feature
fix:      Bug fix
docs:     Documentation change
refactor: Code restructuring (no behavior change)
test:     Test additions or fixes
chore:    Build/config/maintenance
```

## Pull Request Process

1. Run `pytest tests/` and ensure all tests pass
2. Run `ruff check src/` and fix any issues
3. Update `docs/llm/proj4llm.md` if the design changes
4. Add tests for new functionality
5. Request review from a maintainer

## Project Structure

Read the [source map](src/README.md) and [production audit](docs/development/tek_feature_audit_20261213.md).
TEK owns monitoring, holdings, triggers, reports and delivery. XBorder owns research
and valuation. Keep the client opt-in and test failure cases without live delivery.

## Security

HTTP management, OTP and the old research execution modules have been retired.
See the [documentation index](docs/README.md) and
[architecture overview](docs/architecture_overview.md) for current entrypoints.

- Never commit API keys, passwords, or SSH keys
- Use `config/.env` for secrets (gitignored)
- Report security issues privately, not in public issues
