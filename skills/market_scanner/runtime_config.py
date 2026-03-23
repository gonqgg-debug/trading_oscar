"""
Runtime trading controls — persisted JSON beside the memory DB.
Scanner, API, and Telegram read/write the same file (no restart for most toggles).
"""

from __future__ import annotations

import json
import logging
import os
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("runtime_config")

_DEFAULT_STRATEGIES = {
    "weather": True,
    "pure_arb": True,
    "latency_arb": True,
    "crypto": None,
    "politics": None,
}

_DEFAULT_WEATHER: dict[str, Any] = {
    "max_slippage": 0.03,
    "min_volume": 10.0,
    "min_hours_to_resolution": 2.0,
    "max_hours_to_resolution": 72.0,
    "max_yes_price": 0.85,
    "min_yes_price": 0.04,
    "stop_loss_pct": 0.24,
    "trail_arm_pct": 0.28,
    "trail_arm_min_points": 0.05,
    "stop_abs_min_points": 0.04,
    "stop_tier_entry_max": 0.10,
    "forecast_shift_buffer_f": 3.5,
    "forecast_shift_only_if_underwater": True,
    "reentry_cooldown_hours": 6.0,
    "use_claude_buckets": False,
    "min_bucket_model_edge": 0.08,
    "low_price_edge_threshold": 0.10,
    "min_bucket_model_edge_low_price": 0.16,
    "min_bucket_model_prob": 0.04,
    "micro_price_threshold": 0.10,
    "micro_price_stake_mult": 0.50,
    "calibration_min_trades": 10,
    "forecast_entry_margin_f": 0.0,
    "reentry_edge_multiplier": 1.5,
    # Time-based take-profit (weather exits). If disabled, use flat_sell_threshold only.
    "time_based_take_profit_enabled": False,
    "flat_sell_threshold": 0.45,
    "tp_hold_to_resolution_below_hours": 24.0,
    "tp_mid_band_hours_hi": 48.0,
    "tp_mid_take_profit_price": 0.85,
    "tp_far_take_profit_price": 0.75,
}

_DEFAULTS: dict[str, Any] = {
    "trading_enabled": True,
    "pause_until": None,
    "manual_stop": False,
    "strategies": deepcopy(_DEFAULT_STRATEGIES),
    "autoresearch_enabled": True,
    "risk": {
        "min_edge": None,
        "kelly_fraction": None,
        "max_single_position_usd": None,
        "paper_bankroll": None,
        "daily_drawdown_limit_pct": None,
    },
    "weather": deepcopy(_DEFAULT_WEATHER),
    "updated_at": None,
    "updated_by": None,
}

_RISK_BOUNDS = {
    "min_edge": (0.01, 0.25),
    "kelly_fraction": (0.05, 0.50),
    "max_single_position_usd": (1.0, 500.0),
    "paper_bankroll": (100.0, 100_000.0),
    "daily_drawdown_limit_pct": (0.05, 0.50),
}


def config_path() -> Path:
    p = os.environ.get("RUNTIME_CONFIG_PATH", "").strip()
    if p:
        return Path(p).resolve()
    db = os.environ.get("MEMORY_DB_PATH", "").strip()
    if db:
        return Path(db).resolve().parent / "runtime_config.json"
    return Path(__file__).resolve().parents[2] / "data" / "runtime_config.json"


def _deep_merge(base: dict, patch: dict) -> dict:
    out = deepcopy(base)
    for k, v in patch.items():
        if k == "strategies" and isinstance(v, dict):
            out["strategies"] = {**(out.get("strategies") or {}), **v}
        elif k == "risk" and isinstance(v, dict):
            nr = {**(out.get("risk") or {})}
            for rk, rv in v.items():
                if rk in _DEFAULTS["risk"]:
                    nr[rk] = rv
            out["risk"] = nr
        elif k == "weather" and isinstance(v, dict):
            w = {**(out.get("weather") or _DEFAULT_WEATHER)}
            for wk, wv in v.items():
                if wk in _DEFAULT_WEATHER:
                    w[wk] = wv
            out["weather"] = w
        elif k == "pause_until" and v is None:
            out["pause_until"] = None
        elif k in ("trading_enabled", "manual_stop", "autoresearch_enabled"):
            out[k] = bool(v)
        elif v is not None:
            out[k] = v
    return out


