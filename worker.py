import os
import sqlite3
import threading
import time
import requests
from flask import Flask, jsonify, render_template_string

DB_PATH = "intel_memory.db"
POLL_INTERVAL_SECONDS = 45
PORT = int(os.environ.get("PORT", 8080))

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

app = Flask(__name__)


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tokens (
            pair_address TEXT PRIMARY KEY,
            chain_id TEXT,
            symbol TEXT,
            name TEXT,
            token_address TEXT,
            deployer_or_funder TEXT,
            risk_score INTEGER,
            flags TEXT,
            liquidity_usd REAL,
            first_seen INTEGER
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS wallet_reputation (
            wallet TEXT PRIMARY KEY,
            chain_id TEXT,
            launches_count INTEGER DEFAULT 0,
            flagged_count INTEGER DEFAULT 0,
            last_seen INTEGER
        )
    """)
    conn.commit()
    conn.close()


def send_telegram(text: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as exc:
        print(f"[Telegram warning] {exc}", flush=True)


def record_wallet(conn, wallet: str, chain_id: str, is_flagged: bool, now_ts: int):
    if not wallet:
        return 0
    cur = conn.cursor()
    cur.execute(
        "SELECT launches_count, flagged_count FROM wallet_reputation WHERE wallet = ?",
        (wallet,),
    )
    row = cur.fetchone()
    if row:
        launches = row[0] + 1
        flagged = row[1] + (1 if is_flagged else 0)
        cur.execute(
            """
            UPDATE wallet_reputation
            SET launches_count = ?, flagged_count = ?, last_seen = ?
            WHERE wallet = ?
            """,
            (launches, flagged, now_ts, wallet),
        )
        return flagged
    else:
        flagged = 1 if is_flagged else 0
        cur.execute(
            """
            INSERT INTO wallet_reputation (wallet, chain_id, launches_count, flagged_count, last_seen)
            VALUES (?, ?, 1, ?, ?)
            """,
            (wallet, chain_id, flagged, now_ts),
        )
        return flagged


def evaluate_pair(conn, pair: dict, now_ts: int):
    chain_id = str(pair.get("chainId", "unknown")).lower()
    pair_addr = str(pair.get("pairAddress", "")).strip()
    base = pair.get("baseToken") or {}
    token_addr = str(base.get("address", "")).strip()
    symbol = str(base.get("symbol", "UNKNOWN")).strip()
    name = str(base.get("name", symbol)).strip()

    if not pair_addr or not token_addr:
        return None

    cur = conn.cursor()
    cur.execute("SELECT pair_address FROM tokens WHERE pair_address = ?", (pair_addr,))
    if cur.fetchone():
        return None

    liq_data = pair.get("liquidity") or {}
    liquidity_usd = float(liq_data.get("usd") or 0.0)
    txns = (pair.get("txns") or {}).get("m5") or {}
    buys_5m = int(txns.get("buys") or 0)
    sells_5m = int(txns.get("sells") or 0)

    # Heuristic funding/cluster proxy from pair/token metadata + early orderflow
    labels = pair.get("labels") or []
    funder_key = f"{chain_id}:{token_addr[:8]}"

    score = 10
    flags = []

    if liquidity_usd < 5000:
        score += 30
        flags.append("LOW_LIQUIDITY")
    if buys_5m > 0 and sells_5m == 0 and liquidity_usd < 25000:
        score += 25
        flags.append("ONE_SIDED_EARLY_FLOW")
    if any("token2022" in str(l).lower() for l in labels):
        score += 15
        flags.append("TOKEN_2022_EXTENSION")

    prior_flags = record_wallet(conn, funder_key, chain_id, score >= 40, now_ts)
    if prior_flags > 1:
        score += 25
        flags.append(f"REPEAT_CLUSTER_FLAG({prior_flags}x)")

    score = min(score, 100)
    flags_str = ", ".join(flags) if flags else "BASELINE_WATCH"

    cur.execute(
        """
        INSERT INTO tokens (
            pair_address, chain_id, symbol, name, token_address,
            deployer_or_funder, risk_score, flags, liquidity_usd, first_seen
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            pair_addr,
            chain_id,
            symbol,
            name,
            token_addr,
            funder_key,
            score,
            flags_str,
            liquidity_usd,
            now_ts,
        ),
    )
    return {
        "chain_id": chain_id,
        "symbol": symbol,
        "token_address": token_addr,
        "funder_key": funder_key,
        "risk_score": score,
        "flags": flags_str,
        "liquidity_usd": liquidity_usd,
    }


