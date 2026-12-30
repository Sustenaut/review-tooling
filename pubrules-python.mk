# Managed by pubrules 0.81.0: `pubrules sync` rewrites this file, and
# `pubrules sync --check` fails when it differs. Include it from the Makefile,
# and set the variables below there, before the include; targets of your own
# go there too. It is the same in every Python package, so a rule set here
# (the suite on every core, its coverage in coverage/coverage.xml) holds in each.
SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help
export PATH := $(CURDIR)/.venv/bin:$(PATH)

# Arguments to pytest: the suite runs on every core (pytest-xdist, which
# tests/requirements-pubrules.txt pins); PYTEST_ARGS = runs it on one.
PYTEST_ARGS ?= -n auto
# Variables the suite needs, as NAME=value words, such as
# PYTHONPATH=$(CURDIR)/src for a package that is not installed.
FUNCTIONAL_ENV ?=
# What venv installs editable, with no dependencies: the checkout, or nothing.
EDITABLE ?= .

.PHONY: help venv functional links rules retest lint fmt lock cublets sync-check wheel clean

help: ## Available targets
	@grep -hE '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk -F':.*?## ' '{printf "  %-12s %s\n", $$1, $$2}'

venv: ## Hash-locked environment, with this checkout installed editable
	python3 -m venv .venv
	tests/install-lock .venv/bin/pip
	$(if $(EDITABLE),.venv/bin/pip install --quiet --no-deps -e $(EDITABLE))
	@# The files builds make (pubrules.json derived), which an editable install reads here.
	if .venv/bin/pubrules derived --help >/dev/null 2>&1; then .venv/bin/pubrules derived --write --built; fi

functional: ## The Gherkin suite on every core, with its coverage in coverage/coverage.xml
	rm -rf coverage && mkdir coverage
	cd tests && $(FUNCTIONAL_ENV) COVERAGE_RCFILE=$(CURDIR)/pyproject.toml COVERAGE_FILE=$(CURDIR)/coverage/.coverage \
	  ../.venv/bin/coverage run -m pytest -q $(PYTEST_ARGS)
	COVERAGE_FILE=coverage/.coverage .venv/bin/coverage combine -q
	COVERAGE_FILE=coverage/.coverage .venv/bin/coverage xml -q

# Which tests run which code (pubtest's README, "Links"): the suite again, each
# test noted by the line it runs. The core is the one that tells each test's
# lines apart, on every Python. It needs pubtestrules 0.8.9,
# and `rules`, for a package with a [tool.pubdep] table, a pubdep later than 0.1.0.
links: ## Run the suite and link each function to the tests that ran it
	$(MAKE) functional PYTEST_ARGS="$(PYTEST_ARGS) -p pubtest.trace" COVERAGE_CORE=ctrace
	.venv/bin/pubtest links

rules: links ## Fail unless each rule with an id (pubdep's README, "Rules") has scenarios that run its item
	.venv/bin/pubdep rules --check

retest: ## Run the tests of what changed since `make links`
	.venv/bin/pubtest tests
	.venv/bin/pubtest tests --args > coverage/tests.args
	if [ -s coverage/tests.args ]; then cd tests && $(FUNCTIONAL_ENV) ../.venv/bin/python -m pytest -q $(PYTEST_ARGS) @../coverage/tests.args; fi

# Ruff, with the rules of pubrules-ruff.toml, which pyproject.toml extends:
# what the lint job runs where the ci block gives "lint": "make lint".
lint: ## Ruff's lint and format checks, as CI runs them
	.venv/bin/ruff check .
	.venv/bin/ruff format --check .

fmt: ## Format the code, and apply Ruff's safe fixes
	.venv/bin/ruff check --fix .
	.venv/bin/ruff format .

lock: ## Pin tests/requirements.txt, with hashes, in tests/requirements.lock
	./pubrules lock

# Where pyproject.toml has a [tool.pubdep] table: the cublets record, which the
# functional job checks with `pubdep cublets --check`. `pubrules lock` writes it
# again too, since a cublet's id hashes the versions of what it imports.
cublets: ## Write the cublets record again (pubdep), after a code change
	.venv/bin/pubdep cublets --write

sync-check: ## Fail if pubrules' managed files differ from the pinned version's
	./pubrules sync --check

wheel: ## Build the wheel a release carries
	.venv/bin/pip wheel --quiet --no-deps . -w dist

clean: ## Remove build artifacts
	rm -rf build dist coverage src/*.egg-info .pytest_cache tests/.pytest_cache