def load_runtime_config() -> dict[str, Any]:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        cfg = deepcopy(_DEFAULTS)
        cfg["updated_at"] = datetime.now(timezone.utc).isoformat()
        cfg["updated_by"] = "init"
        path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return cfg
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        log.warning("runtime_config corrupt or unreadable (%s), using defaults", e)
        return deepcopy(_DEFAULTS)
    cfg = deepcopy(_DEFAULTS)
    cfg.update({k: v for k, v in raw.items() if k in _DEFAULTS})
    if isinstance(raw.get("strategies"), dict):
        cfg["strategies"] = {**_DEFAULT_STRATEGIES, **raw["strategies"]}
    if isinstance(raw.get("risk"), dict):
        cfg["risk"] = {**_DEFAULTS["risk"], **raw["risk"]}
    if isinstance(raw.get("weather"), dict):
        cfg["weather"] = {**_DEFAULT_WEATHER, **raw["weather"]}
    _expire_timed_pause_if_needed(cfg)
    return cfg


def _expire_timed_pause_if_needed(cfg: dict[str, Any]) -> None:
    if cfg.get("manual_stop"):
        return
    pu = _parse_iso(cfg.get("pause_until"))
    if not pu:
        return
    if pu.tzinfo is None:
        pu = pu.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) >= pu:
        cfg["pause_until"] = None
        try:
            save_runtime_config(cfg, updated_by="auto_expire_pause")
        except (ValueError, OSError):
            pass


def _validate_risk(risk: dict) -> None:
    for key, (lo, hi) in _RISK_BOUNDS.items():
        val = risk.get(key)
        if val is None:
            continue
        try:
            f = float(val)
        except (TypeError, ValueError):
            raise ValueError(f"risk.{key} must be a number") from None
        if not (lo <= f <= hi):
            raise ValueError(f"risk.{key} must be between {lo} and {hi}")


def save_runtime_config(cfg: dict[str, Any], updated_by: str = "api") -> dict[str, Any]:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    out = deepcopy(_DEFAULTS)
    out.update({k: v for k, v in cfg.items() if k in _DEFAULTS})
    if isinstance(cfg.get("strategies"), dict):
        out["strategies"] = {**_DEFAULT_STRATEGIES, **cfg["strategies"]}
    if isinstance(cfg.get("risk"), dict):
        out["risk"] = {**_DEFAULTS["risk"], **cfg["risk"]}
    if isinstance(cfg.get("weather"), dict):
        out["weather"] = {**_DEFAULT_WEATHER, **cfg["weather"]}
    _validate_risk(out["risk"])
    out["updated_at"] = datetime.now(timezone.utc).isoformat()
    out["updated_by"] = updated_by
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=2), encoding="utf-8")
    tmp.replace(path)
    return out


def apply_runtime_patch(patch: dict, updated_by: str = "api") -> dict[str, Any]:
    current = load_runtime_config()
    merged = _deep_merge(current, patch)
    return save_runtime_config(merged, updated_by=updated_by)


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    try:
        s = ts.strip().replace("Z", "+00:00")
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def runtime_pause_active(cfg: dict | None = None) -> bool:
    cfg = cfg or load_runtime_config()
    now = datetime.now(timezone.utc)
    if cfg.get("manual_stop"):
        return True
    pu = _parse_iso(cfg.get("pause_until"))
    if pu and pu.tzinfo is None:
        pu = pu.replace(tzinfo=timezone.utc)
    if pu and now < pu:
        return True
    return False


def new_trades_blocked(
    *,
    trading_paused_env: bool,
    drawdown_halt: bool,
    cfg: dict | None = None,
) -> tuple[bool, list[str]]:
    cfg = cfg or load_runtime_config()
    reasons: list[str] = []
    if trading_paused_env:
        reasons.append("env_trading_paused")
    if not cfg.get("trading_enabled", True):
        reasons.append("trading_disabled")
    if runtime_pause_active(cfg):
        if cfg.get("manual_stop"):
            reasons.append("manual_stop")
        else:
            reasons.append("timed_pause")
    if drawdown_halt:
        reasons.append("drawdown_pause")
    return (len(reasons) > 0, reasons)


def strategy_enabled(name: str, cfg: dict | None = None) -> bool:
    cfg = cfg or load_runtime_config()
    st = cfg.get("strategies") or {}
    v = st.get(name)
    if name == "crypto":
        if v is None:
            return os.environ.get("ENABLE_CRYPTO_SCANNER", "false").lower() == "true"
        return bool(v)
    if name == "politics":
        if v is None:
            return os.environ.get("ENABLE_POLITICS_SCANNER", "false").lower() == "true"
        return bool(v)
    if v is None:
        return _DEFAULT_STRATEGIES.get(name, True)
    return bool(v)


