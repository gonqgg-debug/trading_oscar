"""
memory.py
Capa de persistencia para OpenClaw.
Guarda todos los scans, trades, P&L en SQLite local.
Claude recibe contexto histórico en cada análisis.
"""

import json
import math
import sqlite3
import os
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

DB_PATH = os.environ.get("MEMORY_DB_PATH", "/data/openclaw_memory.db")


class TradeMemory:
    def __init__(self, db_path: str = DB_PATH):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_schema()

    def _migrate_trades_columns(self):
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(trades)").fetchall()}
        migrations = [
            ("exit_price", "ALTER TABLE trades ADD COLUMN exit_price REAL"),
            ("log_return", "ALTER TABLE trades ADD COLUMN log_return REAL"),
            ("strategy", "ALTER TABLE trades ADD COLUMN strategy TEXT DEFAULT ''"),
            ("claude_prob", "ALTER TABLE trades ADD COLUMN claude_prob REAL"),
            ("market_prob_at_entry", "ALTER TABLE trades ADD COLUMN market_prob_at_entry REAL"),
            ("resolved_outcome", "ALTER TABLE trades ADD COLUMN resolved_outcome INTEGER"),
            ("brier_score", "ALTER TABLE trades ADD COLUMN brier_score REAL"),
            ("std_used", "ALTER TABLE trades ADD COLUMN std_used REAL"),
            ("bucket_type", "ALTER TABLE trades ADD COLUMN bucket_type TEXT"),
            ("city", "ALTER TABLE trades ADD COLUMN city TEXT"),
            ("weather_meta", "ALTER TABLE trades ADD COLUMN weather_meta TEXT"),
            ("fill_status", "ALTER TABLE trades ADD COLUMN fill_status TEXT"),
            ("fee_usd", "ALTER TABLE trades ADD COLUMN fee_usd REAL"),
            ("resolved_at", "ALTER TABLE trades ADD COLUMN resolved_at TEXT"),
        ]
        for name, ddl in migrations:
            if name not in cols:
                self.conn.execute(ddl)
        self.conn.commit()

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

            CREATE TABLE IF NOT EXISTS scan_decisions (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                scan_ts      TEXT NOT NULL,
                strategy     TEXT NOT NULL,
                market_id    TEXT,
                question     TEXT,
                decision     TEXT NOT NULL,
                reason       TEXT,
                edge         REAL,
                model_prob   REAL,
                market_prob  REAL,
                bet_size     REAL,
                meta         TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_sd_scan_ts ON scan_decisions(scan_ts);
            CREATE INDEX IF NOT EXISTS idx_sd_strategy ON scan_decisions(strategy);
        """)
        self.conn.commit()
        self._migrate_trades_columns()

        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS autoresearch_log (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                ts          TEXT NOT NULL,
                hypothesis  TEXT,
                file_changed TEXT,
                param_changed TEXT,
                old_value   TEXT,
                new_value   TEXT,
                old_brier   REAL,
                new_brier   REAL,
                decision    TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_autoresearch_ts ON autoresearch_log(ts);
        """)
        self.conn.commit()

    # ─── SCAN DECISION AUDIT LOG ───────────────────────

    def log_decision(
        self,
        *,
        scan_ts: str,
        strategy: str,
        decision: str,
        reason: str = "",
        question: str = "",
        market_id: str | None = None,
        edge: float | None = None,
        model_prob: float | None = None,
        market_prob: float | None = None,
        bet_size: float | None = None,
        meta: str | dict | None = None,
    ) -> None:
        """Append one row to scan_decisions (full audit trail per scan run)."""
        meta_s: str | None
        if meta is None:
            meta_s = None
        elif isinstance(meta, dict):
            meta_s = json.dumps(meta, default=str)[:4000]
        else:
            meta_s = str(meta)[:4000]
        self.conn.execute(
            """INSERT INTO scan_decisions
               (scan_ts, strategy, market_id, question, decision, reason, edge, model_prob, market_prob, bet_size, meta)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                scan_ts,
                strategy,
                market_id or "",
                (question or "")[:2000],
                decision,
                (reason or "")[:2000],
                edge,
                model_prob,
                market_prob,
                bet_size,
                meta_s,
            ),
        )
        self.conn.commit()

    def get_recent_decisions(
        self, *, limit_scans: int = 5, max_rows_per_scan: int = 2000
    ) -> list[dict[str, Any]]:
        """Last N distinct scan_ts groups, each with ordered decision rows."""
        rows_ts = self.conn.execute(
            "SELECT DISTINCT scan_ts FROM scan_decisions ORDER BY scan_ts DESC LIMIT ?",
            (limit_scans,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for (st,) in rows_ts:
            dec_rows = self.conn.execute(
                """SELECT id, strategy, market_id, question, decision, reason, edge, model_prob, market_prob, bet_size, meta
                   FROM scan_decisions WHERE scan_ts=? ORDER BY id ASC LIMIT ?""",
                (st, max_rows_per_scan),
            ).fetchall()
            out.append(
                {
                    "scan_ts": st,
                    "decisions": [
                        {
                            "id": r[0],
                            "strategy": r[1],
                            "market_id": r[2] or "",
                            "question": r[3] or "",
                            "decision": r[4],
                            "reason": r[5] or "",
                            "edge": r[6],
                            "model_prob": r[7],
                            "market_prob": r[8],
                            "bet_size": r[9],
                            "meta": r[10],
                        }
                        for r in dec_rows
                    ],
                }
            )
        return out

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

    def log_trade(
        self,
        question: str,
        side: str,
        entry_price: float,
        size_usd: float,
        order_id: str,
        paper: bool = False,
        condition_id: str = "",
        strategy: str = "",
        claude_prob: float | None = None,
        market_prob_at_entry: float | None = None,
        std_used: float | None = None,
        bucket_type: str | None = None,
        city: str | None = None,
        weather_meta: str | None = None,
        fill_status: str | None = None,
        fee_usd: float | None = None,
    ):
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO trades
               (ts, question, side, entry_price, size_usd, order_id, paper, condition_id,
                strategy, claude_prob, market_prob_at_entry, std_used, bucket_type, city, weather_meta,
                fill_status, fee_usd)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ts,
                question,
                side,
                entry_price,
                size_usd,
                order_id,
                int(paper),
                condition_id or "",
                strategy or "",
                claude_prob,
                market_prob_at_entry,
                std_used,
                bucket_type,
                city,
                weather_meta,
                fill_status,
                fee_usd,
            ),
        )
        self.conn.commit()

    def update_trade_entry_after_partial_fill(
        self,
        order_id: str,
        size_usd: float,
        fill_status: str | None = None,
        fee_usd: float | None = None,
    ) -> None:
        """Adjust notional after a partial BUY fill."""
        sets = ["size_usd=?"]
        args: list = [size_usd]
        if fill_status is not None:
            sets.append("fill_status=?")
            args.append(fill_status)
        if fee_usd is not None:
            sets.append("fee_usd=?")
            args.append(fee_usd)
        args.append(order_id)
        self.conn.execute(
            f"UPDATE trades SET {', '.join(sets)} WHERE order_id=? AND resolved=0",
            tuple(args),
        )
        self.conn.commit()

    def update_weather_meta(self, order_id: str, weather_meta: str) -> None:
        self.conn.execute(
            "UPDATE trades SET weather_meta=? WHERE order_id=? AND resolved=0",
            (weather_meta, order_id),
        )
        self.conn.commit()

    def resolve_trade(
        self,
        order_id: str,
        outcome: str,
        pnl_usd: float,
        exit_price: float | None = None,
        resolved_outcome: int | None = None,
    ):
        """Mark trade resolved. Optionally set binary YES=1/NO=0 for Brier."""
        log_ret = None
        if exit_price is not None:
            row = self.conn.execute(
                "SELECT entry_price FROM trades WHERE order_id=?", (order_id,)
            ).fetchone()
            if row and row[0] and row[0] > 0 and exit_price > 0:
                log_ret = math.log(exit_price / float(row[0]))

        row = self.conn.execute(
            "SELECT claude_prob FROM trades WHERE order_id=?", (order_id,)
        ).fetchone()
        claude_p = row[0] if row and row[0] is not None else None

        brier = None
        if resolved_outcome is not None and claude_p is not None:
            y = float(resolved_outcome)
            brier = (float(claude_p) - y) ** 2

        resolved_at = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """UPDATE trades SET resolved=1, outcome=?, pnl_usd=?, exit_price=?, log_return=?,
               resolved_outcome=COALESCE(?, resolved_outcome), brier_score=COALESCE(?, brier_score),
               resolved_at=?
               WHERE order_id=?""",
            (outcome, pnl_usd, exit_price, log_ret, resolved_outcome, brier, resolved_at, order_id),
        )
        self.conn.commit()

    def log_autoresearch_experiment(
        self,
        hypothesis: str,
        file_changed: str,
        param_changed: str,
        old_value: str,
        new_value: str,
        old_brier: float | None,
        new_brier: float | None,
        decision: str,
    ):
        ts = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO autoresearch_log
               (ts, hypothesis, file_changed, param_changed, old_value, new_value, old_brier, new_brier, decision)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                ts,
                hypothesis,
                file_changed,
                param_changed,
                old_value,
                new_value,
                old_brier,
                new_brier,
                decision,
            ),
        )
        self.conn.commit()

    # ─── QUERIES ───────────────────────────────────────

    def get_pnl_24h(self) -> float:
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) FROM trades WHERE resolved=1 AND ts >= ?",
            (since,),
        ).fetchone()
        return round(float(row[0]), 2)

    def get_pnl_since(self, since_dt: datetime) -> float:
        since = since_dt.isoformat() if since_dt.tzinfo else since_dt.replace(tzinfo=timezone.utc).isoformat()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) FROM trades WHERE resolved=1 AND ts >= ?",
            (since,),
        ).fetchone()
        return round(float(row[0] or 0), 2)

    def get_paper_bankroll(self) -> float:
        start = float(os.environ.get("PAPER_BANKROLL", "1000.0"))
        row = self.conn.execute(
            "SELECT COALESCE(SUM(pnl_usd), 0) FROM trades WHERE resolved=1 AND paper=1"
        ).fetchone()
        return round(start + float(row[0] or 0), 2)

    def get_stats(self, days: int = 7) -> "Stats":
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            "SELECT pnl_usd FROM trades WHERE resolved=1 AND ts >= ?", (since,)
        ).fetchall()
        pnls = [r[0] for r in rows if r[0] is not None]
        total = len(pnls)
        winners = sum(1 for p in pnls if p > 0)
        return Stats(
            total_trades=total,
            win_rate=winners / total if total else 0.0,
            total_pnl=sum(pnls),
            avg_pnl=sum(pnls) / total if total else 0.0,
        )

    def get_past_edge(self, question: str) -> str:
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
            """SELECT id, ts, question, side, entry_price, exit_price, size_usd, pnl_usd, outcome,
                      order_id, condition_id, strategy, claude_prob, brier_score, resolved_outcome, city, bucket_type, std_used
               FROM trades WHERE resolved=1 ORDER BY ts DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [
            {
                "id": r[0],
                "ts": r[1],
                "question": r[2],
                "side": r[3],
                "entry_price": r[4],
                "exit_price": r[5],
                "size_usd": r[6],
                "pnl_usd": r[7],
                "outcome": r[8],
                "order_id": r[9],
                "condition_id": r[10],
                "strategy": r[11],
                "claude_prob": r[12],
                "brier_score": r[13],
                "resolved_outcome": r[14],
                "city": r[15],
                "bucket_type": r[16],
                "std_used": r[17],
            }
            for r in rows
        ]

    def last_weather_exit_ts(
        self, condition_id: str, *, paper: bool | None = None
    ) -> datetime | None:
        """Most recent WEATHER_EXIT close for this market (for re-entry cooldown). Uses resolved_at when set."""
        info = self.last_weather_exit_info(condition_id, paper=paper)
        return info[0] if info else None

    def last_weather_exit_info(
        self, condition_id: str, *, paper: bool | None = None
    ) -> tuple[datetime, str] | None:
        """
        (exit_time, outcome) for the most recent weather WEATHER_EXIT on this condition_id.
        exit_time prefers resolved_at (actual close), else legacy ts (entry time — approximate).
        If ``paper`` is set, only exits for that mode (paper vs live) are considered.
        """
        if not condition_id:
            return None
        sql = (
            """SELECT COALESCE(resolved_at, ''), ts, outcome FROM trades WHERE resolved=1 AND condition_id=?
               AND LOWER(COALESCE(strategy,'')) IN ('weather_noaa','weather')
               AND COALESCE(outcome,'') LIKE 'WEATHER_EXIT%'"""
        )
        params: list = [condition_id]
        if paper is not None:
            sql += " AND paper=?"
            params.append(1 if paper else 0)
        sql += " ORDER BY COALESCE(NULLIF(resolved_at, ''), ts) DESC LIMIT 1"
        row = self.conn.execute(sql, tuple(params)).fetchone()
        if not row:
            return None
        ra, ts_ent, outcome = row[0] or "", row[1] or "", row[2] or ""
        raw = str(ra).strip() if ra else str(ts_ent or "")
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt, str(outcome))

    def get_all_open_trades(self) -> list[dict]:
        rows = self.conn.execute(
            """SELECT id, ts, question, side, entry_price, size_usd, order_id, condition_id, strategy, paper,
                      city, weather_meta
               FROM trades WHERE resolved=0"""
        ).fetchall()
        return [
            dict(
                id=r[0],
                ts=r[1],
                question=r[2],
                side=r[3],
                entry_price=r[4],
                size_usd=r[5],
                order_id=r[6],
                condition_id=r[7],
                strategy=r[8] or "",
                paper=bool(r[9]),
                market_id=r[7],
                city=r[10] or "",
                weather_meta=r[11],
            )
            for r in rows
        ]

    def get_calibration_rows(
        self,
        since_iso: str | None = None,
    ) -> list[dict]:
        q = (
            "SELECT brier_score, claude_prob, resolved_outcome, std_used, bucket_type, city, ts, strategy "
            "FROM trades WHERE resolved=1 AND brier_score IS NOT NULL"
        )
        args: tuple = ()
        if since_iso:
            q += " AND ts >= ?"
            args = (since_iso,)
        rows = self.conn.execute(q, args).fetchall()
        return [
            dict(
                brier_score=r[0],
                claude_prob=r[1],
                resolved_outcome=r[2],
                std_used=r[3],
                bucket_type=r[4],
                city=r[5],
                ts=r[6],
                strategy=r[7],
            )
            for r in rows
        ]

    def get_avg_brier(self, days: int | None = None) -> float | None:
        if days is None:
            row = self.conn.execute(
                "SELECT AVG(brier_score), COUNT(*) FROM trades WHERE resolved=1 AND brier_score IS NOT NULL"
            ).fetchone()
        else:
            since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            row = self.conn.execute(
                "SELECT AVG(brier_score), COUNT(*) FROM trades WHERE resolved=1 AND brier_score IS NOT NULL AND ts >= ?",
                (since,),
            ).fetchone()
        if not row or row[1] == 0:
            return None
        return float(row[0])

    # ─── REPORTS ───────────────────────────────────────

    def get_budget_state(
        self, bankroll: float, max_open: int, max_daily: float, *, paper: bool = True
    ) -> dict:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        p = 1 if paper else 0
        open_count = self.conn.execute(
            "SELECT COUNT(*) FROM trades WHERE paper=? AND resolved=0", (p,)
        ).fetchone()[0]
        spent_today = self.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) FROM trades WHERE paper=? AND ts >= ?",
            (p, today),
        ).fetchone()[0]
        total_exposure = self.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) FROM trades WHERE paper=? AND resolved=0", (p,)
        ).fetchone()[0]
        reserve_pct = float(os.environ.get("RESERVE_PCT", "0.30"))
        deploy_cap = bankroll * max(0.0, 1.0 - reserve_pct)
        remaining = deploy_cap - float(total_exposure)
        return {
            "open_positions": open_count,
            "spent_today": round(float(spent_today), 2),
            "bankroll_remaining": round(max(remaining, 0.0), 2),
            "at_position_limit": open_count >= max_open,
            "at_daily_limit": float(spent_today) >= max_daily,
            "bankroll_exhausted": remaining < 10.0,
            "deploy_cap_usd": round(deploy_cap, 2),
        }

    def get_realized_pnl_since_midnight_utc(self, *, paper_only: bool | None = None) -> float:
        """Sum pnl_usd for resolved trades since UTC midnight. paper_only=None means all rows."""
        since = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        if paper_only is True:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1 AND ts >= ? AND paper=1",
                (since,),
            ).fetchone()
        elif paper_only is False:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1 AND ts >= ? AND paper=0",
                (since,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1 AND ts >= ?",
                (since,),
            ).fetchone()
        return float(row[0] or 0)

    def count_live_filled_trades(self) -> int:
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM trades WHERE paper=0 AND fill_status IS NOT NULL"
            ).fetchone()[0]
        )

    def get_paper_trades(self, days: int = 7) -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        rows = self.conn.execute(
            """SELECT ts, question, side, entry_price, size_usd, resolved, outcome, pnl_usd
               FROM trades WHERE paper=1 AND ts >= ? ORDER BY ts DESC""",
            (since,),
        ).fetchall()
        return [
            dict(
                ts=r[0],
                question=r[1],
                side=r[2],
                entry_price=r[3],
                size_usd=r[4],
                resolved=bool(r[5]),
                outcome=r[6],
                pnl_usd=r[7],
            )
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
        self.win_rate = win_rate
        self.total_pnl = total_pnl
        self.avg_pnl = avg_pnl
