"""
telegram_handler.py
Maneja comandos entrantes de Telegram.
OpenClaw routea mensajes del usuario a este módulo.

Comandos disponibles:
  /status          → Estado del bot y P&L actual
  /report          → Reporte semanal completo
  /pause           → Pausar trading por 24h
  /resume          → Reactivar trading
  /positions       → Posiciones abiertas
  /stop            → Cerrar todas las posiciones
  /scan            → Disparar scan manual ahora
"""

import os
import json
import logging
from datetime import datetime, timezone, timedelta
from pathlib import Path

from memory import TradeMemory
from helpers import send_telegram, get_btc_spot, get_btc_delta

log = logging.getLogger("telegram_handler")

TELEGRAM_TOKEN   = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
PAUSE_FILE       = "/tmp/openclaw_paused"

memory = TradeMemory()

def handle_command(text: str) -> str:
    """
    Parsea el comando del usuario y retorna una respuesta.
    OpenClaw llama esto cuando llega un mensaje en Telegram.
    """
    text = text.strip().lower()

    if text.startswith("/status") or text == "status":
        return _cmd_status()

    elif text.startswith("/report") or text == "weekly report":
        return _cmd_report()

    elif text.startswith("/pause"):
        return _cmd_pause(text)

    elif text.startswith("/resume"):
        return _cmd_resume()

    elif text.startswith("/positions"):
        return _cmd_positions()

    elif text.startswith("/stop") or text == "stop all positions":
        return _cmd_stop_all()

    elif text.startswith("/scan") or text == "scan now":
        return _cmd_scan_now()

    else:
        return (
            "Available commands:\n"
            "/status — current P&L and bot state\n"
            "/report — weekly performance report\n"
            "/pause [hours] — pause trading\n"
            "/resume — resume trading\n"
            "/positions — open positions\n"
            "/stop — close all positions\n"
            "/scan — trigger manual scan"
        )

# ─────────────────────────────────────────
# COMMAND HANDLERS
# ─────────────────────────────────────────
def _cmd_status() -> str:
    paused = _is_paused()
    pnl_24h = memory.get_pnl_24h()
    stats_7d = memory.get_stats(days=7)
    btc = get_btc_spot()
    delta = get_btc_delta()
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")

    return (
        f"🤖 Bot Status — {ts}\n"
        f"State: {'⏸ PAUSED' if paused else '▶️ RUNNING'}\n\n"
        f"BTC: ${btc:,.0f} ({'+' if delta >= 0 else ''}{delta:.2f}% 5min)\n\n"
        f"P&L 24h: {'+'if pnl_24h>=0 else ''}${pnl_24h:.2f}\n"
        f"Win rate 7d: {stats_7d.win_rate:.1%} ({stats_7d.total_trades} trades)\n"
        f"P&L 7d: {'+'if stats_7d.total_pnl>=0 else ''}${stats_7d.total_pnl:.2f}"
    )

def _cmd_report() -> str:
    return memory.weekly_report()

def _cmd_pause(text: str) -> str:
    hours = 24
    parts = text.split()
    if len(parts) > 1:
        try:
            hours = int(parts[1])
        except ValueError:
            pass
    resume_at = (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()
    Path(PAUSE_FILE).write_text(resume_at)
    return f"⏸ Trading paused for {hours}h. Resumes at {resume_at[:16]} UTC."

def _cmd_resume() -> str:
    if Path(PAUSE_FILE).exists():
        Path(PAUSE_FILE).unlink()
        return "▶️ Trading resumed."
    return "Bot was not paused."

def _cmd_positions() -> str:
    positions = memory.get_all_open_trades()
    if not positions:
        return "No open positions."
    lines = [f"📋 Open positions ({len(positions)}):"]
    for p in positions:
        lines.append(
            f"• {p['question'][:40]}\n"
            f"  {p['side']} @{p['entry_price']:.2f} · ${p['size_usd']:.0f}"
        )
    return "\n".join(lines)

def _cmd_stop_all() -> str:
    """
    En un sistema completo, esto llamaría poly.cancel_all_orders()
    y cerraría posiciones abiertas. Por ahora pausa el bot y alerta.
    """
    Path(PAUSE_FILE).write_text("manual_stop")
    positions = memory.get_all_open_trades()
    return (
        f"🛑 Stop signal received.\n"
        f"Bot paused. {len(positions)} open positions — "
        f"close manually on polymarket.com or via API."
    )

def _cmd_scan_now() -> str:
    """Dispara un scan manual en background."""
    # OpenClaw puede ejecutar esto como subprocess
    import subprocess
    skill_dir = os.path.dirname(__file__)
    subprocess.Popen(
        ["python", os.path.join(skill_dir, "market_scanner.py")],
        env=os.environ.copy(),
    )
    return "🔍 Manual scan triggered. Results incoming..."

# ─────────────────────────────────────────
# UTILS
# ─────────────────────────────────────────
def _is_paused() -> bool:
    pf = Path(PAUSE_FILE)
    if not pf.exists():
        return False
    content = pf.read_text().strip()
    if content == "manual_stop":
        return True
    try:
        resume_at = datetime.fromisoformat(content)
        if datetime.now(timezone.utc) >= resume_at:
            pf.unlink()  # Auto-resume
            return False
        return True
    except ValueError:
        return False

def is_paused() -> bool:
    """Expuesto para market_scanner.py"""
    return _is_paused()
