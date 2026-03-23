# Oscar Autoresearch Program

You are optimizing **weather probability calibration** for Oscar. Objective metric: **average Brier score** on resolved trades (lower is better).

## Editable surface

- `skills/market_scanner/weather_scanner.py`: `typical_error_f` in `analyze_weather_with_claude`, and default `MIN_EDGE` fallback in `os.environ.get("MIN_EDGE", ...)`.
- `skills/market_scanner/system_prompt.txt`: wording only when explicitly approved (higher risk).

## Read-only

- `skills/market_scanner/backtest.py`, `memory.py`, `market_scanner.py`, `api.py`, `.env` secrets.

## Loop

1. Measure baseline Brier via `python skills/market_scanner/backtest.py`.
2. Propose **one** numeric change with a testable hypothesis.
3. Apply change, re-run backtest.
4. If Brier improves, keep (git commit). Else revert.
5. Log every experiment to `results.tsv` and table `autoresearch_log`.

## Priority

1. `typical_error_f` (2.0–5.0°F)
2. Default `MIN_EDGE` fallback (0.02–0.10)
3. City-specific errors (future)
4. Prompt wording (human-gated)

## Safety

- Stop the session if Brier degrades more than 15% from session start.
- Never change API keys or live/paper flags from this loop.
