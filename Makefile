# pg-ai-advisor — demo and development
#   make demo                    # demo DB + workload + advisor with recorded LLM answers (no API key needed)
#   make demo PROVIDER=rules     # built-in heuristics, no LLM
#   make demo PROVIDER=claude    # live Claude API (ANTHROPIC_API_KEY)
#   make demo PROVIDER=ollama    # live local model (OLLAMA_URL, OLLAMA_MODEL)
PROVIDER ?= replay
DSN      ?= host=127.0.0.1 port=5460 dbname=shop user=advisor password=advisor
PY       ?= .venv/bin/python
COMPOSE  = docker compose -f demo/docker-compose.yml

.PHONY: venv up workload demo test down clean

venv:
	test -x $(PY) || python3 -m venv .venv
	$(PY) -m pip install -q -e ".[dev,claude]"

up:
	$(COMPOSE) up -d --build --wait

workload:
	$(PY) demo/workload.py --rounds 15

demo: venv up workload
	$(PY) -m pg_ai_advisor --dsn "$(DSN)" --top 6 --provider $(PROVIDER)

test: venv up
	$(PY) -m pytest -q

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down -v
	rm -rf reports .venv
