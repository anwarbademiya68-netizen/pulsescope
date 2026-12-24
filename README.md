# PulseScope v3

## Local (Windows)
    python -m venv .venv
    .venv\Scripts\pip install -r requirements.txt
    copy .env.example .env     (fill in both values)
    .venv\Scripts\python app.py
Open http://localhost:8080, user `viewer`.

## Railway (phone access over HTTPS)
Private repo, one replica, volume mounted at `/data`. Variables:
`COINGECKO_API_KEY`, `DASHBOARD_PASSWORD`, `DB_PATH=/data/crypto.db`, `HOST=0.0.0.0`, `TRUST_PROXY=1`.

## Optional settings
`TOP_COINS=150`, `MAX_PAGES=4`, `MIN_2H_VOLUME=500000`

## Limits
Signals cover only coins with a Binance USDT pair. Scores are heuristics, not probabilities. No trading.
