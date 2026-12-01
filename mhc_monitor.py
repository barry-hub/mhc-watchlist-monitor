#!/usr/bin/env python3
import csv
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_CHAT_ID = "670151789"
STATE_FILE = "mhc_alert_state.json"
PRICES_FILE = "mhc_latest_prices.json"

YAHOO_MAP = {
    "GOLD": "GC=F",
    "XAUUSD": "GC=F",
    "SILVER": "SI=F",
    "XAGUSD": "SI=F",
    "GOOG": "GOOG",
    "GOOGL": "GOOGL",
    "NVDA": "NVDA",
    "INTC": "INTC",
    "SECZ": "SECZ",
    "NQ": "NQ=F",
    "ES": "ES=F",
    "SPX": "^GSPC",
    "S&P": "^GSPC",
}

FALLBACK_SETUPS = [
    {"asset": "BTC", "label": "BTC", "direction": "Long / Short", "trigger": "54000-55400 A-Zone / 64000-65600 Short / 67000-70000 HTF Short", "stop": "<55000 / >65600", "targets": "66000 / 58000", "status": "Active"},
    {"asset": "HYPE", "label": "HYPE", "direction": "Long", "trigger": "62.50-64.50 4H trend retest", "stop": "61.00", "targets": "77.00", "status": "Active"},
    {"asset": "WLFI", "label": "WLFI", "direction": "Long (7x @ 0.01363)", "trigger": "0.01210 SL watch / 0.02100 TP watch", "stop": "0.01210", "targets": "0.02100", "status": "Open"},
    {"asset": "XPL", "label": "XPL", "direction": "Short (Partials Taken)", "trigger": "0.0490 range-high stop / 0.0400 final TP", "stop": "0.0490", "targets": "0.0400", "status": "Active"},
    {"asset": "JUP", "label": "JUP", "direction": "Short", "trigger": "0.240-0.270 supply retest", "stop": "0.270", "targets": "0.160 / 0.140", "status": "Watching"},
    {"asset": "ZEC", "label": "ZEC", "direction": "Long / Spot", "trigger": "736-795 zone / $750 reclaim", "stop": "680", "targets": "750+", "status": "Watching"},
    {"asset": "GOLD", "label": "GOLD", "direction": "Long / Spot", "trigger": "3380-3510 <$3,500 accumulation", "stop": "Macro break", "targets": "3500+", "status": "Watching"},
]


def send_telegram(text: str) -> bool:
    raw_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    token = re.sub(r"[^A-Za-z0-9:_-]", "", raw_token)
    chat_id = re.sub(r"[^0-9-]", "", os.getenv("TELEGRAM_CHAT_ID", DEFAULT_CHAT_ID))
    if not token:
        print("[ERROR] TELEGRAM_BOT_TOKEN is not set.")
        return False

    try:
        me_url = f"https://api.telegram.org/bot{token}/getMe"
        with urllib.request.urlopen(me_url, timeout=10) as me_resp:
            print("[DEBUG] getMe status:", me_resp.status)
    except urllib.error.HTTPError as exc:
        print(f"[ERROR] getMe HTTP {exc.code}: {exc.read().decode('utf-8', errors='replace')}")
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"[ERROR] Telegram HTTP {exc.code}: {body}")
        return False


def ping_healthcheck() -> None:
    hc_url = os.getenv("HEALTHCHECK_URL", "").strip()
    if hc_url:
        try:
            urllib.request.urlopen(hc_url, timeout=10)
        except Exception as exc:
            print(f"[WARN] Healthcheck ping failed: {exc}")


