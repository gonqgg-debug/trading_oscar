from flask import Flask, jsonify, render_template
from flask_cors import CORS
import json, os, sys
from datetime import datetime, timezone

# Import TradeMemory from the skill directory
sys.path.append(os.path.join(os.path.dirname(__file__), 'skills', 'market_scanner'))
from memory import TradeMemory

app = Flask(__name__, template_folder='templates')
CORS(app)
memory = TradeMemory()

PAPER_TRADING = os.environ.get('PAPER_TRADING', 'false').lower() == 'true'
PAPER_BANKROLL = float(os.environ.get('PAPER_BANKROLL', '1000.0'))

@app.route('/')
def index():
    return render_template('index.html')

def _nocache(resp):
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


def _load_status_json() -> dict:
    try:
        with open('/root/polymarket_bot/status.json') as f:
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
    reserve = (0.3 * bankroll) if bankroll is not None else None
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
        'deploy_cap_usd': (0.7 * bankroll) if bankroll is not None else None,
        'kelly_note': 'Kelly stats require storing per-trade kelly fraction; not yet persisted in DB.'
    }
    return _nocache(jsonify(payload))

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
