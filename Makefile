PYTHON ?= python3
DB ?= .local/demo.sqlite3
VENV ?= .venv

.PHONY: setup run seed evaluate dashboard

setup: $(VENV)/bin/python

seed: setup
	$(VENV)/bin/python -m app.cli --db $(DB) --seed

run: setup seed
	$(VENV)/bin/python -m app.cli --db $(DB) --channel sms --sender +91-90000-00004 --event-id neha-sms-demo --body "Can you check my current loans?"
	$(VENV)/bin/python -m app.cli --db $(DB) --channel email --sender neha@example.test --event-id neha-email-demo --timestamp 2026-12-26T00:00:00+00:00 --subject "Monthly income" --body "My monthly take-home income is ₹62,000."

evaluate: setup
	$(VENV)/bin/python -m app.evaluate

dashboard: setup
	$(VENV)/bin/streamlit run dashboard.py

$(VENV)/bin/python: requirements.txt
	$(PYTHON) -m venv $(VENV)
	$(VENV)/bin/python -m pip install -r requirements.txt