def effective_weather() -> dict[str, float | bool]:
    cfg = load_runtime_config()
    w = {**_DEFAULT_WEATHER, **(cfg.get("weather") or {})}

    def _f(key: str, env_key: str, default: float) -> float:
        if w.get(key) is not None:
            try:
                return float(w[key])
            except (TypeError, ValueError):
                pass
        try:
            return float(os.environ.get(env_key, str(default)))
        except ValueError:
            return default

    use_claude = w.get("use_claude_buckets")
    if isinstance(use_claude, str):
        use_claude = use_claude.lower() in ("1", "true", "yes")
    if use_claude is None:
        use_claude = os.environ.get("WEATHER_USE_CLAUDE", "").lower() in ("1", "true", "yes")

    def _bool_w(key: str, env_key: str, default: bool) -> bool:
        v = w.get(key)
        if isinstance(v, str):
            return v.lower() in ("1", "true", "yes")
        if isinstance(v, bool):
            return v
        if v is not None:
            return bool(v)
        d = "true" if default else "false"
        return os.environ.get(env_key, d).lower() in ("1", "true", "yes")

    return {
        "max_slippage": _f("max_slippage", "WEATHER_MAX_SLIPPAGE", float(_DEFAULT_WEATHER["max_slippage"])),
        "min_volume": _f("min_volume", "WEATHER_MIN_VOLUME", float(_DEFAULT_WEATHER["min_volume"])),
        "min_hours_to_resolution": _f(
            "min_hours_to_resolution", "WEATHER_MIN_HOURS", float(_DEFAULT_WEATHER["min_hours_to_resolution"])
        ),
        "max_hours_to_resolution": _f(
            "max_hours_to_resolution", "WEATHER_MAX_HOURS", float(_DEFAULT_WEATHER["max_hours_to_resolution"])
        ),
        "max_yes_price": _f("max_yes_price", "WEATHER_MAX_YES_PRICE", float(_DEFAULT_WEATHER["max_yes_price"])),
        "min_yes_price": _f("min_yes_price", "WEATHER_MIN_YES_PRICE", float(_DEFAULT_WEATHER["min_yes_price"])),
        "stop_loss_pct": _f("stop_loss_pct", "WEATHER_STOP_LOSS_PCT", float(_DEFAULT_WEATHER["stop_loss_pct"])),
        "trail_arm_pct": _f("trail_arm_pct", "WEATHER_TRAIL_ARM_PCT", float(_DEFAULT_WEATHER["trail_arm_pct"])),
        "trail_arm_min_points": _f(
            "trail_arm_min_points", "WEATHER_TRAIL_ARM_MIN_POINTS", float(_DEFAULT_WEATHER["trail_arm_min_points"])
        ),
        "stop_abs_min_points": _f(
            "stop_abs_min_points", "WEATHER_STOP_ABS_MIN_POINTS", float(_DEFAULT_WEATHER["stop_abs_min_points"])
        ),
        "stop_tier_entry_max": _f(
            "stop_tier_entry_max", "WEATHER_STOP_TIER_ENTRY_MAX", float(_DEFAULT_WEATHER["stop_tier_entry_max"])
        ),
        "forecast_shift_buffer_f": _f(
            "forecast_shift_buffer_f", "WEATHER_FORECAST_SHIFT_F", float(_DEFAULT_WEATHER["forecast_shift_buffer_f"])
        ),
        "forecast_shift_only_if_underwater": _bool_w(
            "forecast_shift_only_if_underwater",
            "WEATHER_FORECAST_SHIFT_ONLY_UNDERWATER",
            bool(_DEFAULT_WEATHER["forecast_shift_only_if_underwater"]),
        ),
        "reentry_cooldown_hours": _f(
            "reentry_cooldown_hours",
            "WEATHER_REENTRY_COOLDOWN_HOURS",
            float(_DEFAULT_WEATHER["reentry_cooldown_hours"]),
        ),
        "min_bucket_model_edge": _f(
            "min_bucket_model_edge", "WEATHER_MIN_BUCKET_EDGE", float(_DEFAULT_WEATHER["min_bucket_model_edge"])
        ),
        "low_price_edge_threshold": _f(
            "low_price_edge_threshold",
            "WEATHER_LOW_PRICE_EDGE_THRESHOLD",
            float(_DEFAULT_WEATHER["low_price_edge_threshold"]),
        ),
        "min_bucket_model_edge_low_price": _f(
            "min_bucket_model_edge_low_price",
            "WEATHER_MIN_BUCKET_EDGE_LOW_PRICE",
            float(_DEFAULT_WEATHER["min_bucket_model_edge_low_price"]),
        ),
        "min_bucket_model_prob": _f(
            "min_bucket_model_prob",
            "WEATHER_MIN_BUCKET_MODEL_PROB",
            float(_DEFAULT_WEATHER["min_bucket_model_prob"]),
        ),
        "micro_price_threshold": _f(
            "micro_price_threshold", "WEATHER_MICRO_PRICE_THRESHOLD", float(_DEFAULT_WEATHER["micro_price_threshold"])
        ),
        "micro_price_stake_mult": _f(
            "micro_price_stake_mult", "WEATHER_MICRO_PRICE_STAKE_MULT", float(_DEFAULT_WEATHER["micro_price_stake_mult"])
        ),
        "calibration_min_trades": int(
            _f("calibration_min_trades", "WEATHER_CALIB_MIN_TRADES", float(_DEFAULT_WEATHER["calibration_min_trades"]))
        ),
        "forecast_entry_margin_f": _f(
            "forecast_entry_margin_f",
            "WEATHER_FORECAST_ENTRY_MARGIN_F",
            float(_DEFAULT_WEATHER["forecast_entry_margin_f"]),
        ),
        "reentry_edge_multiplier": _f(
            "reentry_edge_multiplier",
            "WEATHER_REENTRY_EDGE_MULT",
            float(_DEFAULT_WEATHER["reentry_edge_multiplier"]),
        ),
        "time_based_take_profit_enabled": _bool_w(
            "time_based_take_profit_enabled",
            "WEATHER_TIME_BASED_TP",
            bool(_DEFAULT_WEATHER["time_based_take_profit_enabled"]),
        ),
        "flat_sell_threshold": _f(
            "flat_sell_threshold",
            "WEATHER_FLAT_SELL_THRESHOLD",
            float(_DEFAULT_WEATHER["flat_sell_threshold"]),
        ),
        "tp_hold_to_resolution_below_hours": _f(
            "tp_hold_to_resolution_below_hours",
            "WEATHER_TP_HOLD_BELOW_H",
            float(_DEFAULT_WEATHER["tp_hold_to_resolution_below_hours"]),
        ),
        "tp_mid_band_hours_hi": _f(
            "tp_mid_band_hours_hi",
            "WEATHER_TP_MID_HOURS_HI",
            float(_DEFAULT_WEATHER["tp_mid_band_hours_hi"]),
        ),
        "tp_mid_take_profit_price": _f(
            "tp_mid_take_profit_price",
            "WEATHER_TP_MID_PRICE",
            float(_DEFAULT_WEATHER["tp_mid_take_profit_price"]),
        ),
        "tp_far_take_profit_price": _f(
            "tp_far_take_profit_price",
            "WEATHER_TP_FAR_PRICE",
            float(_DEFAULT_WEATHER["tp_far_take_profit_price"]),
        ),
        "use_claude_buckets": bool(use_claude),
    }


