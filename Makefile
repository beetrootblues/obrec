# obrec - install / test / smoke / clean
PY ?= python3
PIP ?= $(PY) -m pip
DURATION ?= 45

.PHONY: install install-dev test smoke lint clean help

help:
	@echo "make install      install runtime deps + package (editable)"
	@echo "make install-dev  also install pytest"
	@echo "make test         run unit tests"
	@echo "make smoke        live 3-venue smoke (DURATION=$(DURATION)s) -> artifacts/smoke/"
	@echo "make clean        remove caches and local recordings"

install:
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -r requirements.txt
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -e .

install-dev: install
	$(PIP) install $(if $(VIRTUAL_ENV),,--break-system-packages) -q -r requirements-dev.txt

test:
	$(PY) -m pytest -q

smoke:
	bash scripts/smoke.sh $(DURATION)

clean:
	rm -rf .pytest_cache build dist *.egg-info artifacts data
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
