"""放量提醒：放量急漲後做空的模擬工具（只用假錢記錄，不會真的下單）。

每小時執行一次：
1. 檢查成交量最大的一批幣，上一根 1 小時 K 線是否「成交量 >= 前 24 根平均的 10 倍，而且漲 5% 以上」
2. 有訊號就用假錢記錄一筆做空，查 Pionex 有沒有合約，並傳 Telegram 通知
3. 每筆單同時比較 1/2/3 倍槓桿、持有 24 小時／2 天／7 天的結果
4. 主要規則（1 倍、24 小時）：價格比進場價高 20% 就止損，否則滿 24 小時平倉
"""
import json
import os
import time
import urllib.parse
import urllib.request

# ---- 規則設定（模擬期間可以調整） ----
VOL_X = 10          # 成交量至少是前 24 根平均的幾倍
STAR_X = 20         # 放量達到幾倍標成「⭐ 重點單」
RISE = 0.05         # 該小時至少漲多少（0.05 = 5%）
STOP = 0.20         # 止損：比進場價高多少就認賠（0.20 = 20%）
FEE = 0.0015        # 開倉＋平倉手續費合計
NOTIONAL = 100      # 每筆模擬保證金（USDT）
TOP_N = 100         # 監看成交量最大的前幾個幣
LEVERAGES = [1, 2, 3]
HOLDS = [24, 48, 168]          # 持有幾小時：24 小時、2 天、7 天
MAIN = "1x_24h"                 # 主要規則（通知和網頁以它為準）
EXCLUDE = {
    "BTC", "ETH", "USDC", "FDUSD", "TUSD", "USDE", "USD1", "EUR", "EURI", "XUSD",
    "BFUSD", "RLUSD", "USDS", "U", "FRAX", "PAXG", "XAUT", "WBTC", "WBETH", "BNSOL",
    "USDP", "DAI", "AEUR", "RWUSD",
}
# 幣安上的代幣化股票 / ETF（走勢跟美股開收盤，回測沒有包含）
STOCK_TOKENS = {
    "SOXLB", "SOXSB", "KORUB", "CRCLB", "NVDAB", "MSTRB", "MUB", "EWYB",
    "SKHYB", "SNDKB", "SPCXB", "QQQB", "SNXXB", "ANTB", "NBISB",
    "AAPLB", "TSLAB", "AMZNB", "GOOGLB", "GOOGB", "METAB", "MSFTB", "SPYB", "COINB",
    "HOODB", "AMDB", "PLTRB", "TQQQB", "SQQQB",
}
EXCLUDE |= STOCK_TOKENS

BASES = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api4.binance.com",
]
PIONEX = "https://api.pionex.com/api/v1/common/symbols?type=PERP"
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "data.json")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
H = 3600 * 1000
HOLD_NAME = {24: "24小時", 48: "2天", 168: "7天"}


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
        return {}


def save(state):
    os.makedirs(os.path.dirname(DATA), exist_ok=True)
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def variant_keys():
    return [f"{lv}x_{h}h" for lv in LEVERAGES for h in HOLDS]


# ---- Pionex 合約清單 ----
_pionex = None


def pionex_bases():
    """回傳 Pionex 有永續合約的幣（代號集合）；讀不到就回傳 None。"""
    global _pionex
    if _pionex is None:
        try:
            j = http_json(PIONEX)
            syms = (j.get("data") or {}).get("symbols") or []
            _pionex = {s["symbol"].split("_")[0].upper() for s in syms if s.get("status") == "TRADING"}
            print("Pionex 合約數量：", len(_pionex))
        except Exception as e:  # noqa: BLE001
            print("Pionex 讀取失敗：", e)
            _pionex = set()
    return _pionex or None


def pionex_status(symbol):
    base = symbol[:-4]
    pb = pionex_bases()
    if pb is None:
        return "unknown"
    cands = {base, base.replace("1000000", "").replace("1000", "").replace("1M", "", 1)}
    return "yes" if cands & pb else "no"


