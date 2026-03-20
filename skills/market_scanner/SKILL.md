# market_scanner

Skill para OpenClaw que escanea Polymarket cada 5 minutos,
analiza mercados con Claude y ejecuta trades automáticamente.

## Trigger
Cron: `*/5 * * * *`

## Entry points
- `market_scanner.py::scan_and_trade()` — scan y trade principal
- `self_improve.py::check_performance()` — mejora automática (cron: `0 9 * * *`)
- `telegram_handler.py::handle_command(text)` — comandos de Telegram

## Variables de entorno requeridas
```
ANTHROPIC_API_KEY       # Claude API
OPENAI_API_KEY          # Codex/GPT-4 para self-improvement
POLY_PRIVATE_KEY        # Polygon wallet private key
POLY_API_KEY            # Polymarket CLOB API key
POLY_API_SECRET         # Polymarket CLOB API secret
POLY_API_PASSPHRASE     # Polymarket CLOB API passphrase
TELEGRAM_TOKEN          # Token del bot de Telegram
TELEGRAM_CHAT_ID        # Chat ID donde reportar
```

## Variables opcionales (tienen defaults)
```
NEWS_API_KEY            # NewsAPI.org para headlines
EXA_API_KEY             # Exa.ai como fallback de noticias
MIN_EDGE=0.10           # Edge mínimo para tradear
MIN_CONFIDENCE=0.70     # Confianza mínima para tradear
TRADE_SIZE_USD=10.0     # Tamaño de cada trade en USD
MAX_MARKETS_PER_SCAN=20 # Mercados a analizar por scan
MIN_VOLUME_USD=50000    # Volumen mínimo 24h del mercado
WIN_RATE_THRESHOLD=0.55 # Win rate mínimo antes de auto-mejora
MEMORY_DB_PATH=/data/openclaw_memory.db
```

## Comandos Telegram
- `/status` — estado actual y P&L
- `/report` — reporte semanal
- `/pause [horas]` — pausar trading
- `/resume` — reanudar
- `/positions` — posiciones abiertas
- `/stop` — detener todo
- `/scan` — scan manual

## Archivos
```
market_scanner.py   — scan loop principal
system_prompt.txt   — instrucciones de Claude
self_improve.py     — auto-mejora con Codex
memory.py           — persistencia SQLite
helpers.py          — BTC spot, news, Telegram
telegram_handler.py — comandos del usuario
```

## Estrategia de trading
Claude estima probabilidad real vs precio de mercado.
Trade si: `edge > 0.10` AND `confidence > 0.70`
Auto-mejora si: `win_rate_7d < 0.55`
