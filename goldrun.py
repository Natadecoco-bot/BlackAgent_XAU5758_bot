#!/usr/bin/env python3
"""Gold Run Scalping XAUUSD M5.
Mode: --once (GitHub/cron) | --loop (VPS, paling cepat) | --test | --backtest
Env : TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS, ACCOUNT_EQUITY
Catatan: data tidak memuat spread broker. "Spread guard" memakai perkiraan (jam, news, lonjakan).
"""
import io, json, os, sys, time, uuid, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

PIP = 0.10
EQUITY = float(os.getenv("ACCOUNT_EQUITY") or "10000")
RISK_PCT = float(os.getenv("RISK_PCT") or "0.5")
SPREAD = float(os.getenv("SPREAD_PIPS") or "1.5")
RR1, RR2 = 1.0, 1.8                    # TP1 tutup 50%, SL ke entry; sisanya TP2
SL_MIN, SL_MAX = 25, 60                # pips
ATR_MIN, ATR_MAX = 10, 60              # pips
MAX_TRADES_DAY = int(os.getenv("MAX_TRADES_DAY") or "100")
COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC") or "300")
WIB = timezone(timedelta(hours=7))
STATE = Path("state.json")
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def http(url, data=None, headers=None):
    h = {"User-Agent": "Mozilla/5.0 GoldRun", **(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=20) as r:
        return r.read()


def wib(ts):
    return datetime.fromtimestamp(ts, WIB).strftime("%d/%m %H:%M:%S WIB")


def fetch_candles(size=300, end=None):
    q = {"symbol": "XAU/USD", "interval": "5min", "outputsize": size, "timezone": "UTC",
         "apikey": os.environ["TWELVEDATA_API_KEY"], **({"end_date": end} if end else {})}
    d = json.loads(http("https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(q)))
    if "values" not in d:
        raise RuntimeError(d.get("message", "data kosong"))
    out = []
    for r in reversed(d["values"]):
        t = int(datetime.fromisoformat(r["datetime"]).replace(tzinfo=timezone.utc).timestamp())
        if t + 300 <= time.time():
            out.append({"t": t, **{k[0]: float(r[k]) for k in ("open", "high", "low", "close")}})
    return out


def history(pages=15):
    data, end = {}, None
    for _ in range(pages):
        part = fetch_candles(5000, end)
        if not part or (data and part[0]["t"] >= min(data)):
            break
        data.update({x["t"]: x for x in part})
        end = datetime.fromtimestamp(part[0]["t"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        time.sleep(10)
    return [data[t] for t in sorted(data)]


def ema(v, n):
    k, e = 2 / (n + 1), v[0]
    for x in v[1:]:
        e += k * (x - e)
    return e


def atr(c, n=14):
    return sum(max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"]))
               for a, b in zip(c[-n - 1:-1], c[-n:])) / n


# ---------- news ----------
def load_news():
    cache = Path("news.json")
    old = json.loads(cache.read_text()) if cache.exists() else None
    if not old or time.time() - old["at"] > 3600:
        try:
            old = {"at": time.time(), "data": json.loads(http(CAL_URL))}
            cache.write_text(json.dumps(old))
        except Exception:
            if not old:
                raise
    return [{"t": datetime.fromisoformat(e["date"]).timestamp(), "title": e["title"]}
            for e in old["data"] if e.get("country") == "USD" and e["impact"] == "High"]


# ---------- 1. regime & spread guard ----------
def guard(c, now, events=()):
    hm = datetime.fromtimestamp(now, WIB).strftime("%H:%M")
    if "03:45" <= hm < "07:00":
        return "likuiditas tipis / transisi sesi"
    for e in events:
        if e["t"] - 300 <= now <= e["t"] + 900:
            return f"news besar: {e['title']}"
    a = atr(c) / PIP
    if a < ATR_MIN:
        return f"dead market (ATR {a:.0f} pips)"
    if a > ATR_MAX:
        return f"terlalu liar (ATR {a:.0f} pips)"
    if c[-1]["h"] - c[-1]["l"] > 2.5 * atr(c[:-1]):
        return "candle lonjakan, spread berisiko melebar"
    return None


def track(o, x):
    """Return hasil R bersih (sudah memperhitungkan spread sekali)."""
    s, cost = o["s"], SPREAD / (o["risk"] / PIP)
    worst, best = (x["l"], x["h"]) if s == 1 else (x["h"], x["l"])
    if o["status"] == "OPEN":
        if (worst - o["sl"]) * s <= 0:
            o["status"] = "SL"
            return -1.0 - cost
        if (best - o["tp1"]) * s >= 0:
            o["status"] = "TP1"
    elif (worst - o["entry"]) * s <= 0:
        o["status"] = "BE"
        return 0.5 * RR1 - cost
    if o["status"] == "TP1" and (best - o["tp2"]) * s >= 0:
        o["status"] = "TP2"
        return 0.5 * (RR1 + RR2) - cost
    if x["t"] - o["t"] >= 12 * 300:
        now_r = (x["c"] - o["entry"]) * s / o["risk"]
        r = now_r if o["status"] == "OPEN" else 0.5 * (RR1 + now_r)
        o["status"] = "TIME"
        return r - cost
    return None

def telegram(text, png=None, silent=False):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    for chat in filter(None, os.getenv("TELEGRAM_CHAT_IDS", "").split(",")):
        base = f"https://api.telegram.org/bot{token}/"
        try:
            msg = {"chat_id": chat.strip(), "text": text, **({"disable_notification": "true"} if silent else {})}
            http(base + "sendMessage", urllib.parse.urlencode(msg).encode())
            if png:
                b = uuid.uuid4().hex
                body = (f'--{b}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat.strip()}\r\n'
                        f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="s.png"\r\n'
                        "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{b}--\r\n".encode()
                http(base + "sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={b}"})
        except Exception as ex:
            print("[TELEGRAM]", type(ex).__name__, getattr(ex, "code", ""))
    print(text)


def chart(o, c):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(7.2, 7))
        for i, x in enumerate(c[-50:]):
            col = "#26a69a" if x["c"] >= x["o"] else "#ef5350"
            ax.vlines(i, x["l"], x["h"], color=col, lw=1)
            ax.vlines(i, min(x["o"], x["c"]), max(x["o"], x["c"]), color=col, lw=4)
        for key, col in (("entry", "orange"), ("sl", "red"), ("tp1", "green"), ("tp2", "green")):
            ax.axhline(o[key], color=col, ls="--", lw=1)
            ax.text(51, o[key], f"{key.upper()} {o[key]:.2f}", fontsize=8, va="center",
                    color="white", bbox={"fc": col, "ec": "none", "pad": 2})
        ax.set_xlim(-1, 66)
        ax.set_xticks([])
        ax.yaxis.tick_right()
        ax.set_title(f"ORDER FLOW | {o['type']} XAUUSD M5")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=110)
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("[CHART]", ex)
        return None


def signal_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"⚡ SINYAL MASUK\nMode : Order Flow (Filtered)\n{o['type']} XAUUSD M5\n🟡 Entry: ±{o['entry']:.2f}\n"
            f"🔴 SL: {o['sl']:.2f}\n🟢 TP1: {o['tp1']:.2f} (tutup 50%)\n🟢 TP2: {o['tp2']:.2f}\n"
            f"Lot: {lot}\nAlasan: {o['why']}\n"
            "⛔ Jangan entry jika spread >5 pips atau harga sudah jauh >5 pips.\n"
            f"Candle tutup {wib(o['t'] + 300)}, dikirim {wib(now)}\n⚠️ Note : Take care of your health and manage your finances..")


def follow_up(o, c):
    head = f"Mode : Order Flow\n{o['type']} @ {o['entry']:.2f}: "
    closes = [x["c"] for x in c]
    try:
        f = fetch_flow(4)
        same = sum(f.get(c[-1]["t"] - 300 * i, (0, 0))[0] for i in range(3)) * o["s"] > 0
    except Exception:
        same = False
    return head + {
        "SL": f"⛔ kena SL {o['sl']:.2f}. Harga bergerak melawan order flow.\nJangan Entry, tunggu sinyal baru.",
        "TP1": (f"🎯 kena TP1 {o['tp1']:.2f}. Geser SL ke entry.\n"
                + ("✅ LANJUT sisa 50%: order flow masih searah." if same
                   else "💰 TUTUP KEUNTUNGAN: order flow tidak lagi searah.")),
        "TP2": f"🎯 kena TP2 {o['tp2']:.2f}.\n💰 TUTUP KEUNTUNGAN: target akhir tercapai.",
        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
        "TIME": f"⏱️ 1 jam habis. Tutup di ±{closes[-1]:.2f}."}[o["status"]]


def score(st):
    return f"📊 {st['day']} | Win (TP1): {st['win']} | Lose (SL): {st['lose']} | Trades: {st.get('trades', 0)}"


def new_day(st, now):
    day = datetime.fromtimestamp(now - 5 * 3600, WIB).strftime("%F")
    if st.get("day") != day:
        if st.get("day") and "win" in st:
            telegram("REKAP HARIAN\n" + score(st))
        st.update(day=day, win=0, lose=0, trades=0)


def tick(st, c, events, now):
    o = st.get("pos")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + 300)
                if before == "OPEN" and o["status"] in ("TP1", "TP2"):
                    st["win"] += 1
                elif o["status"] == "SL":
                    st["lose"] += 1
                telegram(follow_up(o, c) + "\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["wait"] = x["t"] + 300 + COOLDOWN_SEC
                st["pos"] = o = None
                break
    st["last"] = c[-1]["t"]
    new_day(st, now)
    if o or now - (c[-1]["t"] + 300) > 600 or now < st.get("wait", 0):
        return
    if st.get("trades", 0) >= MAX_TRADES_DAY:
        return
    block = guard(c, now, events)
    if block:
        new, why = None, "guard: " + block
    else:
        try:
            new, why = flow_signal(c, fetch_flow(40))
        except Exception as ex:
            new, why = None, f"data order flow gagal ({type(ex).__name__} {getattr(ex, 'code', '')})"
    print(wib(now), why)
    if new:
        st["pos"] = new
        st["trades"] = st.get("trades", 0) + 1
        telegram(signal_message(new, time.time()))
        png = chart(new, c)
        if png:
            telegram("Grafik sinyal (Mode : Order Flow)", png, silent=True)
    elif now - st.get("status_at", 0) >= 3600:
        st["status_at"] = now
        telegram(f"ℹ️ Bot aktif | {wib(now)}\n{why}", silent=True)


def save(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(STATE)


def run(loop=False):
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    while True:
        try:
            now = time.time()
            slot = int(now // 300) * 300 - 300
            if not loop or (st.get("last", 0) < slot and now % 300 >= 1):
                try:
                    events = load_news()
                except Exception as ex:
                    print("[NEWS]", ex)
                    events = []
                for _ in range(5):
                    c = fetch_candles()
                    if c and c[-1]["t"] >= slot:
                        break
                    time.sleep(2)
                if c and len(c) >= 200 and c[-1]["t"] > st.get("last", 0):
                    tick(st, c, events, time.time())
                    save(st)
                elif loop:
                    time.sleep(10)
        except Exception as ex:
            print("[ERROR]", type(ex).__name__, ex)
            if loop:
                time.sleep(30)
        if not loop:
            return
        time.sleep(1)


# ---------- order flow: PAXG/USDT Binance (token emas), BUKAN XAUUSD/COMEX ----------
FLOW_URL = "https://data-api.binance.vision/api/v3/klines"
FLOW_MIN = float(os.getenv("FLOW_MIN") or "0.45")          # delta minimal 45% dari volume 3 candle
VOL_MULT = float(os.getenv("VOL_MULT") or "1.35")          # volume 3 candle >= 1.35x rata-rata (hasil grid terbaik)


def fetch_flow(limit=10, end=None):
    q = {"symbol": "PAXGUSDT", "interval": "5m", "limit": limit, **({"endTime": end * 1000} if end else {})}
    rows = json.loads(http(FLOW_URL + "?" + urllib.parse.urlencode(q)))
    return {k[0] // 1000: (2 * float(k[9]) - float(k[5]), float(k[5])) for k in rows}


def zones(c):
    """Swing support dan resistance dari 120 candle, tidak termasuk 3 candle terakhir."""
    w, sup, res = c[-123:-3], [], []
    for i in range(3, len(w) - 3):
        near = w[i - 3:i + 4]
        if w[i]["l"] == min(x["l"] for x in near):
            sup.append(w[i]["l"])
        if w[i]["h"] == max(x["h"] for x in near):
            res.append(w[i]["h"])
    return sup, res


def flow_signal(c, flow):
    """Harga menguji zona S/R lalu delta berbalik mendukung pantulan. Aturan sendiri, belum terbukti."""
    t, x, a = c[-1]["t"], c[-1], atr(c)
    rows = [flow.get(t - 300 * i) for i in range(23)]
    if None in rows:
        return None, "data order flow belum lengkap"
    vol, usual = sum(r[1] for r in rows[:3]), 3 * sum(r[1] for r in rows[3:]) / 20
    if not vol or vol < usual:
        return None, f"volume order flow sepi ({vol:.2f} PAXG)"
    sup, res = zones(c)
    low, high = min(k["l"] for k in c[-3:]), max(k["h"] for k in c[-3:])
    s, level = 0, None
    hit = [z for z in sup if abs(low - z) <= 0.3 * a and x["c"] > z]
    if hit and x["c"] > x["o"]:
        s, level = 1, max(hit)
    hit = [z for z in res if abs(high - z) <= 0.3 * a and x["c"] < z]
    if not s and hit and x["c"] < x["o"]:
        s, level = -1, min(hit)
    if not s:
        return None, "harga belum memantul dari zona S/R"
    now_d, now_v = rows[0]
    before = sum(r[0] for r in rows[1:4])
    if not now_v or now_d * s / now_v < 0.2:
        return None, "delta belum mendukung pantulan"
    flip = before * s < 0
    entry = x["c"]
    risk = (entry - ((low if s == 1 else high) - s * 0.2 * a)) * s
    if risk > SL_MAX * PIP:
        return None, "SL terlalu jauh"
    risk = max(risk, SL_MIN * PIP)
    lot = int(EQUITY * RISK_PCT / 100 / ((risk / PIP + SPREAD) * 10) * 100) / 100
    zone = "support" if s == 1 else "resistance"
    return {"s": s, "type": "BUY" if s == 1 else "SELL", "t": t, "entry": round(entry, 2), "risk": risk,
            "sl": round(entry - s * risk, 2), "tp1": round(entry + s * risk * RR1, 2),
            "tp2": round(entry + s * risk * RR2, 2), "lot": lot, "status": "OPEN",
            "why": (f"pantulan dari {zone} {level:.2f}, delta candle {now_d / now_v:+.0%} (PAXG Binance)"
                    + (", delta berbalik arah" if flip else ""))}, "OK"


def flow_history(first, end):
    data = {}
    while end > first:
        part = fetch_flow(1000, end)
        if not part or min(part) >= end:
            break
        data.update(part)
        end = min(part) - 1
        time.sleep(0.3)
    return data


def orderflow_test():
    c = history()
    flow = flow_history(c[0]["t"] - 7200, c[-1]["t"])
    cut_t = c[int(len(c) * 0.7)]["t"]
    o, wait, res = None, 0, []
    for i in range(300, len(c)):
        x = c[i]
        if o:
            r = track(o, x)
            if r is not None:
                res.append((o["t"], r))
                if o["status"] == "SL":
                    wait = x["t"] + COOLDOWN_SEC
                o = None
        w = c[i - 299:i + 1]
        if not o and x["t"] + 300 >= wait and not guard(w, x["t"] + 300):
            o, _ = flow_signal(w, flow)
    out = [f"UJI SINYAL ORDER FLOW {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for label, part in (("Latih", [r for t, r in res if t < cut_t]), ("UJI", [r for t, r in res if t >= cut_t])):
        out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                   f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


if __name__ == "__main__":
    if "--backtest" in sys.argv:
        orderflow_test()
    elif "--orderflow" in sys.argv:
        orderflow_test()
    elif "--test" in sys.argv:
        c = fetch_candles()
        telegram(f"✅ Tes: data masuk, XAUUSD {c[-1]['c']:.2f}\nStatus guard: {guard(c, time.time()) or 'lolos'}\n"
                 f"Sinyal sekarang: hanya dari order flow (filtered)")
        try:
            f = fetch_flow()
            d, v = f[max(f)]
            telegram(f"✅ Order flow PAXG masuk: delta {d:+.2f} dari volume {v:.2f} (candle {wib(max(f))})")
        except Exception as ex:
            telegram(f"❌ Order flow gagal: {type(ex).__name__} {getattr(ex, 'code', '')}. "
                     "Selama ini gagal, tidak ada sinyal.")
    else:
        run("--loop" in sys.argv)
