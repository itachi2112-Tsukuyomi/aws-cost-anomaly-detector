PYTHON ?= python3

.PHONY: install test lint simulate tf-fmt tf-validate

install:
	$(PYTHON) -m pip install -r requirements-dev.txt

test:
	PYTHONPATH=src $(PYTHON) -m pytest -q

lint:
	ruff check src tests
	ruff format --check src tests

# Runs the full pipeline on synthetic data; no AWS account needed.
simulate:
	PYTHONPATH=src $(PYTHON) -m cost_anomaly simulate --currency INR --scale 80 --show-payload

tf-fmt:
	terraform -chdir=terraform fmt -recursive

tf-validate:
	terraform -chdir=terraform init -backend=false -input=false
	terraform -chdir=terraform validate
