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
EQUITY = float(os.getenv("ACCOUNT_EQUITY") or "1000")
RISK_PCT = 0.5
SPREAD = float(os.getenv("SPREAD_PIPS") or "4.0")
RR1, RR2 = 1.0, 1.8                    # TP1 tutup 50%, SL ke entry; sisanya TP2
SL_MIN, SL_MAX = 25, 60                # pips
ATR_MIN, ATR_MAX = 10, 60              # pips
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


def rsi(c, n=14):
    d = [b["c"] - a["c"] for a, b in zip(c[-n - 1:-1], c[-n:])]
    up, dn = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    return 50.0 if up + dn == 0 else 100 * up / (up + dn)


def session_mean(c):
    """Rata-rata harga sejak sesi dibuka (pengganti VWAP; data spot tidak punya volume)."""
    out = []
    for x in reversed(c[-150:]):
        out.append((x["h"] + x["l"] + x["c"]) / 3)
        if (x["t"] + 7 * 3600) % 86400 in (7 * 3600, 14 * 3600, 19 * 3600):
            break
    return sum(out) / len(out)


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


# ---------- 2-4. arah, lokasi, pemicu ----------
def setup(c):
    """Return (order | None, alasan)."""
    x, prev, a, closes = c[-1], c[-2], atr(c), [k["c"] for k in c]
    e20, e50, mean = ema(closes, 20), ema(closes, 50), session_mean(c)
    s = 1 if e20 > e50 and x["c"] > mean else -1 if e20 < e50 and x["c"] < mean else 0
    if not s:
        return None, "arah mikro belum jelas"

    ext = (lambda k: k["l"]) if s == 1 else (lambda k: k["h"])      # sisi pullback
    far = (lambda k: k["h"]) if s == 1 else (lambda k: k["l"])
    touch = min(ext(k) * s for k in c[-3:]) * s                     # titik pullback terdalam
    zones = []
    if abs(touch - e20) <= 0.4 * a:
        zones.append("pullback ke EMA20")
    w = c[-60:]
    for i in range(2, len(w) - 4):
        near = w[i - 2:i + 3]
        sup = ext(w[i]) * s == min(ext(k) * s for k in near)
        if sup and abs(touch - ext(w[i])) <= 0.3 * a:
            zones.append("micro S/R")
            break
    for i in range(len(w) - 30, len(w) - 8):
        near = w[i - 2:i + 3]
        level = far(w[i])
        if far(w[i]) * s == max(far(k) * s for k in near) and abs(touch - level) <= 0.3 * a \
                and any((k["c"] - level) * s > 0 for k in w[i + 3:-3]):
            zones.append("break and retest")
            break
    for y, z in zip(c[-25:-4], c[-24:-3]):
        if (y["o"] - y["c"]) * s > 0 and (z["c"] - z["o"]) * s > a and y["l"] - 0.2 * a <= touch <= y["h"] + 0.2 * a:
            zones.append("order block")
            break
    if not zones:
        return None, "harga belum di lokasi eksekusi"

    rng = x["h"] - x["l"]
    if rng > 1.5 * a:
        return None, "candle impulsif, tidak dikejar"
    wick = (min(x["o"], x["c"]) - x["l"]) if s == 1 else (x["h"] - max(x["o"], x["c"]))
    reject = rng > 0 and wick >= 0.45 * rng and (x["c"] - (x["h"] + x["l"]) / 2) * s > 0
    r, r_old = rsi(c), rsi(c[:-1])
    turn = (r_old < 35 <= r) if s == 1 else (r_old > 65 >= r)
    engulf = (x["c"] - x["o"]) * s > 0 and (x["c"] - prev["o"]) * s > 0 and (prev["c"] - prev["o"]) * s < 0
    trig = [n for n, ok in (("rejection candle", reject), ("RSI keluar area ekstrem", turn),
                            ("engulfing searah", engulf)) if ok]
    if not trig:
        return None, "belum ada candle konfirmasi"

    entry = x["c"]
    risk = (entry - (touch - s * 0.2 * a)) * s
    if risk > SL_MAX * PIP:
        return None, "SL terlalu jauh"
    risk = max(risk, SL_MIN * PIP)
    lot = int(EQUITY * RISK_PCT / 100 / ((risk / PIP + SPREAD) * 10) * 100) / 100
    return {"s": s, "type": "BUY" if s == 1 else "SELL", "t": x["t"], "entry": round(entry, 2), "risk": risk,
            "sl": round(entry - s * risk, 2), "tp1": round(entry + s * risk * RR1, 2),
            "tp2": round(entry + s * risk * RR2, 2), "lot": lot, "status": "OPEN",
            "why": (f"EMA20/50 dan rata-rata sesi searah; {', '.join(dict.fromkeys(zones))}; "
                    f"{', '.join(trig)} (RSI {r:.0f})")}, "OK"


