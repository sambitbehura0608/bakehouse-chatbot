# Bakehouse Sales Chatbot

A Databricks App: FastAPI backend + React (no build step) frontend, backed by a Genie agent.
Pushes to `main` run the tests and, when they pass, auto-deploy the app.

## Structure

```
├── app.yaml                  # Databricks Apps runtime entry (uvicorn -> backend/app.py)
├── requirements.txt          # Runtime dependencies (installed by the Apps runtime)
├── backend/
│   └── app.py                # FastAPI: /api/meta, /api/me, /api/total-sales, /api/chat
├── frontend/
│   └── index.html            # React + Tailwind single-file UI (dark theme)
├── tests/
│   ├── conftest.py           # Makes backend/ importable
│   └── test_api.py           # pytest suite with a fake WorkspaceClient (no Databricks creds needed)
└── .github/workflows/deploy.yml
```

## API

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/` | GET | Serves the frontend |
| `/api/health` | GET | Liveness probe |
| `/api/me` | GET | Caller identity (X-Forwarded-Email), scopes saved sessions |
| `/api/meta` | GET | Franchises, products and sales date range for the UI pickers (cached) |
| `/api/total-sales` | POST | Fixed SQL over `samples.bakehouse.sales_transactions` for the filter window |
| `/api/chat` | POST | Genie follow-ups; `conversation_id` continues an existing conversation |

## Local development

```bash
pip install -r requirements.txt pytest httpx
pytest tests -v                 # run the suite (no Databricks credentials needed)
cd backend && uvicorn app:app --reload   # serve locally
```

## Deploy

Automatic: push to `main` -> GitHub Action runs `pytest`, then deploys with
`databricks apps deploy bakehouse-chatbot`. Requires the repo secrets
`DATABRICKS_HOST` and `DATABRICKS_TOKEN`.
