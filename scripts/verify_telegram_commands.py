#!/usr/bin/env python3
"""
Tier 4 — Telegram command reply shapes (offline; no Telegram API calls).

Loads optional repo .env for MEMORY_DB_PATH / TELEGRAM_*.
Run from repo root:
  ./venv/bin/python scripts/verify_telegram_commands.py

Optional:
  SMOKE_RUN_SCAN=1  — include /scan (spawns market_scanner subprocess; use only on staging).
"""
from __future__ import annotations

import os
import sys


def _repo_root() -> str:
    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def main() -> int:
    repo = _repo_root()
    env_path = os.path.join(repo, ".env")
    if os.path.isfile(env_path):
        try:
            from dotenv import load_dotenv

            load_dotenv(env_path)
        except Exception:
            pass

    ms = os.path.join(repo, "skills", "market_scanner")
    if ms not in sys.path:
        sys.path.insert(0, ms)

    os.environ.setdefault("TELEGRAM_TOKEN", "smoke_verify_token")
    os.environ.setdefault("TELEGRAM_CHAT_ID", "0")
    db_default = os.path.join(repo, "data", "openclaw_memory.db")
    os.environ.setdefault("MEMORY_DB_PATH", db_default)

    if not os.path.isfile(os.environ["MEMORY_DB_PATH"]):
        print(
            f"ERROR: MEMORY_DB_PATH not found: {os.environ['MEMORY_DB_PATH']}",
            file=sys.stderr,
        )
        return 1

    from telegram_handler import handle_command

    def check(cmd: str, pred) -> None:
        out = handle_command(cmd)
        if not pred(out):
            raise AssertionError(f"{cmd!r} -> {out[:500]!r}")

    check("/status", lambda s: "Bot Status" in s and "BTC:" in s and "P&L 24h" in s)
    check("/positions", lambda s: "open positions" in s.lower())
    check("/report", lambda s: len(s.strip()) > 20)
    check("/golive", lambda s: "checklist" in s.lower() and "closed trades" in s.lower())
    out_pf = handle_command("/preflight")
    if "preflight" not in out_pf.lower() and "paper" not in out_pf.lower():
        raise AssertionError(f"/preflight -> {out_pf!r}")
    check("nope_cmd_xyz", lambda s: "Available commands" in s)

    out_pause = handle_command("/pause 1")
    if "paused" not in out_pause.lower() or "utc" not in out_pause.lower():
        raise AssertionError(f"/pause 1 -> {out_pause!r}")
    out_resume = handle_command("/resume")
    if "resumed" not in out_resume.lower() and "not paused" not in out_resume.lower():
        raise AssertionError(f"/resume after pause -> {out_resume!r}")

    out_stop = handle_command("/stop")
    if "stop" not in out_stop.lower():
        raise AssertionError(f"/stop -> {out_stop!r}")
    out_unstop = handle_command("/resume")
    if "resumed" not in out_unstop.lower() and "not paused" not in out_unstop.lower():
        raise AssertionError(f"/resume after stop -> {out_unstop!r}")

    if os.environ.get("SMOKE_RUN_SCAN") == "1":
        out_scan = handle_command("/scan")
        if "scan" not in out_scan.lower() or "trigger" not in out_scan.lower():
            raise AssertionError(f"/scan -> {out_scan!r}")

    print("All Tier 4 handle_command checks passed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        raise SystemExit(1)
