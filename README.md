# Cryptex — market sentiment dashboard

Real-time dashboard for crypto assets and a stock: prices over WebSocket, news sentiment scored by an LLM (with a local fallback), charts, watchlist, alerts and a portfolio with live P&L.

![Dashboard](docs/dashboard.png)

## Features

- Live prices from CoinGecko and Yahoo Finance; a Geometric Brownian Motion simulator takes over when they are unavailable or rate-limited
- Sentiment for Google News headlines: LLM through OpenRouter, with a local VADER-style engine as fallback
- Circuit breaker around the LLM and supervised background tasks with exponential backoff
- Sentiment heatmap, price and sentiment charts, Fear & Greed index, order book imbalance
- Accounts (JWT), watchlist, price and sentiment alerts, portfolio tracking
- AI chat assistant that answers with current market context (needs an LLM key)

## Tech stack

**Backend:** Python 3.12, FastAPI, MongoDB (Motor), Pydantic, pytest, ruff, mypy (strict)
**Frontend:** Vue 3, TypeScript, Pinia, TanStack Query, ECharts, Tailwind CSS
**Infrastructure:** Docker Compose, Nginx, GitHub Actions

## Architecture

```mermaid
graph LR
    UI[Vue client] -- REST --> API[FastAPI]
    UI <-- WebSocket --> API
    API --> DB[(MongoDB)]
    Tasks[Background tasks] --> Feeds[Price feeds / simulator]
    Tasks --> News[Google News RSS]
    News --> CB{Circuit breaker}
    CB -- closed --> LLM[OpenRouter]
    CB -- open --> Local[Local sentiment engine]
    Tasks --> DB
```

## Run with Docker

```bash
docker compose up --build
```

Open http://localhost:8080 (API docs: http://localhost:8000/docs).
No keys are required. To enable LLM scoring and the chat, copy `backend/.env.example` to `backend/.env` and set `LLM_API_KEY`.

## Local development

You need MongoDB on `localhost:27017`.

```bash
pip install -r backend/requirements.txt
uvicorn backend.app.main:app --reload          # API

cd frontend && npm ci
VITE_API_URL=http://localhost:8000 npm run dev  # client
```

## Checks

```bash
ruff check backend && ruff format --check backend
mypy --strict --explicit-package-bases backend/
python -m pytest
cd frontend && npm run build
```
