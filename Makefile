VENV ?= .venv
PYTHON := $(VENV)/bin/python
UVICORN := $(VENV)/bin/uvicorn
PYTEST := $(VENV)/bin/pytest
RUFF := $(VENV)/bin/ruff
MYPY := $(VENV)/bin/mypy

.PHONY: install run test lint typecheck build

install:
	uv venv $(VENV)
	uv pip install -e ".[dev]"

run:
	$(UVICORN) fastapi_reverse_proxy.server:app --host $${HOST:-0.0.0.0} --port $${PORT:-8000} --no-access-log

test:
	$(PYTEST) -v

lint:
	$(RUFF) check src tests

typecheck:
	$(MYPY) src

build:
	docker build -t fastapi-reverse-proxy:local .