def track(o, x):
    """Return hasil R jika posisi selesai."""
    s, cost = o["s"], SPREAD / (o["risk"] / PIP)
    worst, best = (x["l"], x["h"]) if s == 1 else (x["h"], x["l"])
    if o["status"] == "OPEN":
        if (worst - o["sl"]) * s <= 0:
            o["status"] = "SL"
            return -1 - cost
        if (best - o["tp1"]) * s >= 0:
            o["status"] = "TP1"
    elif (worst - o["entry"]) * s <= 0:
        o["status"] = "BE"
        return 0.5 * RR1 - cost
    if o["status"] == "TP1" and (best - o["tp2"]) * s >= 0:
        o["status"] = "TP2"
        return 0.5 * (RR1 + RR2) - cost
    if x["t"] - o["t"] >= 12 * 300:                     # scalping: maksimal 1 jam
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
        ax.set_title(f"SCALPING | {o['type']} XAUUSD M5")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=110)
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("[CHART]", ex)
        return None


def signal_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"⚡ SINYAL MASUK\nMode : Scalping\n{o['type']} XAUUSD M5\n🟡 Entry: ±{o['entry']:.2f}\n"
            f"🔴 SL: {o['sl']:.2f}\n🟢 TP1: {o['tp1']:.2f} (tutup 50%)\n🟢 TP2: {o['tp2']:.2f}\n"
            f"Lot: {lot}\nAlasan: {o['why']}\n"
            "⛔ Jangan entry jika spread >5 pips atau harga sudah jauh >5 pips.\n"
            f"Candle tutup {wib(o['t'] + 300)}, dikirim {wib(now)}\n⚠️ DEMO dulu: belum terbukti.")


def follow_up(o, c):
    head = f"Mode : Scalping\n{o['type']} @ {o['entry']:.2f}: "
    closes = [x["c"] for x in c]
    same = (ema(closes, 20) - ema(closes, 50)) * o["s"] > 0 and (closes[-1] - ema(closes, 20)) * o["s"] > 0
    return head + {
        "SL": f"⛔ kena SL {o['sl']:.2f}. Harga menembus titik pullback.\nJangan Entry, tunggu sinyal baru.",
        "TP1": (f"🎯 kena TP1 {o['tp1']:.2f}. Geser SL ke entry.\n"
                + ("✅ LANJUT sisa 50%: arah mikro masih searah." if same
                   else "💰 TUTUP KEUNTUNGAN: dorongan mikro melemah.")),
        "TP2": f"🎯 kena TP2 {o['tp2']:.2f}.\n💰 TUTUP KEUNTUNGAN: target akhir tercapai.",
        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
        "TIME": f"⏱️ 1 jam habis. Tutup di ±{closes[-1]:.2f}."}[o["status"]]


def score(st):
    return f"📊 {st['day']} | Win (TP1): {st['win']} | Lose (SL): {st['lose']}"


def new_day(st, now):
    """Hari baru dimulai 05:00 WIB: kirim rekap kemarin lalu reset."""
    day = datetime.fromtimestamp(now - 5 * 3600, WIB).strftime("%F")
    if st.get("day") != day:
        if st.get("day") and "win" in st:
            telegram("REKAP HARIAN\n" + score(st))
        st.update(day=day, win=0, lose=0)