def load_watchlist() -> list[dict]:
    csv_url = os.getenv("SHEET_CSV_URL", "").strip()
    if not csv_url:
        return FALLBACK_SETUPS
    try:
        with urllib.request.urlopen(csv_url, timeout=15) as resp:
            raw_csv = resp.read().decode("utf-8")
        raw_rows = list(csv.reader(io.StringIO(raw_csv)))

        header_idx = None
        for idx, row in enumerate(raw_rows):
            normalized = [c.strip().lower() for c in row]
            if "asset" in normalized:
                header_idx = idx
                break

        if header_idx is None:
            print("[WARN] Could not find Asset header row in CSV; using fallback setups.")
            return FALLBACK_SETUPS

        headers = [h.strip() for h in raw_rows[header_idx]]
        parsed = []
        for r in raw_rows[header_idx + 1:]:
            if not any(cell.strip() for cell in r):
                continue
            item_map = {headers[i]: (r[i].strip() if i < len(r) else "") for i in range(len(headers)) if headers[i]}
            asset_raw = item_map.get("Asset", "").strip()
            status = item_map.get("Status", "").strip()
            if not asset_raw or status.lower() in {"closed", "cancelled", "invalidated"}:
                continue
            ticker = re.split(r"[\s(/]", asset_raw)[0].upper()
            parsed.append({
                "asset": ticker,
                "label": asset_raw,
                "direction": item_map.get("Direction", ""),
                "trigger": item_map.get("Key Zone / Entry Trigger", ""),
                "stop": item_map.get("Invalidation / Stop Loss", ""),
                "targets": item_map.get("Targets", ""),
                "status": status or "Active",
            })
        return parsed or FALLBACK_SETUPS
    except Exception as exc:
        print(f"[WARN] Could not load SHEET_CSV_URL ({exc}), using fallback setups.")
        return FALLBACK_SETUPS


def _parse_num(raw: str, suffix: str = "") -> float:
    val = float(raw.replace(",", ""))
    if suffix.lower() == "k":
        val *= 1000.0
    return val


def extract_zones(text: str, ref_price: float) -> list[tuple[float, float]]:
    if not text:
        return []
    # Strip date patterns like 11-2026, 2026-11, 12/01/2026
    cleaned = re.sub(r"\b(?:\d{1,2}[-/]\d{4}|\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?)\b", " ", text)
    zones: list[tuple[float, float]] = []
    used: list[tuple[int, int]] = []

    # 1. Range patterns (e.g., 67k-70k, 67-70k, 69.39-69.46)
    for m in re.finditer(r"(?<!\d)\$?(\d[\d,]*(?:\.\d+)?)\s*([kK]?)\s*[-–—]\s*\$?(\d[\d,]*(?:\.\d+)?)\s*([kK]?)(?!\d)", cleaned):
        s1, suf1, s2, suf2 = m.group(1), m.group(2), m.group(3), m.group(4)
        if not suf1 and suf2:
            suf1 = suf2
        v1 = _parse_num(s1, suf1)
        v2 = _parse_num(s2, suf2)
        lo, hi = min(v1, v2), max(v1, v2)
        if lo <= 0 or hi / lo > 2.5:
            continue
        if ref_price > 0 and not (ref_price * 0.25 <= lo <= ref_price * 4.0):
            continue
        zones.append((lo, hi))
        used.append(m.span())

    # 2. Standalone numbers not already part of a range
    for m in re.finditer(r"(?<![A-Za-z0-9.])\$?(\d[\d,]*(?:\.\d+)?)\s*([kK]?)(?![%xXmMbB])", cleaned):
        if any(s[0] <= m.start() and m.end() <= s[1] for s in used):
            continue
        val = _parse_num(m.group(1), m.group(2))
        if val <= 0:
            continue
        if ref_price > 0 and not (ref_price * 0.25 <= val <= ref_price * 4.0):
            continue
        zones.append((val, val))

    return zones


