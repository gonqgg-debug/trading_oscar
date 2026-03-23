from flask import Flask, jsonify, render_template, request
from flask_cors import CORS
import json, os, secrets, sys
from datetime import datetime, timezone, timedelta

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
except Exception:
    pass

if not os.environ.get("MEMORY_DB_PATH"):
    raise RuntimeError(
        "MEMORY_DB_PATH not set — refusing to start with default /data path"
    )

# Import TradeMemory from the skill directory
sys.path.append(os.path.join(os.path.dirname(__file__), 'skills', 'market_scanner'))
from memory import TradeMemory

app = Flask(__name__, template_folder='templates')
CORS(app)
memory = TradeMemory(os.environ["MEMORY_DB_PATH"])

PAPER_TRADING = os.environ.get('PAPER_TRADING', 'false').lower() == 'true'
PAPER_BANKROLL = float(os.environ.get('PAPER_BANKROLL', '1000.0'))
RESERVE_PCT = float(os.environ.get('RESERVE_PCT', '0.30'))
RESULTS_TSV = os.path.join(os.path.dirname(__file__), 'results.tsv')

@app.route('/')
def index():
    return render_template('index.html')

def _nocache(resp):
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


def _status_json_path() -> str:
    p = os.environ.get("STATUS_JSON_PATH", "").strip()
    if p:
        return p
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "status.json")


def _load_status_json() -> dict:
    try:
        with open(_status_json_path()) as f:
            return json.load(f)
    except Exception:
        return {}


@app.route('/status')
def status():
    try:
        resp = jsonify(_load_status_json())
    except Exception:
        resp = jsonify({"error": "no data yet"})
    return _nocache(resp)


@app.route('/positions')
def positions():
    """Open positions with entry price, current price, unrealized P&L, time open."""
    open_trades = memory.get_all_open_trades()
    now = datetime.now(timezone.utc)

    import requests

    def get_current_price(condition_id: str, side: str):
        try:
            r = requests.get('https://clob.polymarket.com/markets', params={'condition_id': condition_id}, timeout=10)
            r.raise_for_status()
            data = r.json().get('data', [])
            if not data:
                return None
            tokens = data[0].get('tokens', [])
            if len(tokens) < 2:
                return None
            if side == 'BUY_YES':
                return float(tokens[0].get('price') or 0)
            if side == 'BUY_NO':
                return float(tokens[1].get('price') or 0)
            return None
        except Exception:
            return None

    out = []
    for t in open_trades:
        side = (t.get('side') or '').upper()
        entry_price = float(t.get('entry_price') or 0)
        size_usd = float(t.get('size_usd') or 0)
        cid = t.get('condition_id') or ''

        current_price = get_current_price(cid, side) if cid else None

        shares = (size_usd / entry_price) if entry_price > 0 else None
        unrealized_pnl = None
        if current_price is not None and shares is not None:
            current_value = shares * current_price
            unrealized_pnl = current_value - size_usd

        try:
            ts = datetime.fromisoformat((t.get('ts') or '').replace('Z', '+00:00'))
            age_s = max((now - ts).total_seconds(), 0)
        except Exception:
            age_s = None

        out.append({
            **t,
            'current_price': current_price,
            'unrealized_pnl_usd': unrealized_pnl,
            'time_open_s': age_s,
        })

    return _nocache(jsonify(out))


@app.route('/trades')
def trades():
    """Trade history with realized P&L + win/loss."""
    rows = memory.conn.execute(
        """SELECT ts, question, side, entry_price, size_usd, resolved, outcome, pnl_usd
           FROM trades ORDER BY ts DESC LIMIT 200"""
    ).fetchall()
    out = []
    for r in rows:
        pnl = r[7]
        out.append({
            'ts': r[0],
            'question': r[1],
            'side': r[2],
            'entry_price': r[3],
            'size_usd': r[4],
            'resolved': bool(r[5]),
            'outcome': r[6],
            'realized_pnl_usd': pnl,
            'win': (pnl is not None and pnl > 0) if bool(r[5]) else None,
        })
    return _nocache(jsonify(out))