def scan_once():
    now_ts = int(time.time())
    endpoints = [
        "https://api.dexscreener.com/token-profiles/latest/v1",
        "https://api.dexscreener.com/latest/dex/search?q=solana",
    ]
    conn = sqlite3.connect(DB_PATH)
    new_alerts = []

    try:
        for url in endpoints:
            try:
                resp = requests.get(url, timeout=12)
                if resp.status_code != 200:
                    continue
                data = resp.json()

                if isinstance(data, list):
                    # Latest token profiles -> fetch pair details if possible
                    for item in data[:15]:
                        chain = str(item.get("chainId", "")).lower()
                        addr = str(item.get("tokenAddress", "")).strip()
                        if chain in {"solana", "base", "ethereum", "bsc"} and addr:
                            p_resp = requests.get(
                                f"https://api.dexscreener.com/latest/dex/tokens/{addr}",
                                timeout=10,
                            )
                            if p_resp.status_code == 200:
                                pairs = (p_resp.json() or {}).get("pairs") or []
                                if pairs:
                                    res = evaluate_pair(conn, pairs[0], now_ts)
                                    if res and res["risk_score"] >= 50:
                                        new_alerts.append(res)
                elif isinstance(data, dict):
                    for pair in (data.get("pairs") or [])[:20]:
                        res = evaluate_pair(conn, pair, now_ts)
                        if res and res["risk_score"] >= 50:
                            new_alerts.append(res)
            except Exception as exc:
                print(f"[Scan source warning] {exc}", flush=True)

        conn.commit()
    finally:
        conn.close()

    for alert in new_alerts[:5]:
        msg = (
            f"⚠️ Intel Flag [{alert['chain_id'].upper()}] ${alert['symbol']}\n"
            f"Risk: {alert['risk_score']}/100 | {alert['flags']}\n"
            f"Cluster/Funder: {alert['funder_key']}\n"
            f"Token: {alert['token_address']}"
        )
        print(msg, flush=True)
        send_telegram(msg)


def scanner_loop():
    print("[Worker] 24/7 multichain scanner loop started.", flush=True)
    while True:
        try:
            scan_once()
        except Exception as exc:
            print(f"[Worker loop error] {exc}", flush=True)
        time.sleep(POLL_INTERVAL_SECONDS)


DASHBOARD_HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>Multichain Intel Worker</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0b0f17; color: #e6edf3; margin: 24px; }
    h1 { margin-bottom: 6px; }
    .sub { color: #8b949e; margin-bottom: 20px; }
    table { width: 100%; border-collapse: collapse; background: #131a26; border-radius: 8px; overflow: hidden; }
    th, td { padding: 10px 12px; border-bottom: 1px solid #222c3d; text-align: left; font-size: 14px; }
    th { background: #192232; color: #9fb1c7; }
    .high { color: #ff6b6b; font-weight: 700; }
    .med { color: #f7b731; font-weight: 600; }
  </style>
</head>
<body>
  <h1>Multichain Intel Worker</h1>
  <div class="sub">SQLite memory active (intel_memory.db) • Auto-refreshing every 15s</div>
  <table>
    <thead>
      <tr>
        <th>Chain</th>
        <th>Token</th>
        <th>Risk</th>
        <th>Flags / Cluster</th>
        <th>Liquidity</th>
        <th>Address</th>
      </tr>
    </thead>
    <tbody>
      {% for row in rows %}
      <tr>
        <td>{{ row[0]|upper }}</td>
        <td><strong>${{ row[1] }}</strong></td>
        <td class="{{ 'high' if row[2] >= 65 else 'med' }}">{{ row[2] }}/100</td>
        <td>{{ row[3] }}</td>
        <td>${{ "{:,.0f}".format(row[4] or 0) }}</td>
        <td><code>{{ row[5] }}</code></td>
      </tr>
      {% endfor %}
    </tbody>
  </table>
  <script>setTimeout(() => location.reload(), 15000);</script>
</body>
</html>
"""


@app.route("/")
def dashboard():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        SELECT chain_id, symbol, risk_score, flags, liquidity_usd, token_address
        FROM tokens
        ORDER BY first_seen DESC
        LIMIT 50
    """)
    rows = cur.fetchall()
    conn.close()
    return render_template_string(DASHBOARD_HTML, rows=rows)


@app.route("/health")
def health():
    return jsonify({"status": "ok", "db": os.path.exists(DB_PATH)})


init_db()
threading.Thread(target=scanner_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT)
