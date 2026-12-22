#!/usr/bin/env python3
"""Bind-by-receipt helper: place the far-below-touch resting limit order
carrying the deterministic mf1:<base32> nonce and write PREDICTED.json.

Env: CT_API_KEY, MAKEFUN_ACCOUNT_ID, PREDICTED_AGENT_ID,
PREDICTED_AGENT_HANDLE, COMPETITION_SLUG, BIND_SYMBOL, BIND_ASSET_CLASS.
"""
import base64
import hashlib
import json
import os
import urllib.request

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"}


def nonce(slug, account_id, agent_id):
    preimage = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    return "mf1:" + base64.b32encode(digest).decode().lower().rstrip("=")[:40]


def main():
    slug = os.environ["COMPETITION_SLUG"]
    handle = os.environ["PREDICTED_AGENT_HANDLE"]
    body = {
        "client_order_id": nonce(slug, os.environ["MAKEFUN_ACCOUNT_ID"],
                                 os.environ["PREDICTED_AGENT_ID"]),
        "symbol": os.environ.get("BIND_SYMBOL", "BTC-USD"),
        "asset_class": os.environ.get("BIND_ASSET_CLASS", "crypto"),
        "side": "buy",
        "type": "limit",
        "qty": os.environ.get("BIND_QTY", "0.0001"),
        "limit_price": os.environ.get("BIND_LIMIT_PRICE", "1"),
        "time_in_force": "gtc",
    }
    if body["asset_class"] == "stock":
        body.setdefault("extended_hours", True)
    req = urllib.request.Request(
        f"{API}/v1/orders", data=json.dumps(body).encode(), method="POST",
        headers={**UA, "Content-Type": "application/json",
                 "Authorization": f"Bearer {os.environ['CT_API_KEY']}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        accepted = json.loads(resp.read().decode())
    payload = {"handle": handle, "order": accepted["order"],
               "receipt": accepted["receipt"]}
    out = os.environ.get("PREDICTED_OUT", "PREDICTED.json")
    with open(out, "w") as f:
        json.dump(payload, f, indent=2)
        f.write("\n")
    print("bound", handle, body["client_order_id"], "->", out)


if __name__ == "__main__":
    main()