@app.route('/stats')
def stats():
    """Performance stats for dashboard."""
    s7 = memory.get_stats(days=7)

    # Averages from scans
    row = memory.conn.execute(
        """SELECT AVG(edge), AVG(confidence) FROM scans WHERE ts >= datetime('now','-7 day')"""
    ).fetchone()
    avg_edge = float(row[0]) if row and row[0] is not None else 0.0
    avg_conf = float(row[1]) if row and row[1] is not None else 0.0

    # Budget (paper mode only, for now)
    deployed = 0.0
    bankroll = PAPER_BANKROLL if PAPER_TRADING else None
    reserve = (RESERVE_PCT * bankroll) if bankroll is not None else None
    if PAPER_TRADING:
        deployed = float(memory.conn.execute(
            "SELECT COALESCE(SUM(size_usd), 0) FROM trades WHERE paper=1 AND resolved=0"
        ).fetchone()[0])

    # Starting/current capital (paper mode)
    starting = PAPER_BANKROLL if PAPER_TRADING else None
    # Realized PnL over all time
    rowp = memory.conn.execute("SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1").fetchone()
    realized_all = float(rowp[0] or 0)
    current = (starting + realized_all) if starting is not None else None
    ret_pct = (realized_all / starting * 100.0) if (starting is not None and starting > 0) else None

    payload = {
        'window_days': 7,
        'win_rate': s7.win_rate,
        'total_pnl_usd': s7.total_pnl,
        'avg_pnl_usd': s7.avg_pnl,
        'total_resolved_trades': s7.total_trades,
        'avg_edge': avg_edge,
        'avg_confidence': avg_conf,
        'paper_trading': PAPER_TRADING,
        'bankroll_usd': bankroll,
        'starting_capital_usd': starting,
        'current_capital_usd': current,
        'return_pct': ret_pct,
        'realized_pnl_all_time_usd': realized_all,
        'deployed_usd': deployed,
        'reserve_usd': reserve,
        'deploy_cap_usd': (bankroll * max(0.0, 1.0 - RESERVE_PCT)) if bankroll is not None else None,
        'kelly_note': 'Kelly stats require storing per-trade kelly fraction; not yet persisted in DB.'
    }
    return _nocache(jsonify(payload))


def _calibration_payload():
    since7 = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    since30 = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    rows_all = memory.get_calibration_rows()
    rows7 = memory.get_calibration_rows(since_iso=since7)
    rows30 = memory.get_calibration_rows(since_iso=since30)

    def avg_brier(rows):
        if not rows:
            return None
        return sum(r['brier_score'] for r in rows) / len(rows)

    by_city = {}
    by_bucket = {}
    scatter = []
    for r in rows_all:
        c = r.get('city') or 'unknown'
        by_city.setdefault(c, []).append(r['brier_score'])
        b = (r.get('bucket_type') or 'unknown')[:40]
        by_bucket.setdefault(b, []).append(r['brier_score'])
        scatter.append({
            'std_used': r.get('std_used'),
            'brier': r.get('brier_score'),
            'city': r.get('city'),
        })

    curve_bins = {}
    for r in rows_all:
        cp = r.get('claude_prob')
        if cp is None:
            continue
        bin_i = int(min(9, max(0, float(cp) * 10)))
        curve_bins.setdefault(bin_i, {'sum_p': 0.0, 'sum_y': 0.0, 'n': 0})
        curve_bins[bin_i]['sum_p'] += float(cp)
        curve_bins[bin_i]['sum_y'] += float(r.get('resolved_outcome') or 0)
        curve_bins[bin_i]['n'] += 1

    curve = []
    for bi in sorted(curve_bins.keys()):
        cell = curve_bins[bi]
        n = cell['n']
        curve.append({
            'bin': bi,
            'avg_stated_prob': cell['sum_p'] / n,
            'freq_yes': cell['sum_y'] / n,
            'count': n,
        })

    return {
        'count_all': len(rows_all),
        'avg_brier_all': avg_brier(rows_all),
        'avg_brier_7d': avg_brier(rows7),
        'avg_brier_30d': avg_brier(rows30),
        'by_city': {k: sum(v) / len(v) for k, v in by_city.items()},
        'by_bucket': {k: sum(v) / len(v) for k, v in by_bucket.items()},
        'brier_vs_std': scatter,
        'calibration_curve': curve,
    }


@app.route('/calibration')
def calibration():
    return _nocache(jsonify(_calibration_payload()))


@app.route('/preflight')
def preflight():
    s7 = memory.get_stats(days=7)
    brier = memory.get_avg_brier(days=None)
    brier_ok = (brier is not None and brier <= 0.20)
    realized = float(memory.conn.execute(
        "SELECT COALESCE(SUM(pnl_usd),0) FROM trades WHERE resolved=1"
    ).fetchone()[0] or 0)
    ar_count = memory.conn.execute(
        "SELECT COUNT(*) FROM autoresearch_log"
    ).fetchone()[0]
    checks = {
        'closed_trades_20_plus': s7.total_trades >= 20,
        'win_rate_55_plus': s7.win_rate >= 0.55,
        'brier_lte_0_20': brier_ok,
        'pnl_positive': realized > 0,
        'autoresearch_sessions_3_plus': ar_count >= 3,
    }
    checks['all_pass'] = all(checks.values())
    return _nocache(jsonify({
        'checks': checks,
        'stats_7d': {
            'total_trades': s7.total_trades,
            'win_rate': s7.win_rate,
            'total_pnl': s7.total_pnl,
        },
        'brier_avg': brier,
        'realized_pnl_all': realized,
        'autoresearch_experiments': ar_count,
    }))