def tick(st, c, events, now):
    o = st.get("pos")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + 300)                    # hasil masuk ke hari kejadiannya
                if before == "OPEN" and o["status"] in ("TP1", "TP2"):
                    st["win"] += 1
                elif o["status"] == "SL":
                    st["lose"] += 1
                telegram(follow_up(o, c) + "\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["wait"] = x["t"] + 300 + 600          # jeda 10 menit
                st["pos"] = o = None
                break
    st["last"] = c[-1]["t"]
    new_day(st, now)
    if o or now - (c[-1]["t"] + 300) > 600 or now < st.get("wait", 0):
        return
    block = guard(c, now, events)
    new, why = (None, "guard: " + block) if block else setup(c)
    if new:                                              # order flow menentukan eksekusi
        try:
            ok, note = flow_ok(fetch_flow(), new)
        except Exception as ex:
            ok, note = False, f"data order flow gagal ({type(ex).__name__} {getattr(ex, 'code', '')})"
        why = ("OK, " if ok else "order flow menolak: ") + note
        new = {**new, "why": new["why"] + f"\nOrder flow (PAXG Binance): {note}"} if ok else None
    print(wib(now), why)
    if new:
        st["pos"] = new
        telegram(signal_message(new, time.time()))           # teks dulu
        png = chart(new, c)
        if png:
            telegram("Grafik sinyal (Mode : Scalping)", png, silent=True)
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
            slot = int(now // 300) * 300 - 300               # candle terakhir yang sudah tutup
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
                    time.sleep(10)                            # hemat kuota API
        except Exception as ex:
            print("[ERROR]", type(ex).__name__, ex)
            if loop:
                time.sleep(30)
        if not loop:
            return
        time.sleep(1)


def backtest():
    c = history()
    cut = c[int(len(c) * 0.7)]["t"]
    o, wait, res = None, 0, []
    for i in range(300, len(c)):
        x = c[i]
        if o:
            r = track(o, x)
            if r is not None:
                res.append((o["t"], r))
                if o["status"] == "SL":
                    wait = x["t"] + 900
                o = None
        w = c[i - 299:i + 1]
        if not o and x["t"] + 300 >= wait and not guard(w, x["t"] + 300):
            o, _ = setup(w)

    def stats(r):
        return f"{len(r)} trade, winrate {sum(v > 0 for v in r) / len(r):.0%}, total {sum(r):+.1f}R" if r else "0 trade"
    days = len({(x["t"] + 2 * 3600) // 86400 for x in c})
    telegram(f"BACKTEST SCALPING {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)\n"
             f"Latih: {stats([r for t, r in res if t < cut])}\nUJI: {stats([r for t, r in res if t >= cut])}\n"
             f"Rata-rata ±{len(res) / days:.1f} trade per hari")


# ---------- order flow: PAXG/USDT Binance (token emas), BUKAN XAUUSD/COMEX ----------
FLOW_URL = "https://data-api.binance.vision/api/v3/klines"
FLOW_MIN = 0.10                        # delta minimal 10% dari volume 3 candle terakhir


def fetch_flow(limit=10, end=None):
    """{waktu_buka: (delta, volume)}; delta = volume beli agresif - jual agresif."""
    q = {"symbol": "PAXGUSDT", "interval": "5m", "limit": limit, **({"endTime": end * 1000} if end else {})}
    rows = json.loads(http(FLOW_URL + "?" + urllib.parse.urlencode(q)))
    return {k[0] // 1000: (2 * float(k[9]) - float(k[5]), float(k[5])) for k in rows}


def flow_ok(flow, o):
    """Candle pemicu dan jumlah 3 candle terakhir harus searah. Return (lolos, keterangan)."""
    last = [flow.get(o["t"] - 300 * i) for i in range(3)]
    if None in last:
        return False, "data order flow belum lengkap"
    vol = sum(v for _, v in last)
    ratio = sum(d for d, _ in last) / vol if vol else 0
    ok = last[0][0] * o["s"] > 0 and ratio * o["s"] >= FLOW_MIN
    return ok, f"delta candle {last[0][0]:+.2f} PAXG, delta 3 candle {ratio:+.0%} dari volume"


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
    flow = flow_history(c[0]["t"], c[-1]["t"])
    cut = c[int(len(c) * 0.7)]["t"]
    out = [f"UJI ORDER FLOW {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for name, use in (("Tanpa order flow", False), ("Dengan order flow (dipakai live)", True)):
        o, wait, res = None, 0, []
        for i in range(300, len(c)):
            x = c[i]
            if o:
                r = track(o, x)
                if r is not None:
                    res.append((o["t"], r))
                    if o["status"] == "SL":
                        wait = x["t"] + 900
                    o = None
            w = c[i - 299:i + 1]
            if not o and x["t"] + 300 >= wait and not guard(w, x["t"] + 300):
                new, _ = setup(w)
                if new and (not use or flow_ok(flow, new)[0]):
                    o = new
        out.append(f"\n{name}")
        for label, part in (("Latih", [r for t, r in res if t < cut]), ("UJI", [r for t, r in res if t >= cut])):
            out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                       f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


if __name__ == "__main__":
    if "--backtest" in sys.argv:
        backtest()
    elif "--orderflow" in sys.argv:
        orderflow_test()
    elif "--test" in sys.argv:
        c = fetch_candles()
        telegram(f"✅ Tes: data masuk, XAUUSD {c[-1]['c']:.2f}\nStatus guard: {guard(c, time.time()) or 'lolos'}\n"
                 f"Status setup: {setup(c)[1]}")
        try:
            f = fetch_flow()
            d, v = f[max(f)]
            telegram(f"✅ Order flow PAXG masuk: delta {d:+.2f} dari volume {v:.2f} (candle {wib(max(f))})")
        except Exception as ex:
            telegram(f"❌ Order flow gagal: {type(ex).__name__} {getattr(ex, 'code', '')}. "
                     "Selama ini gagal, tidak ada sinyal.")
    else:
        run("--loop" in sys.argv)
