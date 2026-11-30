VENV ?= .venv
PYTHON := $(VENV)/bin/python
UVICORN := $(VENV)/bin/uvicorn
PYTEST := $(VENV)/bin/pytest
RUFF := $(VENV)/bin/ruff

.PHONY: install run test lint build

install:
	uv venv $(VENV)
	uv pip install -e ".[dev]"

run:
	$(UVICORN) fastapi_reverse_proxy.server:app --host $${HOST:-0.0.0.0} --port $${PORT:-8000} --no-access-log

test:
	$(PYTEST) -v

lint:
	$(RUFF) check src tests

build:
	docker build -t fastapi-reverse-proxy:local .
