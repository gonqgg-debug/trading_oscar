"""
win_rate_check.py

Checks the bot's 7-day win rate from the TradeMemory DB.
If it drops below 55%, triggers a Codex improvement session and notifies via Telegram.
Also callable manually: python3 win_rate_check.py

Called by market_scanner.py at the end of each scan, and by the "improve bot" command handler.
"""

import os
import sys
import subprocess
import logging
from datetime import datetime, timezone

from memory import TradeMemory
from helpers import send_telegram

log = logging.getLogger("win_rate_check")

WIN_RATE_THRESHOLD = float(os.environ.get("WIN_RATE_THRESHOLD", "0.55"))
MIN_TRADES_FOR_CHECK = int(os.environ.get("MIN_TRADES_FOR_CHECK", "10"))
TELEGRAM_TOKEN  = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
OPENAI_API_KEY  = os.environ.get("OPENAI_API_KEY", "")
REPO_PATH       = os.environ.get("REPO_PATH", "/root/polymarket_bot")
FLAG_FILE       = os.path.join(REPO_PATH, ".codex_running")


def is_codex_already_running() -> bool:
    """Prevent spawning multiple Codex sessions simultaneously."""
    return os.path.exists(FLAG_FILE)


def _build_failure_analysis() -> str:
    """
    Query the DB for recent losing trades and patterns to give Codex
    a targeted, data-driven brief instead of a generic one.
    """
    try:
        import sqlite3
        db = os.environ.get("MEMORY_DB_PATH", "/data/openclaw_memory.db")
        conn = sqlite3.connect(db)

        # Losing trades in last 7 days
        losers = conn.execute("""
            SELECT question, side, entry_price, pnl_usd, outcome
            FROM trades WHERE resolved=1 AND pnl_usd < 0
            AND ts >= date('now', '-7 days')
            ORDER BY pnl_usd ASC LIMIT 5
        """).fetchall()

        # Average edge/confidence on trades that lost
        loss_patterns = conn.execute("""
            SELECT AVG(s.edge), AVG(s.confidence), s.recommendation
            FROM scans s
            JOIN trades t ON s.question = t.question
            WHERE t.resolved=1 AND t.pnl_usd < 0
            AND t.ts >= date('now', '-7 days')
            GROUP BY s.recommendation
        """).fetchall()

        # Markets with most losses
        worst_markets = conn.execute("""
            SELECT question, COUNT(*) as losses, SUM(pnl_usd) as total_pnl
            FROM trades WHERE resolved=1 AND pnl_usd < 0
            AND ts >= date('now', '-7 days')
            GROUP BY question ORDER BY total_pnl ASC LIMIT 3
        """).fetchall()

        conn.close()

        lines = ["## Failure Analysis (last 7 days)\n"]

        if losers:
            lines.append("### Worst trades:")
            for q, side, price, pnl, outcome in losers:
                lines.append(f"  - {side} '{q[:50]}' @ {price:.2f} → {outcome} | P&L: ${pnl:.2f}")

        if loss_patterns:
            lines.append("\n### Avg edge/confidence on losing trades:")
            for avg_edge, avg_conf, rec in loss_patterns:
                lines.append(f"  - {rec}: avg_edge={avg_edge:.2f}, avg_conf={avg_conf:.2f}")
            lines.append("  → Consider raising confidence threshold if avg_conf on losses is high.")

        if worst_markets:
            lines.append("\n### Most consistently wrong markets:")
            for q, count, pnl in worst_markets:
                lines.append(f"  - '{q[:50]}' ({count} losses, ${pnl:.2f} total)")
            lines.append("  → Consider adding a per-market loss limit or excluding these.")

        if not any([losers, loss_patterns, worst_markets]):
            lines.append("No resolved losing trades yet — focus on improving signal quality and market selection.")

        return "\n".join(lines)
    except Exception as e:
        return f"(Could not generate failure analysis: {e})"


