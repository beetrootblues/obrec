# obrec - install / test / smoke / clean
PY ?= python3
PIP ?= $(PY) -m pip
DURATION ?= 45

.PHONY: install install-dev test test-unit test-integration test-live test-report smoke lint clean help

help:
	@echo "make install      install runtime deps + package (editable)"
	@echo "make install-dev  also install pytest"
	@echo "make test         run functional + integration tests"
	@echo "make test-unit    functional tests only"
	@echo "make test-integration  CLI end-to-end tests (offline, synthetic feed)"
	@echo "make test-live    opt-in tests against real venue endpoints"
	@echo "make test-report  run everything and print a Markdown summary"
	@echo "make smoke        live 3-venue smoke (DURATION=$(DURATION)s) -> artifacts/smoke/"
	@echo "make clean        remove caches and local recordings"

install:
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -r requirements.txt
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -e .

install-dev: install
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -r requirements-dev.txt

test: test-unit test-integration

test-unit:
	$(PY) -m pytest -q tests --ignore=tests/integration

test-integration:
	$(PY) -m pytest -q tests/integration

test-live:
	OBREC_LIVE=1 $(PY) -m pytest -q tests/integration -k live

test-report:
	$(PY) scripts/test_summary.py

smoke:
	bash scripts/smoke.sh $(DURATION)

clean:
	rm -rf .pytest_cache build dist *.egg-info artifacts data
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
