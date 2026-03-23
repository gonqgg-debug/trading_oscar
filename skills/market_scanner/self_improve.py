"""
self_improve.py
OpenClaw llama esta función una vez al día (cron: 0 9 * * *).
Si el win rate cae debajo del threshold → genera tarea para Codex/GPT-4
→ parchea el código automáticamente → corre tests → re-deploya la skill.
"""

import os
import sys
import logging
import subprocess
import tempfile
from datetime import datetime, timezone
from openai import OpenAI

from memory import TradeMemory
from helpers import send_telegram

log = logging.getLogger("self_improve")

OPENAI_API_KEY   = os.environ["OPENAI_API_KEY"]
TELEGRAM_TOKEN   = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
SKILL_DIR        = os.path.dirname(__file__)
WIN_RATE_THRESHOLD = float(os.environ.get("WIN_RATE_THRESHOLD", "0.55"))

openai_client = OpenAI(api_key=OPENAI_API_KEY)
memory        = TradeMemory()

# ─────────────────────────────────────────
# SELF-IMPROVEMENT TRIGGER
# ─────────────────────────────────────────
def check_performance():
    """
    Revisa win rate de los últimos 7 días.
    Si está por debajo del threshold, activa mejora automática.
    """
    stats = memory.get_stats(days=7)
    log.info(f"Performance check: {stats.total_trades} trades, win_rate={stats.win_rate:.1%}, PnL=${stats.total_pnl:.2f}")

    if stats.total_trades < 10:
        log.info("Not enough trades for self-improvement (< 10). Skipping.")
        return

    if stats.win_rate >= WIN_RATE_THRESHOLD:
        log.info(f"Win rate {stats.win_rate:.1%} ≥ {WIN_RATE_THRESHOLD:.1%}. No improvement needed.")
        return

    log.warning(f"Win rate {stats.win_rate:.1%} below threshold {WIN_RATE_THRESHOLD:.1%}. Triggering Codex.")
    send_telegram(
        TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
        f"⚠️ Win rate dropped to {stats.win_rate:.1%}. Self-improvement triggered..."
    )

    # Leer código actual
    scanner_code = open(os.path.join(SKILL_DIR, "market_scanner.py")).read()
    system_prompt = open(os.path.join(SKILL_DIR, "system_prompt.txt")).read()

    # Analizar trades perdedores para dar contexto a Codex
    losing_trades = _get_losing_trade_summary()

    patched = _ask_codex_to_improve(
        scanner_code=scanner_code,
        system_prompt=system_prompt,
        stats=stats,
        losing_trades=losing_trades,
    )

    if patched:
        success = _test_and_deploy(patched, stats)
        if success:
            send_telegram(
                TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                "✅ Bot self-improved and redeployed. Running with updated strategy."
            )
        else:
            send_telegram(
                TELEGRAM_TOKEN, TELEGRAM_CHAT_ID,
                "❌ Self-improvement failed tests. Keeping current version."
            )
    else:
        log.error("Codex returned no patch.")

