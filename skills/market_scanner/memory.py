"""
memory.py
Capa de persistencia para OpenClaw.
Guarda todos los scans, trades, P&L en SQLite local.
Claude recibe contexto histórico en cada análisis.
"""

import json
import sqlite3
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path

DB_PATH = os.environ.get("MEMORY_DB_PATH", "/data/openclaw_memory.db")

class TradeMemory:
    def __init__(self, db_path: str = DB_PATH):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_schema()

    def _init_schema(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS scans (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                question    TEXT NOT NULL,
                yes_price   REAL,
                probability REAL,
                edge        REAL,
                confidence  REAL,
                recommendation TEXT,
                reasoning   TEXT,
                traded      INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS trades (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                question    TEXT NOT NULL,
                side        TEXT,
                entry_price REAL,
                size_usd    REAL,
                order_id    TEXT,
                paper       INTEGER DEFAULT 0,
                condition_id TEXT DEFAULT '',
                resolved    INTEGER DEFAULT 0,
                outcome     TEXT,
                pnl_usd     REAL,
                exit_price  REAL,
                log_return  REAL
            );

            CREATE INDEX IF NOT EXISTS idx_scans_question ON scans(question);
            CREATE INDEX IF NOT EXISTS idx_trades_ts ON trades(ts);
        """)
        self.conn.commit()

        # Lightweight migrations
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "exit_price" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN exit_price REAL")
        if "log_return" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN log_return REAL")

    # ─── LOGGING ───────────────────────────────────────

    def log_scan(self, question: str, analysis: dict, traded: bool, market_data: dict):
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO scans
               (ts, question, yes_price, probability, edge, confidence, recommendation, reasoning, traded)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ts,
                question,
                float(market_data["tokens"][0]["price"]),
                analysis.get("probability"),
                analysis.get("edge"),
                analysis.get("confidence"),
                analysis.get("recommendation"),
                analysis.get("reasoning", "")[:500],
                int(traded),
            ),
        )
        self.conn.commit()

        # Lightweight migrations
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "exit_price" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN exit_price REAL")
        if "log_return" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN log_return REAL")

    def log_trade(self, question: str, side: str, entry_price: float,
                  size_usd: float, order_id: str, paper: bool = False,
                  condition_id: str = ""):
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO trades
               (ts, question, side, entry_price, size_usd, order_id, paper, condition_id)
               VALUES (?,?,?,?,?,?,?,?)""",
            (ts, question, side, entry_price, size_usd, order_id, int(paper), condition_id),
        )
        self.conn.commit()

        # Lightweight migrations
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "exit_price" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN exit_price REAL")
        if "log_return" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN log_return REAL")

    def resolve_trade(self, order_id: str, outcome: str, pnl_usd: float, exit_price: float | None = None):
        """Llamar cuando Polymarket resuelve un mercado."""
        # Log return: ln(price_end / price_start)
        log_ret = None
        if exit_price is not None:
            row = self.conn.execute(
                "SELECT entry_price FROM trades WHERE order_id=?", (order_id,)
            ).fetchone()
            if row and row[0] and row[0] > 0 and exit_price > 0:
                import math
                log_ret = math.log(exit_price / float(row[0]))

        self.conn.execute(
            "UPDATE trades SET resolved=1, outcome=?, pnl_usd=?, exit_price=?, log_return=? WHERE order_id=?",
            (outcome, pnl_usd, exit_price, log_ret, order_id),
        )
        self.conn.commit()

        # Lightweight migrations
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "exit_price" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN exit_price REAL")
        if "log_return" not in cols:
            self.conn.execute("ALTER TABLE trades ADD COLUMN log_return REAL")

    # ─── QUERIES ───────────────────────────────────────

    def get_pnl_24h(self) -> float:
        """P&L total de trades resueltos en las últimas 24h."""
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) FROM trades WHERE resolved=1 AND ts >= ?",
            (since,),
        ).fetchone()
        return round(float(row[0]), 2)

    def get_stats(self, days: int = 7) -> "Stats":
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            "SELECT pnl_usd FROM trades WHERE resolved=1 AND ts >= ?", (since,)
        ).fetchall()
        pnls = [r[0] for r in rows if r[0] is not None]
        total   = len(pnls)
        winners = sum(1 for p in pnls if p > 0)
        return Stats(
            total_trades=total,
            win_rate=winners / total if total else 0.0,
            total_pnl=sum(pnls),
            avg_pnl=sum(pnls) / total if total else 0.0,
        )

    def get_past_edge(self, question: str) -> str:
        """
        Devuelve una nota de contexto histórico para pasarle a Claude.
        Busca mercados similares por palabras clave.
        """
        keywords = question.lower().split()[:5]
        like_clause = "%" + "%".join(keywords[:3]) + "%"
        rows = self.conn.execute(
            """SELECT question, edge, recommendation, traded
               FROM scans WHERE LOWER(question) LIKE ?
               ORDER BY ts DESC LIMIT 5""",
            (like_clause,),
        ).fetchall()
        if not rows:
            return "No historical data for similar markets."
        notes = []
        for q, edge, rec, traded in rows:
            notes.append(f"Similar: '{q[:40]}' edge={edge:.2f} rec={rec} traded={traded}")
        return " | ".join(notes)

    def get_closed_trades(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, ts, question, side, entry_price, exit_price, size_usd, pnl_usd, outcome, order_id, condition_id FROM trades WHERE resolved=1 ORDER BY ts DESC LIMIT ?",
            (limit,)
        ).fetchall()
        return [
            {"id": r[0], "ts": r[1], "question": r[2], "side": r[3],
             "entry_price": r[4], "exit_price": r[5], "size_usd": r[6],
             "pnl_usd": r[7], "outcome": r[8], "order_id": r[9], "condition_id": r[10]}
            for r in rows
        ]

    def get_all_open_trades(self) -> list[dict]:
        """Trades no resueltos para monitoreo."""
        rows = self.conn.execute(
            "SELECT id, ts, question, side, entry_price, size_usd, order_id, condition_id FROM trades WHERE resolved=0"
        ).fetchall()
        return [
            dict(id=r[0], ts=r[1], question=r[2], side=r[3],
                 entry_price=r[4], size_usd=r[5], order_id=r[6], condition_id=r[7])
            for r in rows
        ]

    # ─── REPORTS ───────────────────────────────────────

    def get_budget_state(self, bankroll: float, max_open: int, max_daily: float) -> dict:
        """
        Returns current budget state for pre-trade checks.
        - open_positions: unresolved paper trades
        - spent_today: USD deployed in paper trades today
        - bankroll_remaining: bankroll minus total unresolved exposure
        """
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        open_count = self.conn.execute(
            "SELECT COUNT(*) FROM trades WHERE paper=1 AND resolved=0"
        ).fetchone()[0]
        spent_today = self.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) FROM trades WHERE paper=1 AND ts >= ?",
            (today,),
        ).fetchone()[0]
        total_exposure = self.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) FROM trades WHERE paper=1 AND resolved=0"
        ).fetchone()[0]
        return {
            "open_positions": open_count,
            "spent_today": round(float(spent_today), 2),
            "bankroll_remaining": round(bankroll - float(total_exposure), 2),
            "at_position_limit": open_count >= max_open,
            "at_daily_limit": float(spent_today) >= max_daily,
            "bankroll_exhausted": (bankroll - float(total_exposure)) < 10.0,
        }

    def get_paper_trades(self, days: int = 7) -> list[dict]:
        """Returns recent paper trades for review."""
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            """SELECT ts, question, side, entry_price, size_usd, resolved, outcome, pnl_usd
               FROM trades WHERE paper=1 AND ts >= ? ORDER BY ts DESC""",
            (since,),
        ).fetchall()
        return [
            dict(ts=r[0], question=r[1], side=r[2], entry_price=r[3],
                 size_usd=r[4], resolved=bool(r[5]), outcome=r[6], pnl_usd=r[7])
            for r in rows
        ]

    def weekly_report(self) -> str:
        stats = self.get_stats(days=7)
        return (
            f"📊 Weekly P&L Report\n"
            f"Trades: {stats.total_trades}\n"
            f"Win rate: {stats.win_rate:.1%}\n"
            f"Total P&L: {'+'if stats.total_pnl>=0 else ''}${stats.total_pnl:.2f}\n"
            f"Avg per trade: {'+'if stats.avg_pnl>=0 else ''}${stats.avg_pnl:.2f}"
        )


class Stats:
    def __init__(self, total_trades, win_rate, total_pnl, avg_pnl):
        self.total_trades = total_trades
        self.win_rate     = win_rate
        self.total_pnl    = total_pnl
        self.avg_pnl      = avg_pnl
