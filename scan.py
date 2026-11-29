"""放量提醒：放量急漲後做空的模擬工具（只用假錢記錄，不會真的下單）。

每小時執行一次：
1. 檢查成交量最大的一批幣，上一根 1 小時 K 線是否「成交量 >= 前 24 根平均的 10 倍，而且漲 5% 以上」
2. 有訊號就用假錢記錄一筆做空，並傳 Telegram 通知
3. 檢查已開的模擬單：價格比進場價高 20% 就止損，持有滿 24 小時就平倉
"""
import json
import os
import time
import urllib.parse
import urllib.request

# ---- 規則設定（模擬期間可以調整） ----
VOL_X = 10          # 成交量至少是前 24 根平均的幾倍
RISE = 0.05         # 該小時至少漲多少（0.05 = 5%）
HOLD_H = 24         # 持有幾小時後平倉
STOP = 0.20         # 止損：比進場價高多少就認賠（0.20 = 20%）
FEE = 0.0015        # 開倉＋平倉手續費合計
NOTIONAL = 100      # 每筆模擬金額（USDT，1 倍槓桿）
TOP_N = 100         # 監看成交量最大的前幾個幣
EXCLUDE = {
    "BTC", "ETH", "USDC", "FDUSD", "TUSD", "USDE", "USD1", "EUR", "EURI", "XUSD",
    "BFUSD", "RLUSD", "USDS", "U", "FRAX", "PAXG", "XAUT", "WBTC", "WBETH", "BNSOL",
    "USDP", "DAI", "AEUR", "RWUSD",
}

BASES = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api4.binance.com",
]
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "data.json")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
H = 3600 * 1000


def http_json(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "volume-alert"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def market(path, **params):
    last = None
    for base in BASES:
        try:
            return http_json(base + path + "?" + urllib.parse.urlencode(params))
        except Exception as e:  # noqa: BLE001
            last = e
    raise RuntimeError(f"行情資料讀取失敗：{last}")


def tg(method, **params):
    if not TOKEN:
        return {}
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(url, data=data)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)
    except Exception as e:  # noqa: BLE001
        print("Telegram 錯誤：", e)
        return {}


def send(state, text):
    if state.get("chat_id"):
        tg("sendMessage", chat_id=state["chat_id"], text=text)


def find_chat(state):
    if state.get("chat_id"):
        return
    res = tg("getUpdates")
    print("Telegram getUpdates ok:", res.get("ok"), "updates:", len(res.get("result", [])))
    for u in res.get("result", []):
        msg = u.get("message") or u.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if chat.get("id"):
            state["chat_id"] = chat["id"]
    if state.get("chat_id"):
        send(state, "✅ 放量提醒已連線成功！\n之後出現訊號、模擬單平倉，以及每天早上 9 點的總結，都會傳到這裡。\n（這是模擬，不會真的下單）")


def myt(ms):
    return time.strftime("%m/%d %H:%M", time.gmtime(ms / 1000 + 8 * 3600))