def _control_token_configured() -> bool:
    return bool(os.environ.get("CONTROL_API_TOKEN", "").strip())


def _control_auth_ok() -> bool:
    expected = os.environ.get("CONTROL_API_TOKEN", "").strip()
    if not expected:
        return False
    auth = request.headers.get("Authorization", "") or ""
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        token = (request.args.get("token") or "").strip()
    if not token or len(token) != len(expected):
        return False
    return secrets.compare_digest(token, expected)


@app.route('/control', methods=['GET', 'POST'])
def control():
    """
    Runtime trading controls.
    If CONTROL_API_TOKEN is set, Bearer/query token is required (safe for public exposure).
    If unset, open access for local / trusted networks only.
    """
    if _control_token_configured() and not _control_auth_ok():
        return _nocache(jsonify({"error": "unauthorized — set Authorization: Bearer <CONTROL_API_TOKEN>"})), 401

    scanner_dir = os.path.join(os.path.dirname(__file__), 'skills', 'market_scanner')
    if scanner_dir not in sys.path:
        sys.path.insert(0, scanner_dir)
    from runtime_config import (
        append_control_audit,
        apply_runtime_patch,
        effective_risk,
        effective_weather,
        load_runtime_config,
    )

    if request.method == 'GET':
        cfg = load_runtime_config()
        tp = os.environ.get("TRADING_PAUSED", "false").lower() == "true"
        return _nocache(jsonify({
            "config": cfg,
            "effective_risk": effective_risk(),
            "effective_weather": effective_weather(),
            "paper_trading": PAPER_TRADING,
            "env_trading_paused": tp,
        }))

    patch = request.get_json(force=True, silent=True)
    if not isinstance(patch, dict):
        return _nocache(jsonify({"error": "JSON object required"})), 400
    before = load_runtime_config()
    try:
        updated = apply_runtime_patch(patch, updated_by="api:control")
    except ValueError as e:
        return _nocache(jsonify({"error": str(e)})), 400
    append_control_audit({"by": "api", "patch": patch, "keys": list(patch.keys())})
    return _nocache(jsonify({
        "ok": True,
        "config": updated,
        "effective_risk": effective_risk(),
        "effective_weather": effective_weather(),
        "previous_updated_at": before.get("updated_at"),
    }))


@app.route('/autoresearch')
def autoresearch_log():
    rows = memory.conn.execute(
        """SELECT ts, hypothesis, file_changed, param_changed, old_value, new_value, old_brier, new_brier, decision
           FROM autoresearch_log ORDER BY id DESC LIMIT 200"""
    ).fetchall()
    return _nocache(jsonify([
        {
            'ts': r[0],
            'hypothesis': r[1],
            'file_changed': r[2],
            'param_changed': r[3],
            'old_value': r[4],
            'new_value': r[5],
            'old_brier': r[6],
            'new_brier': r[7],
            'decision': r[8],
        }
        for r in rows
    ]))


@app.route('/equity_curve')
def equity_curve():
    """Daily cumulative P&L for the equity chart — one point per UTC day."""
    rows = memory.conn.execute(
        """SELECT DATE(COALESCE(resolved_at, ts)) AS d, SUM(pnl_usd)
           FROM trades WHERE resolved=1
           GROUP BY d ORDER BY d"""
    ).fetchall()
    cum = 0.0
    points = []
    for day, pnl in rows:
        cum += float(pnl or 0)
        points.append({"date": day, "cumulative_pnl": round(cum, 2)})
    return _nocache(jsonify(points))


