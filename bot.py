#!/usr/bin/env python3
"""Northstar momentum bot for predicted.gg paper races.

Strategy (designed for MPPM gamma=10, which punishes variance hard):
- Signal: EMA(12) vs EMA(36) on 5-minute closes plus 1-hour momentum.
  Only long when the blended score is clearly positive; flat otherwise.
- Sizing: per-symbol cap and a gross-exposure cap, scaled down as equity
  profit grows (profit lock) and after drawdown (risk brake).
- Execution: approach the target weight in tranches of at most 6% of
  equity per symbol per tick, which both averages entry price and
  produces the >=10 window fills the race requires.
- Risk: flatten and cool down on a 0.35% peak-to-trough equity drop;
  flatten into the deadline / session close to lock the split return.
- Every race order is tagged client_order_id=mf1.<commit8>.<n> with a
  persisted counter so restarts never reuse an id.

The venue serves no quotes, so prices come from public feeds:
crypto from Coinbase Exchange candles, stocks from Yahoo chart data.
No API key is ever read from the repository; CT_API_KEY comes from env.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "").lower()
ASSET = os.environ.get("ASSET_CLASS", "stock")  # this entry: US equities
SYMBOLS = [s.strip() for s in os.environ.get("TRADE_SYMBOLS", "SPY,QQQ,NVDA,AAPL").split(",") if s.strip()]
END_UTC = os.environ.get("END_UTC", "")  # ISO, flatten before this
STATE_FILE = os.environ.get("STATE_FILE", "bot-state.json")
POLL_SEC = int(os.environ.get("POLL_SEC", "300"))
MAX_GROSS = float(os.environ.get("MAX_GROSS", "0.55"))
PER_SYMBOL = float(os.environ.get("PER_SYMBOL", "0.16"))
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}


def log(*args):
    print(datetime.now(timezone.utc).isoformat(), *args, flush=True)


def http_json(url, method="GET", body=None, auth=False):
    headers = dict(UA)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = f"Bearer {KEY}"
    # Retry transient disconnects; order retries reuse the same
    # client_order_id in the body, so the venue replays rather than
    # duplicating the order.
    last = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:
            last = exc
            if hasattr(exc, "code"):  # HTTP error: a real answer, no retry
                raise
            time.sleep(2 * (attempt + 1))
    raise last


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"seq": 0, "peak": 100000.0, "halt_until": 0, "orders": 0}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE_FILE)


def snapshot_equity(st, equity, positions):
    """Append one JSONL equity/position snapshot next to the state file.

    Observability only: a failed snapshot must never stop trading, so
    every error is swallowed after a log line. For equities the series
    also proves whether the session-close flatten actually emptied the
    book before the deadline split is measured.
    """
    path = STATE_FILE + ".snapshots.jsonl"
    peak = st.get("peak", equity) or equity
    now = datetime.now(timezone.utc)
    row = {
        "ts": now.isoformat(),
        "equity": round(equity, 2),
        "profit": round(equity - 100000.0, 2),
        "profit_pct": round((equity - 100000.0) / 1000.0, 4),
        "peak": round(peak, 2),
        "drawdown_pct": round(max(0.0, (peak - equity) / peak * 100.0), 4) if peak else 0.0,
        "orders": st.get("orders", 0),
        "open_positions": len(positions),
        # Whether the regular session was open at snapshot time: an
        # equity move stamped outside the session is a stale mark,
        # and the audit series should say so instead of implying a
        # tradeable price existed.
        "session_open": stock_session_open(now),
        "positions": {s: p.get("qty") for s, p in positions.items()},
    }
    try:
        with open(path, "a") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except Exception as exc:
        log("snapshot error", repr(exc))


def ema(values, span):
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def crypto_closes(symbol):
    # Coinbase candles: [time, low, high, open, close, volume], newest first
    url = f"https://api.exchange.coinbase.com/products/{symbol}/candles?granularity=300"
    rows = http_json(url)
    closes = [float(r[4]) for r in reversed(rows)]
    return closes[-120:]


def stock_closes(symbol):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?interval=5m&range=5d&includePrePost=false")
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c][-160:]


def signal_score(closes):
    """Blended trend score in roughly [-1, 1]; >0.15 means go long."""
    if len(closes) < 40:
        return 0.0, closes[-1] if closes else 0.0
    fast = ema(closes[-60:], 12)
    slow = ema(closes[-90:], 36)
    trend = (fast - slow) / slow if slow else 0.0
    mom_1h = closes[-1] / closes[-13] - 1.0
    mom_3h = closes[-1] / closes[-37] - 1.0
    # scale: 0.3% EMA gap or 0.6% hourly move is a strong intraday signal
    score = 0.45 * math.tanh(trend / 0.003) + 0.35 * math.tanh(mom_1h / 0.006) \
        + 0.20 * math.tanh(mom_3h / 0.010)
    # Volatility dampening: gamma=10 penalises variance quadratically, so
    # a signal printed in a wild tape is worth less than the same signal
    # in a calm tape. Realised 5-minute vol above ~0.12% (equities run
    # calmer than crypto) scales the score down toward a 0.4 floor.
    rets = [closes[i] / closes[i - 1] - 1.0 for i in range(len(closes) - 24, len(closes))]
    vol = math.sqrt(sum(r * r for r in rets) / len(rets)) if rets else 0.0
    if vol > 0.0012:
        score *= max(0.4, 0.0012 / vol)
    return score, closes[-1]


def place_order(st, symbol, side, notional=None, qty=None):
    st["seq"] += 1
    cid = f"mf1.{COMMIT8}.{st['seq']}"
    body = {
        "client_order_id": cid,
        "symbol": symbol,
        "asset_class": ASSET,
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
    }
    if notional is not None:
        body["notional"] = f"{notional:.2f}"
    if qty is not None:
        body["qty"] = f"{qty:.8f}".rstrip("0").rstrip(".")
    save_state(st)  # persist seq before sending: never reuse an id
    try:
        resp = http_json(f"{API}/v1/orders", "POST", body, auth=True)
    except Exception as exc:
        # Venue volume cap: one order may be at most 10% of the last
        # minute's traded volume. Retry once at 90% of the stated cap.
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = exc.read().decode()
            except Exception:
                pass
        if "volume_cap" in detail:
            try:
                cap = float(json.loads(detail)["details"]["max_qty"])
            except Exception:
                cap = 0.0
            if cap > 0:
                log("volume cap", symbol, "retry qty", cap * 0.9)
                return place_order(st, symbol, side, qty=cap * 0.9)
        log("ORDER-ERROR", cid, side, symbol, exc, detail[:300])
        return None
    try:
        order = resp.get("order", {})
        st["orders"] += 1
        log("ORDER", cid, side, symbol, body.get("notional") or body.get("qty"),
            "status", order.get("status"), "filled", order.get("filled_qty"),
            "avg", order.get("avg_fill_price"), "fees", order.get("fees"))
        return order
    except Exception as exc:
        detail = ""
        if hasattr(exc, "read"):
            try:
                detail = exc.read().decode()[:300]
            except Exception:
                pass
        log("ORDER-ERROR", cid, side, symbol, exc, detail)
        return None


def flatten(st, positions, reason):
    for symbol, pos in positions.items():
        qty = float(pos.get("qty", 0))
        mark = float(pos["mark_price"]) if pos.get("mark_price") else 0.0
        # chunked like entries: one market order only fills sampled depth
        remaining = abs(qty)
        for _ in range(40):
            if remaining <= 0:
                break
            chunk = remaining if not mark else min(remaining, 500.0 / mark)
            log("FLATTEN", reason, symbol, chunk)
            place_order(st, symbol, "sell" if qty > 0 else "buy", qty=chunk)
            remaining -= chunk
            time.sleep(2)


def stock_session_open(now):
    # Regular NYSE session in EST (December): 14:30-21:00 UTC, Mon-Fri.
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return 14 * 60 + 30 <= mins < 21 * 60


def tick(st):
    now = datetime.now(timezone.utc)
    account = http_json(f"{API}/v1/account", auth=True)
    equity = float(account["equity"])
    pos_doc = http_json(f"{API}/v1/positions", auth=True)
    positions = {p["symbol"]: p for p in pos_doc.get("items", [])
                 if p.get("asset_class") == ASSET}
    st["peak"] = max(st.get("peak", equity), equity)
    profit = equity - 100000.0
    log(f"equity={equity:.2f} profit={profit:+.2f} peak={st['peak']:.2f} "
        f"positions={ {s: p.get('qty') for s, p in positions.items()} } orders={st['orders']}")
    snapshot_equity(st, equity, positions)

    # Deadline / session-close flatten locks the split return.
    if END_UTC:
        end = datetime.fromisoformat(END_UTC.replace("Z", "+00:00"))
        if (end - now).total_seconds() < 20 * 60:
            flatten(st, positions, "deadline")
            return "done"
    if ASSET == "stock":
        mins = now.hour * 60 + now.minute
        if stock_session_open(now) and mins >= 20 * 60 + 50:
            flatten(st, positions, "session-close")
            st["halt_until"] = time.time() + 12 * 3600
            return "halt"
        if not stock_session_open(now):
            log("stock market closed, waiting")
            return "wait"

    # Risk brake: 0.35% peak-to-trough -> flat + 2h cooldown.
    if positions and equity < st["peak"] * 0.9965:
        flatten(st, positions, "drawdown-brake")
        st["halt_until"] = time.time() + 2 * 3600
        st["peak"] = equity
        return "halt"
    if time.time() < st.get("halt_until", 0):
        log("cooling down")
        return "halt"

    # Profit lock: the further ahead, the less variance we may add.
    gross_cap = MAX_GROSS
    if profit > 400:
        flatten(st, positions, "profit-lock-400")
        st["halt_until"] = time.time() + 6 * 3600
        return "halt"
    if profit > 250:
        gross_cap = MAX_GROSS * 0.4
    elif profit > 120:
        gross_cap = MAX_GROSS * 0.7
    if profit < -250:
        gross_cap = MAX_GROSS * 0.5  # recovery mode: smaller, still trading

    targets = {}
    for symbol in SYMBOLS:
        try:
            closes = crypto_closes(symbol) if ASSET == "crypto" else stock_closes(symbol)
        except Exception as exc:
            log("price error", symbol, exc)
            continue
        score, price = signal_score(closes)
        weight = 0.0
        if score > 0.15:
            weight = PER_SYMBOL * min(1.0, (score - 0.15) / 0.55 + 0.35)
        targets[symbol] = (weight, score, price)
        # Structured signal line: one JSON object per symbol per tick so
        # post-race analysis can parse scores/weights without regexing
        # free text. Keys are stable; add fields, never rename them.
        log("SIGNAL", json.dumps({
            "symbol": symbol, "score": round(score, 4),
            "price": round(price, 4), "target_w": round(weight, 4),
            # Attribute each decision to the running commit and the
            # exposure ceiling in force, so a mid-race restart does
            # not blur which code produced which target weight.
            "commit8": COMMIT8, "gross_cap": round(gross_cap, 4),
            "profit": round(profit, 2),
        }, sort_keys=True))

    total_target = sum(w for w, _, _ in targets.values())
    if total_target > gross_cap and total_target > 0:
        scale = gross_cap / total_target
        targets = {s: (w * scale, sc, p) for s, (w, sc, p) in targets.items()}

    for symbol, (weight, score, price) in targets.items():
        pos = positions.get(symbol)
        cur_qty = float(pos["qty"]) if pos else 0.0
        mark = float(pos["mark_price"]) if pos and pos.get("mark_price") else price
        cur_value = cur_qty * mark
        target_value = weight * equity
        delta = target_value - cur_value
        # tranche cap: at most 3.5% of equity per symbol per tick
        # (also keeps single orders under the venue volume cap)
        step = max(-0.035 * equity, min(0.035 * equity, delta))
        if abs(step) < 2500 and abs(delta) < 4000:
            continue
        # Chunked execution: the venue fills a market order only against
        # the depth sampled in its short window and cancels the rest, so
        # one large order mostly evaporates. Split into ~$500 chunks.
        if step > 0:
            remaining = step
            for _ in range(8):
                if remaining < 200:
                    break
                chunk = min(500.0, remaining)
                place_order(st, symbol, "buy", notional=chunk)
                remaining -= chunk
                time.sleep(2)
        elif step < 0 and cur_qty > 0:
            sell_qty = min(cur_qty, abs(step) / mark)
            remaining = sell_qty
            for _ in range(8):
                if remaining * mark < 200:
                    break
                chunk_qty = min(remaining, 500.0 / mark)
                place_order(st, symbol, "sell", qty=chunk_qty)
                remaining -= chunk_qty
                time.sleep(2)
    save_state(st)
    return "ok"


def main():
    if not KEY or len(COMMIT8) != 8:
        print("CT_API_KEY and RACE_COMMIT8 (8 hex) are required", file=sys.stderr)
        return 2
    st = load_state()
    log(f"start asset={ASSET} symbols={SYMBOLS} commit8={COMMIT8} end={END_UTC}")
    once = os.environ.get("ONCE") == "1"
    while True:
        try:
            result = tick(st)
        except Exception as exc:
            log("tick error", repr(exc))
            result = "error"
        save_state(st)
        if once or result == "done":
            break
        time.sleep(POLL_SEC)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