def run_codex_improvement(reason: str, stats) -> None:
    """
    Spawns Codex in the background to improve the bot.
    Builds a targeted, data-driven prompt from actual failure patterns.
    Writes a flag file to prevent duplicate runs.
    """
    if is_codex_already_running():
        log.info("Codex already running — skipping duplicate trigger.")
        return

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    failure_analysis = _build_failure_analysis()

    prompt = f"""You are improving a Polymarket trading bot.

Repository: {REPO_PATH}
Triggered at: {ts}
Reason: {reason}

## Current performance (last 7 days)
- Total trades: {stats.total_trades}
- Win rate: {stats.win_rate:.1%} (target: >{WIN_RATE_THRESHOLD:.0%})
- Total P&L: ${stats.total_pnl:.2f}
- Avg P&L per trade: ${stats.avg_pnl:.2f}

{failure_analysis}

## Key files
- skills/market_scanner/market_scanner.py  — main loop, filters, trade logic
- skills/market_scanner/system_prompt.txt   — Claude's trading instructions (tune this first)
- skills/market_scanner/helpers.py          — price feeds, news
- skills/market_scanner/memory.py           — DB schema + queries

## Your task
Based on the failure analysis above, implement 2-3 targeted improvements. Examples:
- If avg confidence on losing trades is high (>0.75): raise MIN_CONFIDENCE in .env or tighten the system prompt
- If same markets keep losing: add a per-market exclusion list or per-market loss limit
- If edge estimates are consistently wrong: improve the system prompt's probability calibration instructions
- If volume is low on losing trades: add a minimum volume filter (e.g. >$50K 24h volume)

Rules:
1. Prefer surgical edits over rewrites
2. Don't break the DB schema or cron contract
3. Test: `cd {REPO_PATH} && source venv/bin/activate && python3 -c "from skills.market_scanner.market_scanner import scan_and_trade; print('OK')"`
4. Commit with a clear message: what you changed and why, referencing the failure data

When completely finished, run:
openclaw system event --text "Codex improvement complete: {reason}" --mode now
"""

    open(FLAG_FILE, "w").write(ts)

    cmd = [
        "bash", "-c",
        f"OPENAI_API_KEY={OPENAI_API_KEY} codex exec --full-auto {repr(prompt)}; rm -f {FLAG_FILE}"
    ]

    log.info(f"Spawning Codex improvement session. Reason: {reason}")
    subprocess.Popen(
        cmd,
        cwd=REPO_PATH,
        stdout=open(os.path.join(REPO_PATH, "logs/codex.log"), "a"),
        stderr=subprocess.STDOUT,
    )

    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        send_telegram(
            TELEGRAM_TOKEN,
            TELEGRAM_CHAT_ID,
            f"🤖 <b>Codex improvement triggered</b>\n"
            f"Reason: {reason}\n"
            f"Win rate: {stats.win_rate:.1%} | Trades: {stats.total_trades}\n"
            f"P&L 7d: ${stats.total_pnl:.2f}\n"
            f"Watching logs/codex.log for progress.",
        )


def check_and_maybe_improve(force: bool = False, reason: str = "") -> dict:
    """
    Main entry point. Returns a dict with stats and whether Codex was triggered.
    
    Args:
        force: Skip threshold check and always trigger Codex (for manual "improve bot" command)
        reason: Custom reason string (used when force=True)
    """
    memory = TradeMemory()
    stats = memory.get_stats(days=7)

    result = {
        "total_trades": stats.total_trades,
        "win_rate": stats.win_rate,
        "total_pnl": stats.total_pnl,
        "codex_triggered": False,
        "reason": None,
    }

    if force:
        trigger_reason = reason or "Manual improvement request"
        run_codex_improvement(trigger_reason, stats)
        result["codex_triggered"] = True
        result["reason"] = trigger_reason
        return result

    # Not enough trades yet — skip automated check
    if stats.total_trades < MIN_TRADES_FOR_CHECK:
        log.info(f"Only {stats.total_trades} resolved trades — need {MIN_TRADES_FOR_CHECK} for win rate check.")
        return result

    # Auto-trigger if below threshold
    if stats.win_rate < WIN_RATE_THRESHOLD:
        trigger_reason = (
            f"Win rate {stats.win_rate:.1%} dropped below threshold {WIN_RATE_THRESHOLD:.0%} "
            f"({stats.total_trades} trades, P&L ${stats.total_pnl:.2f})"
        )
        log.warning(trigger_reason)
        run_codex_improvement(trigger_reason, stats)
        result["codex_triggered"] = True
        result["reason"] = trigger_reason

    return result


if __name__ == "__main__":
    import argparse
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # Load .env if running standalone
    env_path = os.path.join(REPO_PATH, ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    os.environ.setdefault(k.strip(), v.strip())

    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Force Codex run regardless of win rate")
    parser.add_argument("--reason", default="", help="Custom reason for forced run")
    args = parser.parse_args()

    result = check_and_maybe_improve(force=args.force, reason=args.reason)
    print(f"Win rate (7d): {result['win_rate']:.1%} | Trades: {result['total_trades']} | P&L: ${result['total_pnl']:.2f}")
    if result["codex_triggered"]:
        print(f"✅ Codex triggered: {result['reason']}")
    else:
        print("✅ No action needed.")
