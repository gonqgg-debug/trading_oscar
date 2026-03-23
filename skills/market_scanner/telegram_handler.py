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
  /preflight       → Live wallet check (PAPER_TRADING=false)
"""

import json

import os
import logging
from datetime import datetime, timezone, timedelta
from memory import TradeMemory
from helpers import get_btc_spot, get_btc_delta
from runtime_config import (
    apply_runtime_patch,
    load_runtime_config,
    migrate_legacy_pause_file,
    runtime_pause_active,
)

log = logging.getLogger("telegram_handler")


def _status_json_path() -> str:
    p = os.environ.get("STATUS_JSON_PATH", "").strip()
    if p:
        return p
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    return os.path.join(root, "status.json")


def _status_json_extras() -> str:
    """Last-scan block reasons + reconcile warnings from status.json."""
    path = _status_json_path()
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as f:
            sj = json.load(f)
    except Exception:
        return ""
    parts: list[str] = []
    br = (sj.get("control") or {}).get("block_reasons") or []
    if br:
        parts.append("Blocks: " + ", ".join(str(x) for x in br[:6]))
    rw = sj.get("reconcile_warnings") or []
    if rw:
        first = rw[0] if isinstance(rw[0], str) else str(rw[0])
        suf = f" (+{len(rw) - 1} more)" if len(rw) > 1 else ""
        parts.append("Reconcile: " + first[:100] + suf)
    return ("\n" + "\n".join(parts)) if parts else ""


TELEGRAM_TOKEN   = os.environ["TELEGRAM_TOKEN"]
TELEGRAM_CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]

memory = TradeMemory()
migrate_legacy_pause_file()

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

    elif text.startswith("/golive") or text == "go live":
        return _cmd_go_live()

    elif text.startswith("/preflight"):
        return _cmd_preflight()

    else:
        return (
            "Available commands:\n"
            "/status — current P&L and bot state\n"
            "/report — weekly performance report\n"
            "/pause [hours] — pause trading\n"
            "/resume — resume trading\n"
            "/positions — open positions\n"
            "/stop — close all positions\n"
            "/scan — trigger manual scan\n"
            "/golive — live trading checklist (manual .env step)\n"
            "/preflight — live wallet + USDC check (PAPER_TRADING=false)"
        )

# ─────────────────────────────────────────
# COMMAND HANDLERS
# ─────────────────────────────────────────
def _cmd_status() -> str:
    cfg = load_runtime_config()
    paused = runtime_pause_active(cfg) or not cfg.get("trading_enabled", True)
    pnl_24h = memory.get_pnl_24h()
    stats_7d = memory.get_stats(days=7)
    btc = get_btc_spot()
    delta = get_btc_delta()
    ts = datetime.now(timezone.utc).strftime("%H:%M UTC")

    extra = _status_json_extras()
    return (
        f"🤖 Bot Status — {ts}\n"
        f"State: {'⏸ PAUSED' if paused else '▶️ RUNNING'}\n\n"
        f"BTC: ${btc:,.0f} ({'+' if delta >= 0 else ''}{delta:.2f}% 5min)\n\n"
        f"P&L 24h: {'+'if pnl_24h>=0 else ''}${pnl_24h:.2f}\n"
        f"Win rate 7d: {stats_7d.win_rate:.1%} ({stats_7d.total_trades} trades)\n"
        f"P&L 7d: {'+'if stats_7d.total_pnl>=0 else ''}${stats_7d.total_pnl:.2f}"
        f"{extra}"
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
    apply_runtime_patch(
        {"pause_until": resume_at, "manual_stop": False, "trading_enabled": True},
        updated_by="telegram:pause",
    )
    return f"⏸ Trading paused for {hours}h. Resumes at {resume_at[:16]} UTC."

def _cmd_resume() -> str:
    cfg = load_runtime_config()
    if not runtime_pause_active(cfg) and cfg.get("trading_enabled", True):
        return "Bot was not paused."
    apply_runtime_patch(
        {"pause_until": None, "manual_stop": False, "trading_enabled": True},
        updated_by="telegram:resume",
    )
    return "▶️ Trading resumed."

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
    """Pause bot; in live mode cancel all open CLOB orders first."""
    cancel_note = ""
    if os.environ.get("PAPER_TRADING", "false").lower() != "true":
        try:
            from market_scanner import get_poly_client

            poly = get_poly_client()
            poly.cancel_all()
            cancel_note = "\nCLOB cancel_all executed."
        except Exception as e:
            cancel_note = f"\ncancel_all failed: {e}"
    apply_runtime_patch(
        {"manual_stop": True, "pause_until": None, "trading_enabled": True},
        updated_by="telegram:stop",
    )
    positions = memory.get_all_open_trades()
    return (
        f"🛑 Stop signal received.\n"
        f"Bot paused. {len(positions)} open positions — "
        f"close manually on polymarket.com if still holding tokens."
        f"{cancel_note}"
    )

def _cmd_scan_now() -> str:
    """Dispara un scan manual en background."""
    # OpenClaw puede ejecutar esto como subprocess
    import subprocess
    skill_dir = os.path.dirname(__file__)
    subprocess.Popen(
        ["python3", os.path.join(skill_dir, "market_scanner.py")],
        env=os.environ.copy(),
    )
    return "🔍 Manual scan triggered. Results incoming..."


def _cmd_go_live() -> str:
    s = memory.get_stats(days=7)
    realized = memory.conn.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1"
    ).fetchone()[0] or 0
    b = memory.get_avg_brier(days=None)
    brier_ok = b is not None and b <= 0.20
    ar = memory.conn.execute("SELECT COUNT(*) FROM autoresearch_log").fetchone()[0]
    lines = [
        "Go-live checklist (manual steps):",
        f"• 20+ closed trades: {'PASS' if s.total_trades >= 20 else 'FAIL'} ({s.total_trades})",
        f"• Win rate ≥55%: {'PASS' if s.win_rate >= 0.55 else 'FAIL'} ({s.win_rate:.1%})",
        f"• Brier ≤0.20: {'PASS' if brier_ok else 'FAIL'} ({b if b is not None else 'n/a'})",
        f"• P&L positive (all): {'PASS' if float(realized) > 0 else 'FAIL'} (${float(realized):.2f})",
        f"• Autoresearch runs: {'PASS' if ar >= 3 else 'FAIL'} ({ar})",
    ]
    if os.environ.get("PAPER_TRADING", "false").lower() != "true":
        try:
            from market_scanner import get_poly_client
            from live_utils import fetch_collateral_usd, preflight_live

            poly = get_poly_client()
            ok_pf, msg_pf = preflight_live(poly)
            bal = fetch_collateral_usd(poly)
            n_live = memory.count_live_filled_trades()
            sig = int(os.environ.get("POLY_SIGNATURE_TYPE", "2"))
            lines.append(f"• Live preflight: {'PASS' if ok_pf else 'FAIL'} — {msg_pf}")
            lines.append(f"• USDC (collateral): ${bal:.2f} {'PASS' if bal >= 10 else 'FAIL'}")
            lines.append(f"• POLY_SIGNATURE_TYPE={sig} (0=EOA 1=Magic+funder 2=proxy)")
            lines.append(f"• Live DB rows w/ fill_status: {n_live}")
            tid = (os.environ.get("POLY_PREFLIGHT_TOKEN_ID") or "").strip()
            if tid:
                try:
                    fr = str(poly.get_fee_rate_bps(tid))
                except Exception as e:
                    fr = f"err {e}"
            else:
                fr = "skip (set POLY_PREFLIGHT_TOKEN_ID)"
            lines.append(f"• Fee rate probe: {fr}")
        except Exception as e:
            lines.append(f"• Live checks: ERROR {e}")
    lines.append("")
    lines.append("When all PASS: set PAPER_TRADING=false, restart scanner, use /preflight, small size 48h.")
    return "\n".join(lines)


def _cmd_preflight() -> str:
    if os.environ.get("PAPER_TRADING", "false").lower() == "true":
        return "Preflight applies to live mode. Set PAPER_TRADING=false in .env first."
    try:
        from market_scanner import get_poly_client
        from live_utils import preflight_live, fetch_collateral_usd

        poly = get_poly_client()
        ok, msg = preflight_live(poly)
        bal = fetch_collateral_usd(poly)
        addr = ""
        try:
            addr = poly.get_address() or ""
        except Exception:
            pass
        return (
            f"Preflight: {'OK' if ok else 'FAIL'}\n{msg}\n"
            f"Collateral USDC: ${bal:.2f}\nAddress: {addr or 'n/a'}"
        )
    except Exception as e:
        return f"Preflight error: {e}"


# ─────────────────────────────────────────
# UTILS
# ─────────────────────────────────────────
def _is_paused() -> bool:
    cfg = load_runtime_config()
    if not cfg.get("trading_enabled", True):
        return True
    if runtime_pause_active(cfg):
        return True
    return False

def is_paused() -> bool:
    """Expuesto para compatibilidad; usa runtime_config.json."""
    return _is_paused()
