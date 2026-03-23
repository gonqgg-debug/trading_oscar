#!/usr/bin/env python3
"""
Oscar autoresearch loop: one Claude-proposed tweak to weather_scanner numeric defaults,
run backtest harness, log outcome. Git commit/revert when repo available.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKET_SCANNER_DIR = ROOT / "skills" / "market_scanner"
WEATHER_PY = MARKET_SCANNER_DIR / "weather_scanner.py"
PROGRAM_MD = ROOT / "oscar_program.md"
RESULTS_TSV = ROOT / "results.tsv"


def _parse_brier(stdout: str) -> float | None:
    for line in stdout.splitlines():
        if line.startswith("brier_score:"):
            try:
                return float(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    return None


def run_backtest_min(min_trades: int = 1) -> tuple[float | None, str]:
    proc = subprocess.run(
        [sys.executable, str(MARKET_SCANNER_DIR / "backtest.py"), "--min-trades", str(min_trades)],
        cwd=str(MARKET_SCANNER_DIR),
        capture_output=True,
        text=True,
    )
    out = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        return None, out
    return _parse_brier(proc.stdout), out


def append_results(row: dict) -> None:
    header = [
        "timestamp",
        "hypothesis",
        "file_changed",
        "param_changed",
        "old_value",
        "new_value",
        "old_brier",
        "new_brier",
        "decision",
    ]
    write_header = not RESULTS_TSV.exists()
    with open(RESULTS_TSV, "a", newline="") as f:
        import csv

        w = csv.DictWriter(f, fieldnames=header, delimiter="\t", extrasaction="ignore")
        if write_header:
            w.writeheader()
        w.writerow(row)


def propose_change(claude, current_brier: float | None, weather_src: str) -> dict | None:
    prog = PROGRAM_MD.read_text() if PROGRAM_MD.exists() else "Optimize weather typical_error_f and MIN_EDGE defaults."
    prompt = {
        "instructions": prog[:12000],
        "current_avg_brier": current_brier,
        "task": (
            "Return ONE JSON object only with keys: hypothesis (str), "
            'param (typical_error_f or MIN_EDGE_DEFAULT), old_value (str), new_value (str). '
            "typical_error_f is the float in analyze_weather_with_claude payload (default 3.5). "
            "MIN_EDGE_DEFAULT is the float in weather_scanner MIN_EDGE env fallback (default 0.04). "
            "Pick one change most likely to improve calibration."
        ),
    }
    resp = claude.messages.create(
        model=os.environ.get("AUTORESEARCH_MODEL", "claude-sonnet-4-20250514"),
        max_tokens=400,
        system="You output only valid JSON.",
        messages=[{"role": "user", "content": json.dumps(prompt)}],
    )
    raw = resp.content[0].text.strip()
    raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    raw = re.sub(r",\s*([}\]])", r"\1", raw)
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def apply_change(change: dict) -> bool:
    text = WEATHER_PY.read_text()
    param = change.get("param")
    old_v = str(change.get("old_value", ""))
    new_v = str(change.get("new_value", ""))
    if param == "typical_error_f":
        if old_v not in text:
            old_v = "3.5"
        text2 = text.replace(f'"typical_error_f": {old_v}', f'"typical_error_f": {new_v}', 1)
        if text2 == text:
            text2 = re.sub(
                r'"typical_error_f":\s*([0-9.]+)',
                f'"typical_error_f": {new_v}',
                text,
                count=1,
            )
        WEATHER_PY.write_text(text2)
        return text2 != text
    if param == "MIN_EDGE_DEFAULT":
        text2 = re.sub(
            r'float\(os\.environ\.get\("MIN_EDGE",\s*"[^"]*"\)\)',
            f'float(os.environ.get("MIN_EDGE", "{new_v}"))',
            text,
            count=1,
        )
        WEATHER_PY.write_text(text2)
        return text2 != text
    return False


def git_cmd(args: list[str]) -> int:
    return subprocess.run(["git", "-C", str(ROOT)] + args, capture_output=True).returncode


def run_overnight(n_experiments: int = 5) -> None:
    from anthropic import Anthropic

    sys.path.insert(0, str(MARKET_SCANNER_DIR))
    from runtime_config import load_runtime_config

    if not load_runtime_config().get("autoresearch_enabled", True):
        print("autoresearch disabled in runtime_config.json — exiting", file=sys.stderr)
        return

    claude = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    before, _ = run_backtest_min(min_trades=1)
    weather_src = WEATHER_PY.read_text()

    for i in range(n_experiments):
        ch = propose_change(claude, before, weather_src)
        if not ch:
            continue
        old_brier = before
        snapshot = WEATHER_PY.read_text()
        ok = apply_change(ch)
        if not ok:
            append_results(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "hypothesis": ch.get("hypothesis", ""),
                    "file_changed": "weather_scanner.py",
                    "param_changed": str(ch.get("param")),
                    "old_value": str(ch.get("old_value")),
                    "new_value": str(ch.get("new_value")),
                    "old_brier": old_brier,
                    "new_brier": "",
                    "decision": "APPLY_FAILED",
                }
            )
            continue

        after, log_tail = run_backtest_min(min_trades=1)
        decision = "KEPT"
        if after is None or (old_brier is not None and after >= old_brier):
            decision = "REVERTED"
            WEATHER_PY.write_text(snapshot)
            if git_cmd(["rev-parse", "--is-inside-work-tree"]) == 0:
                git_cmd(["checkout", "--", str(WEATHER_PY.relative_to(ROOT))])

        if decision == "KEPT" and git_cmd(["rev-parse", "--is-inside-work-tree"]) == 0:
            git_cmd(["add", str(WEATHER_PY.relative_to(ROOT))])
            git_cmd(["commit", "-m", f"autoresearch: {ch.get('hypothesis', '')[:60]}"])

        sys.path.insert(0, str(MARKET_SCANNER_DIR))
        from memory import TradeMemory

        try:
            mem = TradeMemory()
            mem.log_autoresearch_experiment(
                hypothesis=str(ch.get("hypothesis", "")),
                file_changed="weather_scanner.py",
                param_changed=str(ch.get("param")),
                old_value=str(ch.get("old_value")),
                new_value=str(ch.get("new_value")),
                old_brier=old_brier,
                new_brier=after,
                decision=decision,
            )
        except Exception:
            pass

        append_results(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "hypothesis": ch.get("hypothesis", ""),
                "file_changed": "weather_scanner.py",
                "param_changed": str(ch.get("param")),
                "old_value": str(ch.get("old_value")),
                "new_value": str(ch.get("new_value")),
                "old_brier": old_brier,
                "new_brier": after,
                "decision": decision,
            }
        )
        before = after
        weather_src = WEATHER_PY.read_text()


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    run_overnight(n_experiments=n)