def load():
    try:
        with open(DATA, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {"open": [], "closed": [], "last_signal": {}}


def save(state):
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def universe():
    tick = market("/api/v3/ticker/24hr", type="MINI")
    rows = []
    for t in tick:
        s = t["symbol"]
        if not s.endswith("USDT"):
            continue
        base = s[:-4]
        if base in EXCLUDE or base.endswith(("UP", "DOWN", "BULL", "BEAR")):
            continue
        qv = float(t.get("quoteVolume") or 0)
        if qv > 0:
            rows.append((qv, s))
    rows.sort(reverse=True)
    return [s for _, s in rows[:TOP_N]]


def closed_klines(symbol, now, **params):
    ks = market("/api/v3/klines", symbol=symbol, interval="1h", **params)
    return [k for k in ks if k[6] < now]


def scan(state, now):
    signals = []
    for s in universe():
        try:
            ks = closed_klines(s, now, limit=27)
        except Exception as e:  # noqa: BLE001
            print(s, e)
            continue
        if len(ks) < 25:
            continue
        last = ks[-1]
        prev = ks[-25:-1]
        avg = sum(float(k[7]) for k in prev) / 24
        vol = float(last[7])
        o, c = float(last[1]), float(last[4])
        if avg <= 0 or o <= 0:
            continue
        rise = c / o - 1
        if vol >= VOL_X * avg and rise >= RISE:
            if state["last_signal"].get(s) == last[0]:
                continue
            if any(p["symbol"] == s for p in state["open"]):
                continue
            state["last_signal"][s] = last[0]
            entry_time = last[6] + 1
            pos = {
                "symbol": s,
                "signal_time": last[0],
                "entry_time": entry_time,
                "entry": c,
                "stop": round(c * (1 + STOP), 12),
                "vol_x": round(vol / avg, 1),
                "rise": round(rise * 100, 2),
            }
            state["open"].append(pos)
            signals.append(pos)
            send(state, (
                f"🔔 放量訊號：{s}\n"
                f"成交量是平常的 {pos['vol_x']} 倍，這小時漲了 {pos['rise']}%\n\n"
                f"模擬做空進場價：{c:g}\n"
                f"止損價（+{int(STOP*100)}%）：{pos['stop']:g}\n"
                f"預計平倉：{myt(entry_time + HOLD_H * H)}（馬來西亞時間）\n\n"
                f"※ 這是模擬記錄，沒有真的下單。若要實際操作，請先確認 Pionex 有這個幣的合約，並用 1 倍槓桿。"
            ))
    return signals


def manage(state, now):
    still = []
    for p in state["open"]:
        try:
            ks = closed_klines(p["symbol"], now, startTime=p["entry_time"], limit=HOLD_H + 2)
        except Exception as e:  # noqa: BLE001
            print(p["symbol"], e)
            still.append(p)
            continue
        exit_px, reason, exit_t = None, None, None
        for i, k in enumerate(ks[:HOLD_H]):
            c = float(k[4])
            if c >= p["stop"]:
                exit_px, reason, exit_t = c, "止損", k[6]
                break
            if i == HOLD_H - 1:
                exit_px, reason, exit_t = c, "24小時到期", k[6]
        if exit_px is None:
            still.append(p)
            continue
        pct = (p["entry"] - exit_px) / p["entry"] - FEE
        rec = dict(p, exit=exit_px, exit_time=exit_t, reason=reason,
                   pct=round(pct * 100, 2), pnl=round(NOTIONAL * pct, 2))
        state["closed"].append(rec)
        icon = "🟢" if pct > 0 else "🔴"
        send(state, (
            f"{icon} 模擬平倉：{p['symbol']}（{reason}）\n"
            f"進場 {p['entry']:g} → 出場 {exit_px:g}\n"
            f"結果：{rec['pct']:+.2f}%（以 {NOTIONAL} USDT 計：{rec['pnl']:+.2f} USDT）\n\n"
            + summary_text(state)
        ))
    state["open"] = still


def stats(state):
    cl = state["closed"]
    n = len(cl)
    wins = sum(1 for c in cl if c["pct"] > 0)
    total = sum(c["pnl"] for c in cl)
    return n, wins, total


def summary_text(state):
    n, wins, total = stats(state)
    if n == 0:
        return f"累計：還沒有平倉的模擬單。目前持有 {len(state['open'])} 筆。"
    return (f"累計 {n} 筆，勝率 {wins / n * 100:.0f}%，"
            f"總盈虧 {total:+.2f} USDT，目前持有 {len(state['open'])} 筆。")


def main():
    state = load()
    state.setdefault("open", [])
    state.setdefault("closed", [])
    state.setdefault("last_signal", {})
    now = int(time.time() * 1000)
    find_chat(state)
    try:
        manage(state, now)
        scan(state, now)
        state["last_error"] = None
    except Exception as e:  # noqa: BLE001
        print("錯誤：", e)
        if state.get("last_error") is None:
            send(state, f"⚠️ 放量提醒執行時出錯：{e}")
        state["last_error"] = str(e)
    hour_myt = time.gmtime(now / 1000 + 8 * 3600).tm_hour
    if hour_myt == 9 and state.get("last_daily") != time.strftime("%Y-%m-%d", time.gmtime(now / 1000 + 8 * 3600)):
        state["last_daily"] = time.strftime("%Y-%m-%d", time.gmtime(now / 1000 + 8 * 3600))
        send(state, "☀️ 每日總結\n" + summary_text(state))
    state["last_run"] = now
    state["rules"] = {"vol_x": VOL_X, "rise_pct": RISE * 100, "hold_h": HOLD_H,
                      "stop_pct": STOP * 100, "fee_pct": FEE * 100, "notional": NOTIONAL, "top_n": TOP_N}
    save(state)


if __name__ == "__main__":
    main()