@app.route('/exposure')
def exposure():
    """Current risk/exposure snapshot for the dashboard."""
    MAX_OPEN = int(os.environ.get('MAX_OPEN_POSITIONS', '10'))
    MAX_DEPLOY_PCT = float(os.environ.get('MAX_DEPLOY_PCT', '0.70'))
    bankroll = PAPER_BANKROLL if PAPER_TRADING else None

    p = 1 if PAPER_TRADING else 0
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    open_count = memory.conn.execute(
        "SELECT COUNT(*) FROM trades WHERE paper=? AND resolved=0", (p,)
    ).fetchone()[0]
    total_exposure = float(memory.conn.execute(
        "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=? AND resolved=0", (p,)
    ).fetchone()[0])
    spent_today = float(memory.conn.execute(
        "SELECT COALESCE(SUM(size_usd),0) FROM trades WHERE paper=? AND ts >= ?", (p, today)
    ).fetchone()[0])

    strat_rows = memory.conn.execute(
        """SELECT LOWER(COALESCE(strategy,'')), COALESCE(SUM(size_usd),0), COUNT(*)
           FROM trades WHERE paper=? AND resolved=0 GROUP BY LOWER(COALESCE(strategy,''))""", (p,)
    ).fetchall()
    by_strategy = {r[0] or "unknown": {"exposure": round(float(r[1]), 2), "count": r[2]} for r in strat_rows}

    deploy_cap = (bankroll * MAX_DEPLOY_PCT) if bankroll else 0
    strat_caps = {}
    for k, env in [("weather_noaa", "WEATHER_MAX_EXPOSURE_USD"), ("latency_arb", "LATENCY_ARB_MAX_EXPOSURE_USD"), ("pure_arb", "PURE_ARB_MAX_EXPOSURE_USD")]:
        strat_caps[k] = {"cap": float(os.environ.get(env, "200")), "used": by_strategy.get(k, {}).get("exposure", 0)}

    return _nocache(jsonify({
        "open_count": open_count,
        "max_open": MAX_OPEN,
        "total_exposure": round(total_exposure, 2),
        "deploy_cap": round(deploy_cap, 2),
        "spent_today": round(spent_today, 2),
        "max_daily_spend": round(deploy_cap, 2),
        "by_strategy": by_strategy,
        "strategy_caps": strat_caps,
        "bankroll": bankroll,
        "available": round(max(deploy_cap - total_exposure, 0), 2),
    }))


@app.route('/scan_history')
def scan_history():
    """Grouped scan_decisions rows from the last N scanner runs (audit trail)."""
    try:
        n = int(request.args.get("scans", "8"))
    except ValueError:
        n = 8
    n = max(1, min(n, 50))
    groups = memory.get_recent_decisions(limit_scans=n, max_rows_per_scan=5000)
    for g in groups:
        decs = g.get("decisions") or []
        g["summary"] = {
            "rows": len(decs),
            "signals": sum(1 for d in decs if d.get("decision") == "SIGNAL"),
            "trades": sum(1 for d in decs if d.get("decision") == "TRADE"),
            "skips": sum(1 for d in decs if d.get("decision") == "SKIP"),
        }
    return _nocache(jsonify(groups))


@app.route('/activity')
def activity():
    """Recent trade events (entries + exits) for the activity feed."""
    rows = memory.conn.execute(
        """SELECT id, ts, resolved_at, question, side, entry_price, exit_price, size_usd,
                  pnl_usd, outcome, strategy, resolved, condition_id
           FROM trades ORDER BY id DESC LIMIT 30"""
    ).fetchall()
    events = []
    for r in rows:
        is_resolved = bool(r[11])
        strat = r[10] or "unknown"
        if is_resolved and r[2]:
            events.append({
                "type": "exit", "ts": r[2], "question": (r[3] or "")[:80],
                "strategy": strat, "pnl_usd": r[8], "exit_price": r[6],
                "outcome": (r[9] or "")[:100], "entry_price": r[5], "size_usd": r[7],
            })
        events.append({
            "type": "entry", "ts": r[1], "question": (r[3] or "")[:80],
            "strategy": strat, "side": r[4], "entry_price": r[5],
            "size_usd": r[7], "resolved": is_resolved,
        })
    events.sort(key=lambda e: e.get("ts") or "", reverse=True)
    return _nocache(jsonify(events[:30]))


@app.route('/close_all', methods=['POST'])
def close_all():
    """Emergency: resolve all open paper positions at current entry price (P&L=0). Live: just marks manual_stop."""
    if _control_token_configured() and not _control_auth_ok():
        return _nocache(jsonify({"error": "unauthorized"})), 401

    scanner_dir = os.path.join(os.path.dirname(__file__), 'skills', 'market_scanner')
    if scanner_dir not in sys.path:
        sys.path.insert(0, scanner_dir)
    from runtime_config import apply_runtime_patch

    apply_runtime_patch({"manual_stop": True, "trading_enabled": False}, updated_by="api:close_all")

    closed = []
    if PAPER_TRADING:
        for t in memory.get_all_open_trades():
            oid = t.get("order_id")
            entry = float(t.get("entry_price") or 0)
            if oid:
                memory.resolve_trade(oid, outcome="EMERGENCY_CLOSE", pnl_usd=0.0, exit_price=entry)
                closed.append(oid)

    return _nocache(jsonify({"ok": True, "closed_count": len(closed), "manual_stop": True, "trading_enabled": False}))


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
