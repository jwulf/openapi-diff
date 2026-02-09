.PHONY: help venv install diff clean

PYTHON ?= 3.14
VENV_DIR ?= .venv
OUT_DIR ?= out

help:
	@echo "Targets:"
	@echo "  make venv       Create uv venv (Python $(PYTHON))"
	@echo "  make install    Install package editable into venv"
	@echo "  make diff       Run diff (writes to $(OUT_DIR)/)"
	@echo "  make clean      Remove build artifacts and outputs"

venv:
	uv venv --python $(PYTHON) --allow-existing

install: venv
	. $(VENV_DIR)/bin/activate && uv pip install -e .

diff: install
	. $(VENV_DIR)/bin/activate && camunda-openapi-diff diff --out-dir $(OUT_DIR) --no-validate

clean:
	rm -rf $(OUT_DIR) .cache $(VENV_DIR)