PIONEX_TEXT = {
    "yes": "✅ Pionex 有這個幣的合約，可以操作",
    "no": "❌ Pionex 沒有這個幣的合約，只做模擬記錄",
    "unknown": "⚠️ 暫時無法確認 Pionex 有沒有合約，請自己在 App 查一下",
}


# ---- 行情 ----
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


def calc(p, closes):
    """依目前已收盤的 K 線，計算每一種做法的結果。closes: [(收盤時間, 收盤價), ...] 進場後依序。"""
    stop_px = p["entry"] * (1 + STOP)
    stop_i = None
    for i, (_, c) in enumerate(closes[:max(HOLDS)]):
        if c >= stop_px:
            stop_i = i
            break
    for key in variant_keys():
        if key in p["res"]:
            continue
        lv = int(key.split("x")[0])
        hold = int(key.split("_")[1][:-1])
        if stop_i is not None and stop_i < hold:
            t, px = closes[stop_i]
            reason = "止損"
        elif len(closes) >= hold:
            t, px = closes[hold - 1]
            reason = f"{HOLD_NAME[hold]}到期"
        else:
            continue
        move = (p["entry"] - px) / p["entry"]          # 做空：價格跌多少就賺多少
        liq = 0.9 / lv
        if -move >= liq:
            pct, reason = -1.0, "爆倉"
        else:
            pct = max(-1.0, lv * (move - FEE))
        p["res"][key] = {"pct": round(pct * 100, 2), "pnl": round(NOTIONAL * pct, 2),
                         "exit": px, "exit_time": t, "reason": reason}


def manage(state, now):
    for p in state["positions"]:
        if p.get("done"):
            continue
        try:
            ks = closed_klines(p["symbol"], now, startTime=p["entry_time"], limit=min(1000, max(HOLDS) + 2))
        except Exception as e:  # noqa: BLE001
            print(p["symbol"], e)
            continue
        closes = [(k[6], float(k[4])) for k in ks]
        if closes:
            p["last_price"] = closes[-1][1]
            p["last_time"] = closes[-1][0]
            p["float_pct"] = round(((p["entry"] - closes[-1][1]) / p["entry"] - FEE) * 100, 2)
        had_main = MAIN in p["res"]
        calc(p, closes)
        if not had_main and MAIN in p["res"]:
            r = p["res"][MAIN]
            icon = "🟢" if r["pct"] > 0 else "🔴"
            send(state, (
                f"{icon} 模擬平倉：{p['symbol']}（{r['reason']}）\n"
                f"進場 {p['entry']:g} → 出場 {r['exit']:g}\n"
                f"結果：{r['pct']:+.2f}%（以 {NOTIONAL} USDT、1 倍計：{r['pnl']:+.2f} USDT）\n\n"
                + summary_text(state)
            ))
        if all(k in p["res"] for k in variant_keys()):
            p["done"] = True


