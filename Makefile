VENV_BIN := $(if $(wildcard .venv/bin/ruff),.venv/bin/,)
PYTHON := $(if $(wildcard .venv/bin/python),.venv/bin/python,python)

.PHONY: help install format format-check lint typecheck security test \
        bloat-check bloat-complexity bloat-size bloat-lint bloat-docstrings \
        bloat-deps bloat-deadcode bloat-arch bloat-web

help: ## Show this help message
	@echo "Usage: make [target]"
	@echo ""
	@echo "Available commands:"
	@grep "##" $(MAKEFILE_LIST) | grep -v "grep" | sort

install: ## Install dev and quality dependencies
	$(PYTHON) -m pip install -r requirements-dev.txt

format: ## Format code with Ruff
	$(VENV_BIN)ruff format src scripts

format-check: ## Check Ruff formatting without modifying files
	$(VENV_BIN)ruff format --check src scripts

lint: ## Lint code with Ruff
	$(VENV_BIN)ruff check src tests scripts

typecheck: ## Type-check code with Pyright
	$(VENV_BIN)pyright

security: ## Run Bandit security scanner
	$(VENV_BIN)bandit -r src --severity-level medium -c pyproject.toml

BLOAT_CHECKS := bloat-complexity bloat-size bloat-lint bloat-docstrings bloat-deps bloat-deadcode bloat-arch bloat-web

bloat-check: ## Run all bloat, complexity, size, docstring, dependency, deadcode, arch, and web checks
	@failed=""; \
	for check in $(BLOAT_CHECKS); do \
		echo "==> $$check"; \
		$(MAKE) --silent --no-print-directory $$check || failed="$$failed $$check"; \
	done; \
	[ -z "$$failed" ] && echo "bloat-check: OK" || { echo "bloat-check: FAILED:$$failed"; exit 1; }

bloat-complexity: ## Ratcheted cognitive complexity check (complexipy)
	@$(PYTHON) scripts/complexity_ratchet.py

bloat-size: ## Ratcheted file/class/function size check
	@$(PYTHON) scripts/size_budget.py

bloat-lint: ## Lint src/ with Ruff complexity and docstring rules
	@$(VENV_BIN)ruff check src

bloat-docstrings: ## Check docstring line budgets
	@$(PYTHON) scripts/docstring_budget.py

bloat-deps: ## Check declared vs imported dependencies
	@$(VENV_BIN)deptry .

bloat-deadcode: ## Check for unused symbols in src/
	@$(VENV_BIN)vulture src scripts/vulture_whitelist.py --min-confidence 80

bloat-arch: ## Check layer and sibling boundaries
	@$(VENV_BIN)lint-imports

bloat-web: ## Check JS complexity and function size
	@$(VENV_BIN)lizard -C 15 -L 60 -a 6 web/app.js $(wildcard web/js)

test: ## Run pytest suite with coverage gate
	$(PYTHON) -m pytest tests --cov=src --cov-config=.coveragerc --cov-report=term-missing --cov-fail-under=85 -ra