def effective_risk() -> dict[str, float]:
    cfg = load_runtime_config()
    r = cfg.get("risk") or {}
    return {
        "min_edge": float(r["min_edge"]) if r.get("min_edge") is not None else float(os.environ.get("MIN_EDGE", "0.04")),
        "kelly_fraction": float(r["kelly_fraction"]) if r.get("kelly_fraction") is not None else float(os.environ.get("KELLY_FRACTION", "0.25")),
        "max_single_position_usd": float(r["max_single_position_usd"])
        if r.get("max_single_position_usd") is not None
        else float(os.environ.get("MAX_SINGLE_POSITION_USD", "50")),
        "paper_bankroll": float(r["paper_bankroll"])
        if r.get("paper_bankroll") is not None
        else float(os.environ.get("PAPER_BANKROLL", "1000.0")),
        "daily_drawdown_limit_pct": float(r["daily_drawdown_limit_pct"])
        if r.get("daily_drawdown_limit_pct") is not None
        else float(os.environ.get("DAILY_DRAWDOWN_LIMIT_PCT", "0.15")),
    }


def control_status_summary() -> dict[str, Any]:
    cfg = load_runtime_config()
    blocked, reasons = new_trades_blocked(trading_paused_env=False, drawdown_halt=False, cfg=cfg)
    return {
        "trading_enabled": cfg.get("trading_enabled", True),
        "runtime_pause": runtime_pause_active(cfg),
        "manual_stop": cfg.get("manual_stop", False),
        "pause_until": cfg.get("pause_until"),
        "new_trades_would_block_runtime": blocked,
        "block_reasons_runtime": reasons,
        "strategies": cfg.get("strategies"),
        "autoresearch_enabled": cfg.get("autoresearch_enabled", True),
    }


def migrate_legacy_pause_file(legacy_path: str = "/tmp/openclaw_paused") -> None:
    p = Path(legacy_path)
    if not p.is_file():
        return
    try:
        content = p.read_text(encoding="utf-8").strip()
    except OSError:
        return
    cfg = load_runtime_config()
    if content == "manual_stop":
        cfg["manual_stop"] = True
    else:
        try:
            datetime.fromisoformat(content.replace("Z", "+00:00"))
            cfg["pause_until"] = content
        except ValueError:
            cfg["manual_stop"] = True
    save_runtime_config(cfg, updated_by="migrate_telegram_pause")
    try:
        p.unlink()
    except OSError:
        pass


def append_control_audit(entry: dict[str, Any]) -> None:
    try:
        log_path = config_path().parent / "control_audit.log"
        entry = {**entry, "ts": datetime.now(timezone.utc).isoformat()}
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except OSError:
        pass