def scan(state, now):
    for s in universe():
        try:
            ks = closed_klines(s, now, limit=27)
        except Exception as e:  # noqa: BLE001
            print(s, e)
            continue
        if len(ks) < 25:
            continue
        last = ks[-1]
        avg = sum(float(k[7]) for k in ks[-25:-1]) / 24
        vol = float(last[7])
        o, c = float(last[1]), float(last[4])
        if avg <= 0 or o <= 0:
            continue
        rise = c / o - 1
        if vol < VOL_X * avg or rise < RISE:
            continue
        if state["last_signal"].get(s) == last[0]:
            continue
        if any(p["symbol"] == s and MAIN not in p["res"] for p in state["positions"]):
            continue
        state["last_signal"][s] = last[0]
        entry_time = last[6] + 1
        pio = pionex_status(s)
        p = {
            "symbol": s, "signal_time": last[0], "entry_time": entry_time, "entry": c,
            "stop": round(c * (1 + STOP), 12), "vol_x": round(vol / avg, 1),
            "rise": round(rise * 100, 2), "pionex": pio, "res": {},
        }
        state["positions"].append(p)
        star = (f"⭐ 重點單（放量 {STAR_X} 倍以上，四年回測勝率約 73%，每筆平均約 +3.4%）\n"
                if p["vol_x"] >= STAR_X else "")
        send(state, (
            f"{star}🔔 放量訊號：{s}\n"
            f"成交量是平常的 {p['vol_x']} 倍，這小時漲了 {p['rise']}%\n\n"
            f"模擬做空進場價：{c:g}\n"
            f"止損價（+{int(STOP * 100)}%）：{p['stop']:g}\n"
            f"預計平倉：{myt(entry_time + 24 * H)}（馬來西亞時間）\n\n"
            f"{PIONEX_TEXT[pio]}\n\n"
            f"※ 這是模擬記錄，沒有真的下單。若要實際操作，請用 1 倍槓桿並設好止損。"
        ))


# ---- 統計 ----
def stats(state, key=MAIN):
    rs = [p["res"][key] for p in state["positions"] if key in p["res"]]
    n = len(rs)
    wins = sum(1 for r in rs if r["pct"] > 0)
    total = sum(r["pnl"] for r in rs)
    return n, wins, total


def open_main(state):
    return [p for p in state["positions"] if MAIN not in p["res"]]


def summary_text(state):
    n, wins, total = stats(state)
    head = (f"累計 {n} 筆，勝率 {wins / n * 100:.0f}%，總盈虧 {total:+.2f} USDT"
            if n else "累計：還沒有平倉的模擬單")
    return head + f"，目前持有 {len(open_main(state))} 筆。"


def daily_text(state):
    lines = ["☀️ 每日總結", summary_text(state)]
    op = open_main(state)
    if op:
        lines.append("\n持有中的模擬單（1 倍）：")
        for p in op:
            fp = p.get("float_pct")
            now_txt = f"現價 {p['last_price']:g}，目前 {fp:+.2f}%" if fp is not None else "等待第一根 K 線"
            lines.append(f"・{p['symbol']}：進場 {p['entry']:g}，{now_txt}")
    lines.append("\n詳細記錄：https://yung1978823-cmyk.github.io/volume-alert/")
    return "\n".join(lines)


def migrate(state):
    """舊版資料（open/closed）轉成新版（positions）。"""
    state.setdefault("positions", [])
    state.setdefault("last_signal", {})
    for p in state.pop("open", []):
        p.setdefault("res", {})
        p.setdefault("pionex", "unknown")
        state["positions"].append(p)
    for c in state.pop("closed", []):
        p = {k: c[k] for k in ("symbol", "signal_time", "entry_time", "entry", "stop", "vol_x", "rise") if k in c}
        p["pionex"] = "unknown"
        p["res"] = {MAIN: {"pct": c["pct"], "pnl": c["pnl"], "exit": c["exit"],
                           "exit_time": c["exit_time"], "reason": c["reason"]}}
        state["positions"].append(p)


def main():
    state = load()
    migrate(state)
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
    day = time.strftime("%Y-%m-%d", time.gmtime(now / 1000 + 8 * 3600))
    if time.gmtime(now / 1000 + 8 * 3600).tm_hour == 9 and state.get("last_daily") != day:
        state["last_daily"] = day
        send(state, daily_text(state))
    state["last_run"] = now
    state["rules"] = {"vol_x": VOL_X, "rise_pct": RISE * 100, "stop_pct": STOP * 100,
                      "fee_pct": FEE * 100, "notional": NOTIONAL, "top_n": TOP_N,
                      "leverages": LEVERAGES, "holds": HOLDS, "main": MAIN}
    save(state)


if __name__ == "__main__":
    main()
