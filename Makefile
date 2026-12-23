.PHONY: setup data run test eval canary canary-bad lint
export PYTHONPATH=src
setup:            ## install
	python -m venv .venv && .venv/bin/pip install -e ".[dev]"
data:             ## make demo documents, run bronze/silver/gold, build indexes
	python -m plm.synth && python -m plm.lake.pipeline && python -m plm.release.index_manager dev
run:              ## open http://localhost:8000
	uvicorn plm.api:app --port 8000
test:
	pytest -q
eval:             ## DeepEval gate
	python -m plm.evals.run
canary:           ## good release: promoted
	python -m plm.release.canary
canary-bad:       ## bad release: rolled back
	python -m plm.release.canary --bad --skip-eval
lint:
	ruff check . && python -m plm.config && python infra/check_tf.py