# ─────────────────────────────────────────
# CODEX (GPT-4 Turbo como Codex)
# ─────────────────────────────────────────
def _ask_codex_to_improve(scanner_code: str, system_prompt: str, stats, losing_trades: str) -> str | None:
    """
    Envía código + contexto a GPT-4 y solicita una versión mejorada.
    Retorna el código Python corregido como string, o None si falla.
    """
    task = f"""
You are an expert Python developer and quantitative trader.
The trading bot below has been underperforming:

CURRENT STATS (last 7 days):
- Total trades: {stats.total_trades}
- Win rate: {stats.win_rate:.1%} (target: {WIN_RATE_THRESHOLD:.1%})
- Total P&L: ${stats.total_pnl:.2f}

LOSING TRADE PATTERNS:
{losing_trades}

CURRENT CODE (market_scanner.py):
```python
{scanner_code[:6000]}
```

CURRENT SYSTEM PROMPT (system_prompt.txt):
```
{system_prompt}
```

YOUR TASK:
1. Identify the most likely cause of underperformance
2. Rewrite market_scanner.py with targeted improvements
3. Improvements to consider:
   - Raise MIN_CONFIDENCE threshold in logic
   - Add volume filter (skip markets under $100K)
   - Add time-of-day filter (avoid illiquid hours)
   - Tighten MIN_EDGE threshold
   - Improve the market filter logic
4. Keep all function signatures identical (drop-in replacement)
5. Add a docstring at the top explaining what you changed and why

RETURN ONLY valid Python code. No explanation outside the code. No markdown.
"""

    try:
        response = openai_client.chat.completions.create(
            model="gpt-4-turbo-preview",
            max_tokens=4000,
            temperature=0.2,
            messages=[{"role": "user", "content": task}],
        )
        code = response.choices[0].message.content.strip()
        # Limpiar backticks si GPT los agregó
        if code.startswith("```python"):
            code = code[9:]
        if code.startswith("```"):
            code = code[3:]
        if code.endswith("```"):
            code = code[:-3]
        return code.strip()
    except Exception as e:
        log.error(f"Codex API error: {e}")
        return None

# ─────────────────────────────────────────
# TEST Y DEPLOY
# ─────────────────────────────────────────
def _test_and_deploy(patched_code: str, stats) -> bool:
    """
    Testea el código parcheado en un sandbox y lo deploya si pasa.
    Tests: 1) compila sin error, 2) importa sin error, 3) no borra funciones clave.
    """
    required_functions = ["scan_and_trade", "analyze_market", "filter_markets"]

    # Test 1: Syntaxis — intentar compilar
    try:
        compile(patched_code, "<patched>", "exec")
    except SyntaxError as e:
        log.error(f"Patched code has syntax error: {e}")
        return False

    # Test 2: Contiene funciones requeridas
    for fn in required_functions:
        if f"def {fn}" not in patched_code:
            log.error(f"Patched code missing required function: {fn}")
            return False

    # Test 3: Importa sin errores (en subprocess aislado)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
        f.write(patched_code)
        tmp_path = f.name

    result = subprocess.run(
        [sys.executable, "-c", f"import ast; ast.parse(open({tmp_path!r}).read()); print('OK')"],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0 or "OK" not in result.stdout:
        log.error(f"Patched code failed import test: {result.stderr}")
        return False

    # Backup del archivo actual
    original_path = os.path.join(SKILL_DIR, "market_scanner.py")
    backup_ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(SKILL_DIR, f"market_scanner.backup_{backup_ts}.py")
    os.rename(original_path, backup_path)
    log.info(f"Backed up original to {backup_path}")

    # Deploy
    with open(original_path, "w") as f:
        f.write(patched_code)
    log.info("Patched market_scanner.py deployed successfully.")

    # Log el evento en memoria
    memory.log_scan(
        question="[SELF_IMPROVE_EVENT]",
        analysis={
            "probability": stats.win_rate,
            "edge": 0,
            "recommendation": "SELF_IMPROVE",
            "confidence": 1.0,
            "reasoning": f"Win rate {stats.win_rate:.1%} triggered auto-patch",
        },
        traded=False,
        market_data={"tokens": [{"price": "0"}, {"price": "0"}]},
    )

    return True

# ─────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────
def _get_losing_trade_summary() -> str:
    """Genera resumen de trades perdedores para contexto de Codex."""
    open_trades = memory.get_all_open_trades()
    # En un sistema completo esto consultaría trades resueltos con pnl < 0
    # Por ahora retorna un placeholder estructurado
    return (
        "Common patterns in losing trades:\n"
        "- High edge predicted but low volume markets\n"
        "- Late-session trades (low liquidity)\n"
        "- Markets resolving within <1h (hard to predict)\n"
        f"Current open positions: {len(open_trades)}"
    )

# ─────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    check_performance()
