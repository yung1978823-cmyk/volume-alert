"""放量提醒：放量急漲後做空的模擬工具（只用假錢記錄，不會真的下單）。

每小時執行一次：
1. 檢查派網（Pionex）所有加密貨幣永續合約，上一根 1 小時 K 線是否「成交量 >= 前 24 根平均的 10 倍，而且漲 5% 以上」
2. 有訊號就用假錢記錄一筆做空，並傳 Telegram 通知（價格、成交量都用派網合約的資料）
3. 每筆單同時比較 1/2 倍槓桿、持有 24／36／48 小時的結果
4. 主要規則（1 倍、36 小時）：價格比進場價高 20% 就止損，否則滿 36 小時平倉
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
LEVERAGES = [1, 2]
HOLDS = [24, 36, 48]           # 持有幾小時
MAIN_HOLD = 36                  # 主要規則持有幾小時
MAIN = f"1x_{MAIN_HOLD}h"        # 主要規則（通知和網頁以它為準）
EXCLUDE = {"BTC", "ETH", "USDC", "USD", "PAXG", "XAUT"}
# 派網上的股票、ETF、商品合約（不是加密貨幣，回測沒有包含）
NON_CRYPTO = set("""
3SOXXX 8SNDKX AAOIX AAPLX ALABX AMATX AMDX AMZNX ANTDX ANTOX APPX ARMX ASMLX ASTSX AVGOX
AXTIX BABAX BMNRX BNCX BNOX BRENTOIL BSPX CEGX CIFRX COHRX COINX COPPER CPERX CRCLX CRDOX
CRMX CRWVX CSCOX CVXX CXMTX DELLX DRAMX EWJX EWYX EWZX FLNCX FUTUX GEVX GLWX GMEX GOOGLX
GSGX HIMSX HOODX HPEX HYUNDAI IBMX INTCX IRENX KLACX KORUX LITEX LLYX LMTX LNGX LRCXX METAX
MOSX MPX MRNAX MRVLX MSFTX MSTRX NATGAS NBISX NETX NFLXX NIOX NKEX NOKX NOWX NTRX NVDAX
NVDLX OKLOX ONDSX ONX ORCLX PANWX PAYPX PENGX PLTRX QCOMX QNTX QQQX RGTIX RKLBX RTXX SHAZX
SITMX SKHX SKHY SLVX SMCIX SMHX SMSN SNDKX SNXXX SOXLX SOXSX SOXXX SPCX SPYX STXX TQQQX
TSLAX TSMX TTEX TTWOX TXNX UNGX UNHX UNITREEX URAX URNMX USARX USOX VGKX VSHX WDCX WTI XAG
XAU XLPX XLVX XPD XPT XYZX OPENAI ANTHROPIC
""".split())
# 名字以 X 結尾、但其實是加密貨幣的（其他以 X 結尾的新合約，多半是股票，自動排除）
CRYPTO_X = {"AAX", "ARX", "AVAX", "BEX", "BEAMX", "CFX", "CVX", "GMX", "IMX", "INX", "MUX",
            "MYX", "SNX", "SPX", "STX", "TRX", "ZRX", "POLYX"}
PIONEX_API = "https://api.pionex.com/api/v1"
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "data.json")
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
H = 3600 * 1000
HOLD_NAME = {24: "24小時", 36: "36小時", 48: "48小時", 168: "7天"}
SCAN_MIN_FRAC = 0.75   # 這小時已經過了 45 分鐘以上，才用「這小時到目前為止」來判斷
REMIND_EARLY = 15 * 60 * 1000   # 平倉提醒提早最多 15 分鐘發出
QUIET = range(0, 9)    # 馬來西亞時間半夜 12 點到早上 9 點不發通知（只做模擬記錄）


def quiet_now():
    return time.gmtime(time.time() + 8 * 3600).tm_hour in QUIET


def http_json(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "volume-alert"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def pionex(path, tries=3, **params):
    """呼叫派網公開 API，失敗會重試（預設 3 次）。"""
    url = PIONEX_API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    last = None
    for i in range(tries):
        try:
            j = http_json(url)
            if j.get("result"):
                return j.get("data") or {}
            last = j.get("message") or j.get("code")
        except Exception as e:  # noqa: BLE001
            last = e
        if i < tries - 1:
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"派網資料讀取失敗：{last}")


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


def send(state, text, html=False):
    """發 Telegram 通知。安靜時段或沒有 chat_id 時不發，回傳 False。"""
    if quiet_now():
        print("（安靜時段，不發通知）", text.splitlines()[0])
        return False
    if not state.get("chat_id"):
        return False
    if html:
        tg("sendMessage", chat_id=state["chat_id"], text=text, parse_mode="HTML")
    else:
        tg("sendMessage", chat_id=state["chat_id"], text=text)
    return True


def esc(x):
    return str(x).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def code(x):
    """Telegram 裡點一下就能複製的格式。"""
    return f"<code>{esc(x)}</code>"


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


# ---- 派網合約與行情 ----
def is_crypto(base):
    if base in EXCLUDE or base in NON_CRYPTO:
        return False
    if base.endswith("X") and base not in CRYPTO_X:
        return False
    return True


def universe():
    """派網所有正在交易的加密貨幣 USDT 永續合約。"""
    syms = pionex("/common/symbols", type="PERP").get("symbols") or []
    out = []
    for x in syms:
        sym = x.get("symbol", "")
        parts = sym.split("_")
        if len(parts) != 3 or parts[1] != "USDT" or x.get("status") != "TRADING":
            continue
        if is_crypto(parts[0]):
            out.append(sym)
    print("監看派網合約數量：", len(out))
    return out


def klines(pair, now, limit=500, end=None, tries=3, partial=False):
    """派網 1 小時 K 線，由舊到新。預設只要已收盤的；partial=True 時連「這小時還沒收盤的」也要
    （標記 "open": True，"at": 抓取時間）。
    每根：{"t": 開盤時間, "ct": 收盤時間, "o","h","l","c", "qv": 成交額 USDT}"""
    fetched = int(time.time() * 1000)
    params = {"symbol": pair, "interval": "60M", "limit": limit}
    if end:
        params["endTime"] = end
    rows = pionex("/market/klines", tries=tries, **params).get("klines") or []
    out = []
    for k in rows:
        t = int(k["time"])
        is_open = t + H > now
        if is_open and not (partial and t <= fetched):
            continue
        c = float(k["close"])
        row = {"t": t, "ct": t + H - 1, "o": float(k["open"]), "h": float(k["high"]),
               "l": float(k["low"]), "c": c, "qv": float(k["volume"]) * c}
        if is_open:
            row["open"], row["at"] = True, fetched
        out.append(row)
    out.sort(key=lambda k: k["t"])
    return out


def funding_rates(pair):
    """派網資金費紀錄：[(結算時間, 費率)]。費率是負數時，做空要付錢。"""
    rows = pionex("/market/fundingRates", symbol=pair, limit=500).get("rates") or []
    return sorted((int(r["fundingTime"]), float(r["fundingRate"])) for r in rows)


def funding_sum(rates, start, end):
    """做空在 (start, end] 之間收到（正數）或付出（負數）的資金費比例。"""
    return sum(r for t, r in rates if start < t <= end)


def name(p):
    return p.get("name") or p["symbol"]


def calc(p, ks, rates=()):
    """依進場後已收盤的 K 線，計算每一種做法的結果。
    止損：K 線最高價碰到「進場價 × 1.2」就算止損（跟派網的止損單一樣）。"""
    stop_px = p["entry"] * (1 + STOP)
    stop_i = None
    for i, k in enumerate(ks[:max(HOLDS)]):
        if k["h"] >= stop_px:
            stop_i = i
            break
    for key in variant_keys():
        if key in p["res"]:
            continue
        lv = int(key.split("x")[0])
        hold = int(key.split("_")[1][:-1])
        if stop_i is not None and stop_i < hold:
            k = ks[stop_i]
            t, px = k["ct"], max(stop_px, k["o"])
            reason = "止損"
        elif len(ks) >= hold:
            k = ks[hold - 1]
            t, px = k["ct"], k["c"]
            reason = f"{HOLD_NAME[hold]}到期"
        else:
            continue
        move = (p["entry"] - px) / p["entry"]          # 做空：價格跌多少就賺多少
        fund = funding_sum(rates, p["entry_time"], t)   # 資金費（負數代表付出）
        liq = 0.9 / lv
        if -move >= liq:
            pct, reason = -1.0, "爆倉"
        else:
            pct = max(-1.0, lv * (move - FEE + fund))
        p["res"][key] = {"pct": round(pct * 100, 2), "pnl": round(NOTIONAL * pct, 2),
                         "exit": px, "exit_time": t, "reason": reason,
                         "funding": round(lv * fund * 100, 3)}


def manage(state, now):
    state["manage_log"] = []
    for p in state["positions"]:
        if p.get("done"):
            continue
        need = max(HOLDS) + 2
        end = min(now, p["entry_time"] + need * H)
        try:
            ks = klines(p["pair"], now, limit=need + 5, end=end)
        except Exception as e:  # noqa: BLE001
            print(name(p), e)
            state["manage_log"].append(f"{name(p)}: {e}")
            if "symbol error" in str(e):      # 合約已經下架：停止追蹤
                p["done"] = True
                p["delisted"] = True
            continue
        ks = [k for k in ks if k["t"] >= p["entry_time"]]
        state["manage_log"].append(f"{name(p)}: {len(ks)} 根")
        try:
            rates = funding_rates(p["pair"])
        except Exception as e:  # noqa: BLE001
            print(name(p), "資金費", e)
            rates = []
        if ks:
            fund = funding_sum(rates, p["entry_time"], now)
            p["last_price"] = ks[-1]["c"]
            p["last_time"] = ks[-1]["ct"]
            p["funding_pct"] = round(fund * 100, 3)
            p["float_pct"] = round(((p["entry"] - ks[-1]["c"]) / p["entry"] - FEE + fund) * 100, 2)
        had_main = MAIN in p["res"]
        calc(p, ks, rates)
        if not had_main and MAIN in p["res"] and actionable(p):
            r = p["res"][MAIN]
            icon = "🟢" if r["pct"] > 0 else "🔴"
            send(state, (
                f"{icon} 模擬平倉：{name(p)}（{r['reason']}）\n"
                f"進場 {p['entry']:g} → 出場 {r['exit']:g}\n"
                f"結果：{r['pct']:+.2f}%（以 {NOTIONAL} USDT、1 倍計：{r['pnl']:+.2f} USDT）\n"
                f"其中資金費：{r.get('funding', 0):+.2f}%\n\n"
                + summary_text(state)
            ))
        if all(k in p["res"] for k in variant_keys()):
            p["done"] = True


def fetch_all(pairs, now, state=None):
    """逐個抓 K 線，每個之間稍微停一下，避免被派網限制。
    連續失敗太多次就先休息 20 秒；最後再補抓一次失敗的。"""
    good, failed, streak = {}, [], 0
    start = time.time()
    for p in pairs:
        if time.time() - start > 15 * 60:        # 最多掃 15 分鐘，避免拖到下一輪
            failed.append(p)
            continue
        try:
            good[p] = klines(p, now, limit=30, tries=1, partial=True)
            streak = 0
        except Exception as e:  # noqa: BLE001
            failed.append(p)
            if state is not None:
                state["scan_last_error"] = str(e)[:200]
            streak += 1
            if streak >= 5:
                print("連續失敗，休息 20 秒：", e)
                time.sleep(20)
                streak = 0
        time.sleep(0.25)
    still = []
    if failed and time.time() - start < 15 * 60:
        time.sleep(10)
        for p in failed:
            if time.time() - start > 20 * 60:
                still.append(p)
                continue
            try:
                good[p] = klines(p, now, limit=30, tries=1, partial=True)
            except Exception as e:  # noqa: BLE001
                print(p, e)
                still.append(p)
            time.sleep(0.5)
    else:
        still = list(failed)
    if state is not None:
        state["scan_failed"] = still
        state["scan_total"] = len(pairs)
        state["scan_seconds"] = int(time.time() - now / 1000)
    return [(p, good.get(p)) for p in pairs]


def scan(state, now):
    done_hour = state.get("scanned_hour", 0)   # 已經在 55 分檢查過的小時：備用排程不再用收盤 K 線重複判斷
    for pair, ks in fetch_all(universe(), now, state):
        base = pair.split("_")[0]
        if ks is None:
            continue
        # 每小時 55 分掃描：看「這小時到目前為止」的成交量（約 55 分鐘），跟前 24 小時平均比較
        # （按已經過的時間比例換算）。如果不是在 55 分左右執行（例如備用排程），就看上一根已收盤的 K 線。
        frac = 1.0
        if ks and ks[-1].get("open"):
            cur = ks[-1]
            frac = (cur["at"] - cur["t"]) / H
            if frac < SCAN_MIN_FRAC:
                ks, frac = ks[:-1], 1.0
            else:
                state["scanned_hour"] = max(state.get("scanned_hour", 0), cur["t"])
        if frac == 1.0 and ks and ks[-1]["t"] <= done_hour:
            continue
        if len(ks) < 25:
            continue
        last = ks[-1]
        if now - last["ct"] > 2 * H:          # 太久沒有新 K 線（可能停止交易）
            continue
        avg = sum(k["qv"] for k in ks[-25:-1]) / 24 * frac
        vol, o, c = last["qv"], last["o"], last["c"]
        if avg <= 0 or o <= 0:
            continue
        rise = c / o - 1
        if vol < VOL_X * avg or rise < RISE:
            continue
        if state["last_signal"].get(base) == last["t"]:
            continue
        # 同一個幣如果已經有一張「你會做的單」還沒平倉，就不重複開；只做模擬的單不會擋住新訊號
        if any(p["symbol"] == base and MAIN not in p["res"] and actionable(p) for p in state["positions"]):
            continue
        state["last_signal"][base] = last["t"]
        entry_time = last["ct"] + 1          # 模擬：用 55 分的價格進場，從下一個整點開始計 36 小時
        p = {
            "symbol": base, "name": f"{base}/USDT", "pair": pair, "source": "pionex",
            "signal_time": last["t"], "entry_time": entry_time, "entry": c,
            "stop": round(c * (1 + STOP), 12), "vol_x": round(vol / avg, 1),
            "rise": round(rise * 100, 2), "pionex": "yes", "res": {},
            "quiet": quiet_now(),
        }
        state["positions"].append(p)
        try:
            fr = funding_rates(pair)
            last_fr = fr[-1][1] if fr else None
        except Exception:  # noqa: BLE001
            last_fr = None
        p["funding_at_signal"] = last_fr
        if p["vol_x"] < STAR_X:
            p["skip"] = "small"             # 放量未到 20 倍：只做模擬記錄，不發通知
            print("跳過（放量未到 20 倍）", base, p["vol_x"])
            continue
        if last_fr is None:
            p["skip"] = "no_funding"        # 查不到資金費率（多數是新合約）：不確定，直接跳過
            print("跳過（查不到資金費率）", base)
            continue
        if last_fr is not None and last_fr < 0:
            p["skip"] = "funding"           # 資金費率是負數：做空要付錢，回測顯示不划算，直接跳過
            print("跳過（資金費率負數）", base, last_fr)
            continue
        star = f"⭐ 重點單（放量 {STAR_X} 倍以上）\n" if p["vol_x"] >= STAR_X else ""
        entry_txt, stop_txt = f"{c:g}", f"{p['stop']:g}"
        if last_fr is not None:
            fr_line = f"資金費率：{last_fr * 100:+.3f}%（正數，做空可以收錢）\n"
        else:
            fr_line = "⚠️ 查不到資金費率（可能是新合約）。下單前請在派網確認，負數就不要做。\n"
        send(state, (
            f"{esc(star)}🔔 放量訊號：{code(base)}（派網 USDT 永續）\n"
            f"成交量是平常的 {p['vol_x']} 倍，這小時漲了 {p['rise']}%\n\n"
            f"參考做空進場價：{code(entry_txt)}\n"
            f"止損價（+{int(STOP * 100)}%）：{code(stop_txt)}\n"
            f"預計平倉：{myt(entry_time + MAIN_HOLD * H)}（馬來西亞時間）\n"
            f"{fr_line}\n"
            f"⏰ 如果晚了才看到：現價比參考價 {code(entry_txt)} 低就可以做；比參考價高就不要做。\n\n"
            f"點一下代幣名字或價格就能複製。\n"
            f"※ 規則：1 倍槓桿、設好止損、滿 {MAIN_HOLD} 小時平倉。工具只做模擬記錄，不會真的下單。"
        ), html=True)


def remind_close(state, now):
    """你會做的單到了平倉時間，用 Telegram 提醒。安靜時段到期的，早上 9 點後再提醒。"""
    for p in state["positions"]:
        if not actionable(p) or p.get("reminded"):
            continue
        due = p["entry_time"] + MAIN_HOLD * H
        if now < due - REMIND_EARLY:     # 每小時 55 分執行，所以提早幾分鐘提醒
            continue
        if now - due > 24 * H:          # 太舊的就不提了
            p["reminded"] = True
            continue
        r = p["res"].get(MAIN)
        if r and r["reason"] == "止損":
            extra = "模擬單已經碰到止損，請確認你的倉位是否也已經止損。"
        else:
            extra = "請打開派網，把這個幣的空單平倉（不管賺或虧）。"
        entry_txt = f"{p['entry']:g}"
        if r:
            pct = r["pct"]
            px_txt = f"出場價 {r['exit']:g}"
        else:
            pct = p.get("float_pct")
            px_txt = f"現價 {p['last_price']:g}" if p.get("last_price") else ""
        pnl_line = ""
        if pct is not None:
            icon = "🟢 賺" if pct > 0 else "🔴 虧"
            pnl_line = (f"{icon} {pct:+.2f}%（{px_txt}，已扣手續費和資金費）\n"
                        f"以 1 倍、每筆 10 USDT 計：約 {pct / 10:+.2f} USDT；15 USDT 計：約 {pct * 0.15:+.2f} USDT\n")
        ok = send(state, (
            f"⏰ 該平倉了：{code(name(p))}\n"
            f"平倉時間：{myt(due)}（{myt(p['entry_time'])} 開始計，滿 {MAIN_HOLD} 小時；參考進場價 {code(entry_txt)}）\n"
            f"{pnl_line}"
            f"※ 這是用參考進場價計算的，你的實際盈虧以派網為準。\n\n"
            f"{extra}"
        ), html=True)
        if ok:
            p["reminded"] = True


# ---- 統計 ----
def actionable(p):
    """你實際會做的單：白天的訊號，而且資金費率不是負數。"""
    return not p.get("quiet") and not p.get("skip")


def stats(state, key=MAIN):
    rs = [p["res"][key] for p in state["positions"] if key in p["res"] and actionable(p)]
    n = len(rs)
    wins = sum(1 for r in rs if r["pct"] > 0)
    total = sum(r["pnl"] for r in rs)
    return n, wins, total


def open_main(state):
    return [p for p in state["positions"] if MAIN not in p["res"] and actionable(p)]


def summary_text(state):
    n, wins, total = stats(state)
    head = (f"你會做的單：累計 {n} 筆，勝率 {wins / n * 100:.0f}%，總盈虧 {total:+.2f} USDT"
            if n else "累計：還沒有平倉的模擬單")
    return head + f"，目前持有 {len(open_main(state))} 筆。"


def daily_text(state, now):
    lines = ["☀️ 每日總結", summary_text(state)]
    night = [p for p in state["positions"] if p.get("quiet") and now - p["signal_time"] < 10 * H]
    if night:
        lines.append(f"\n昨晚 12 點到早上 9 點有 {len(night)} 個訊號，只做了模擬記錄（不用補做）。")
    recent = [p for p in state["positions"] if now - p["signal_time"] < 24 * H]
    small = sum(1 for p in recent if p.get("skip") == "small")
    fund = sum(1 for p in recent if p.get("skip") == "funding")
    if small or fund:
        lines.append(f"過去 24 小時自動跳過：放量未到 {STAR_X} 倍 {small} 個、資金費率負數 {fund} 個（只做模擬）。")
    op = open_main(state)
    if op:
        lines.append("\n持有中的模擬單（1 倍）：")
        for p in op:
            fp = p.get("float_pct")
            now_txt = f"現價 {p['last_price']:g}，目前 {fp:+.2f}%" if fp is not None else "等待第一根 K 線"
            lines.append(f"・{name(p)}：進場 {p['entry']:g}，{now_txt}")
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


def reopen_missing(state):
    """規則新增持有時間後，讓舊記錄補算新的結果。"""
    keys = variant_keys()
    for p in state["positions"]:
        if p.get("done") and not all(k in p["res"] for k in keys):
            p["done"] = False


def to_pionex(state):
    """舊的幣安記錄（例如 MARSCOINUSDT）改成派網合約格式。"""
    for p in state["positions"]:
        if p.get("pair"):
            continue
        sym = p["symbol"]
        base = sym[:-4] if sym.endswith("USDT") else sym
        p["symbol"], p["name"], p["pair"] = base, f"{base}/USDT", f"{base}_USDT_PERP"
        p.setdefault("source", "binance")
    old = state.get("last_signal", {})
    state["last_signal"] = {(k[:-4] if k.endswith("USDT") else k): v for k, v in old.items()}


def main():
    state = load()
    migrate(state)
    to_pionex(state)
    reopen_missing(state)
    now = int(time.time() * 1000)
    find_chat(state)
    try:
        manage(state, now)
        scan(state, now)
        if not state.get("remind_init"):
            for p in state["positions"]:
                if p["entry_time"] + MAIN_HOLD * H <= now:
                    p["reminded"] = True
            state["remind_init"] = True
        remind_close(state, now)
        state["last_error"] = None
    except Exception as e:  # noqa: BLE001
        print("錯誤：", e)
        if state.get("last_error") is None:
            send(state, f"⚠️ 放量提醒執行時出錯：{e}")
        state["last_error"] = str(e)
    day = time.strftime("%Y-%m-%d", time.gmtime(now / 1000 + 8 * 3600))
    if time.gmtime(now / 1000 + 8 * 3600).tm_hour == 9 and state.get("last_daily") != day:
        state["last_daily"] = day
        send(state, daily_text(state, now))
    state["last_run"] = now
    state["rules"] = {"vol_x": VOL_X, "rise_pct": RISE * 100, "stop_pct": STOP * 100,
                      "fee_pct": FEE * 100, "notional": NOTIONAL, "source": "pionex",
                      "leverages": LEVERAGES, "holds": HOLDS, "main": MAIN, "main_hold": MAIN_HOLD,
                      "scan_minute": 55}
    save(state)


if __name__ == "__main__":
    main()
