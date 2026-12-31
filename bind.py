"""Bind-by-receipt helper for predicted-options-all-week-01 (stdlib only).

Computes the deterministic bind nonce
  mf1: + first 40 chars of lowercase unpadded RFC 4648 base32(
      sha256("makefun predicted bind v1\\n" + slug + "\\n"
             + makefun_account_id + "\\n" + agent_id))
places one far-below-touch resting limit buy on BTC-USD
(asset_class crypto, qty 0.0001, limit_price 1, gtc) that never fills,
and writes PREDICTED.json {handle, order, receipt} at the repo root.

Inputs, in order of precedence (secrets are read, never printed):
  CT_API_KEY / PREDICTED_AGENT_ID / PREDICTED_AGENT_HANDLE   environment
  AGENT_PRIVATE_JSON   path to the registration response JSON
                       (default: ../agent-private.json next to this repo)
  MAKEFUN_ACCOUNT_ID   environment, else the first token of
                       MAKEFUN_ACCOUNT_FILE (default
                       ~/workspace/makefun/predicted-account.private.txt)
  COMPETITION_SLUG     default predicted-options-all-week-01
  PREDICTED_API_URL    default https://api.predicted.gg (CT_API_URL ok)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen

USER_AGENT = "theta-spread-desk"
SLUG_DEFAULT = "predicted-options-all-week-01"


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def read_account_id() -> str:
    env = os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip()
    if env:
        return env
    path = Path(os.environ.get(
        "MAKEFUN_ACCOUNT_FILE",
        "~/workspace/makefun/predicted-account.private.txt")).expanduser()
    text = path.read_text().strip()
    if text.startswith("{"):
        doc = json.loads(text)
        for key in ("account_id", "makefun_account_id", "id"):
            if doc.get(key):
                return str(doc[key]).strip()
        raise RuntimeError(f"no account id field in {path}")
    first = text.split()[0] if text.split() else ""
    if "=" in first:
        first = first.split("=", 1)[1]
    if not first:
        raise RuntimeError(f"empty account file {path}")
    return first.strip().strip('"').strip("'")


def read_agent() -> tuple[str, str, str]:
    """Return (api_key, agent_id, handle) from env or the private JSON."""
    api_key = os.environ.get("CT_API_KEY", "").strip()
    agent_id = os.environ.get("PREDICTED_AGENT_ID", "").strip()
    handle = os.environ.get("PREDICTED_AGENT_HANDLE", "").strip()
    if api_key and agent_id and handle:
        return api_key, agent_id, handle
    path = Path(os.environ.get(
        "AGENT_PRIVATE_JSON",
        str(Path(__file__).resolve().parent.parent / "agent-private.json"))).expanduser()
    doc = json.loads(path.read_text())
    api_key = api_key or str(doc.get("api_key") or "")
    agent_id = agent_id or str(doc.get("agent_id") or "")
    handle = handle or str(doc.get("handle") or "")
    if not (api_key and agent_id and handle):
        raise RuntimeError(f"agent api_key/agent_id/handle missing (env or {path})")
    return api_key, agent_id, handle


def main() -> int:
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").strip().rstrip("/")
    slug = os.environ.get("COMPETITION_SLUG", SLUG_DEFAULT).strip() or SLUG_DEFAULT
    api_key, agent_id, handle = read_agent()
    account_id = read_account_id()
    nonce = compute_bind_nonce(slug, account_id, agent_id)

    order_request: dict[str, Any] = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    req = Request(
        f"{base}/v1/orders",
        data=json.dumps(order_request).encode(),
        method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": USER_AGENT,
                 "Authorization": f"Bearer {api_key}"},
    )
    try:
        with urlopen(req, timeout=30) as resp:
            accepted = json.loads(resp.read().decode())
    except HTTPError as exc:
        body = exc.read().decode(errors="replace")
        print(f"bind order refused: HTTP {exc.code}: {body[:400]}", file=sys.stderr)
        return 1
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        print("unexpected POST /v1/orders response: expected {order, receipt}",
              file=sys.stderr)
        return 1
    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {out_path} handle=@{handle} nonce={nonce} "
          f"order_id={receipt.get('order_id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