def fetch_hyperliquid_mids() -> dict[str, float]:
    url = "https://api.hyperliquid.xyz/info"
    payload = json.dumps({"type": "allMids"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "MHC-Monitor/1.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = json.loads(resp.read().decode("utf-8"))
    return {str(k).upper(): float(v) for k, v in raw.items()}


def fetch_yahoo_price(symbol: str) -> float | None:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=15m&range=1d"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return float(data["chart"]["result"][0]["meta"]["regularMarketPrice"])
    except Exception:
        return None


def resolve_price(ticker: str, hl_mids: dict[str, float]) -> float | None:
    if ticker in YAHOO_MAP:
        return fetch_yahoo_price(YAHOO_MAP[ticker])
    if ticker in hl_mids:
        return hl_mids[ticker]
    if f"K{ticker}" in hl_mids:
        return hl_mids[f"K{ticker}"] / 1000.0
    return fetch_yahoo_price(ticker)


def main() -> None:
    if os.getenv("TEST_PING") == "1":
        ok = send_telegram(f"MHC Monitor test ping connected to chat {os.getenv('TELEGRAM_CHAT_ID', DEFAULT_CHAT_ID)}.")
        print("Test ping sent:", ok)
        ping_healthcheck()
        return

    mode = os.getenv("MODE", "alert").strip().lower()
    proximity_pct = float(os.getenv("PROXIMITY_PCT", "2.0"))
    cooldown_hours = float(os.getenv("COOLDOWN_HOURS", "4.0"))
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    nl = chr(10)

    hl_mids = fetch_hyperliquid_mids()
    watchlist = load_watchlist()

    state: dict[str, float] = {}
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)

    alerts: list[str] = []
    near_digest_lines: list[str] = []
    snapshot: list[str] = []
    prices_snapshot: list[dict] = []

    for item in watchlist:
        ticker = item["asset"]
        price = resolve_price(ticker, hl_mids)
        if price is None:
            print(f"[INFO] Skipping {ticker}: no price feed matched.")
            continue

        p_fmt = f"${price:,.4f}" if price < 1 else f"${price:,.2f}"
        zones = extract_zones(item["trigger"], price)

        matched_desc = None
        for lo, hi in zones:
            if lo <= price <= hi:
                dist_pct = 0.0
            elif price < lo:
                dist_pct = ((lo - price) / price) * 100.0
            else:
                dist_pct = ((price - hi) / price) * 100.0

            if dist_pct <= proximity_pct:
                z_label = f"{lo:g}-{hi:g}" if lo != hi else f"{lo:g}"
                state_key = f"{ticker}:{z_label}"
                status_txt = "IN ZONE" if dist_pct == 0 else f"{dist_pct:.2f}% away"
                matched_desc = f"{z_label} ({status_txt})"
                line1 = f"- {item.get('label', ticker)} @ {p_fmt} | Zone: {z_label} ({status_txt})"
                line2 = f"  Plan: {item['trigger']}"
                near_digest_lines.append(line1 + nl + line2)
                if time.time() - state.get(state_key, 0.0) > cooldown_hours * 3600.0:
                    alerts.append(line1 + nl + line2)
                    state[state_key] = time.time()

        tag = f" [Near {matched_desc}]" if matched_desc else ""
        snapshot.append(f"- {ticker}: {p_fmt}{tag}")
        prices_snapshot.append({
            "asset": ticker,
            "label": item.get("label", ticker),
            "status": item.get("status", "Active"),
            "price": price,
            "near": matched_desc,
        })

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

    with open(PRICES_FILE, "w", encoding="utf-8") as f:
        json.dump(
            {
                "updated_utc": now_str,
                "proximity_pct": proximity_pct,
                "assets": prices_snapshot,
            },
            f,
            indent=2,
        )

    if mode == "digest":
        header = f"MHC Watchlist Digest ({now_str})"
        alert_section = (
            (nl + nl + "Near / In Zones:" + nl + nl.join(near_digest_lines))
            if near_digest_lines
            else (nl + nl + "No assets within proximity threshold.")
        )
        snap_section = nl + nl + "Prices:" + nl + nl.join(snapshot)
        send_telegram(header + alert_section + snap_section)
    else:
        if alerts:
            send_telegram(f"MHC Zone Alert ({now_str})" + nl + nl + (nl + nl).join(alerts))
        else:
            print(f"[{now_str}] Checked {len(snapshot)} assets; no zones within {proximity_pct}%.")

    ping_healthcheck()


if __name__ == "__main__":
    main()
