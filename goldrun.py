#!/usr/bin/env python3
"""Gold Run: XAUUSD Breakout sesi (entry M5, analisis M15 & M30), 5 agen berbasis aturan.
Mode: --once (cron) | --test | --backtest
Env : TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS, ACCOUNT_EQUITY
"""
import io, json, os, sys, time, uuid, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

PIP = 0.10
EQUITY = float(os.getenv("ACCOUNT_EQUITY") or "1000")
RISK_PCT = 0.5
SPREAD = float(os.getenv("SPREAD_PIPS") or "4.0")
RR1, RR2 = 1.5, 2.5            # TP1 tutup 50%, sisanya ke TP2 dengan SL di entry
FILTER_AGEN3 = 2               # Agen 4 wajib skor Agen 3 minimal ini (0 = mati)
NEWS_BLOCK = False             # True = Agen 4 menolak entry saat news
GATE_TREND = True              # Agen 4 menolak entry yang melawan tren M15/M30
SESI = {"Asia": 7, "London": 14, "New York": 19}
WIB = timezone(timedelta(hours=7))
STATE = Path("state.json")
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def http(url, data=None, headers=None):
    h = {"User-Agent": "Mozilla/5.0 GoldRun", **(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=20) as r:
        return r.read()


def wib(ts):
    return datetime.fromtimestamp(ts, WIB).strftime("%d/%m %H:%M WIB")


def market_day(ts):                       # hari pasar dimulai 05:00 WIB
    return datetime.fromtimestamp(ts - 5 * 3600, WIB).strftime("%F")


def fetch_candles(size=1500, end=None):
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


def bars(c, sec):
    """Gabungkan M5 menjadi M15/M30; hanya candle yang sudah lengkap."""
    out = []
    for x in c:
        k = x["t"] // sec
        if out and out[-1]["k"] == k:
            b = out[-1]
            b["h"], b["l"], b["c"] = max(b["h"], x["h"]), min(b["l"], x["l"]), x["c"]
        else:
            out.append({"k": k, "o": x["o"], "h": x["h"], "l": x["l"], "c": x["c"]})
    if out and (c[-1]["t"] + 300) % sec:
        out.pop()
    return out


def ema(v, n):
    k, e = 2 / (n + 1), v[0]
    for x in v[1:]:
        e += k * (x - e)
    return e


def atr(c, n=14):
    tr = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"]))
          for a, b in zip(c[-n - 1:-1], c[-n:])]
    return sum(tr) / max(len(tr), 1)


def pivots(c):
    """Swing berurutan: [(harga, 'H'/'L'), ...]."""
    out = []
    for i in range(2, len(c) - 2):
        near = c[i - 2:i + 3]
        for key, kind, fn in (("h", "H", max), ("l", "L", min)):
            if c[i][key] == fn(x[key] for x in near):
                if out and out[-1][1] == kind:
                    out[-1] = (fn(out[-1][0], c[i][key]), kind)
                else:
                    out.append((c[i][key], kind))
    return out


# ---------- AGEN 1: kondisi market ----------
def agen_market(c):
    res = {}
    for name, sec in (("M15", 900), ("M30", 1800)):
        closes = [x["c"] for x in bars(c[-1500:], sec)]
        a, b = ema(closes, 20), ema(closes, 50)
        res[name] = "NAIK" if closes[-1] > b and a > b else "TURUN" if closes[-1] < b and a < b else "SIDEWAYS"
    res["atr"] = atr(c[-30:]) / PIP
    return res


# ---------- AGEN 2: news ----------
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
    return [{"t": datetime.fromisoformat(e["date"]).timestamp(), "title": e["title"], "impact": e["impact"]}
            for e in old["data"] if e.get("country") == "USD"]


def news_block(events, now):
    for e in events:
        gap = 900 if e["impact"] == "High" else 300
        if e["t"] - gap <= now <= e["t"] + gap:
            return f"{e['title']} ({e['impact']}) {wib(e['t'])}"
    return None


# ---------- AGEN 3: S/R, pola N, Fibonacci, order block ----------
def agen_strategi(c, s):
    w = c[-1500:]
    m15, m30, p = bars(w, 900)[-100:], bars(w, 1800)[-80:], c[-1]["c"]
    pv15, pv30 = pivots(m15), pivots(m30)
    sup = max((v for v, k in pv15 if k == "L" and v < p), default=min(x["l"] for x in m15))
    res = min((v for v, k in pv15 if k == "H" and v > p), default=max(x["h"] for x in m15))
    a = atr(m15)
    opposite = res if s == 1 else sup
    room = (opposite - p) * s
    n_ok = False
    if len(pv15) >= 3:
        (x, _), (y, _), (z, k) = pv15[-3:]
        n_ok = k == ("L" if s == 1 else "H") and (z - x) * s > 0 and (p - z) * s > 0
    fib_note, fib_ok = "belum ada swing", False
    if len(pv30) >= 2:
        lo, hi = sorted((pv30[-1][0], pv30[-2][0]))
        if hi > lo:
            depth = (hi - p) / (hi - lo) if s == 1 else (p - lo) / (hi - lo)
            if depth < 0:
                fib_note, fib_ok = "break swing M30", True
            elif 0.382 <= depth <= 0.618:
                fib_note, fib_ok = f"retest fibo {depth:.2f}", True
            else:
                fib_note = f"posisi fibo {depth:.2f}"
    ob = None
    for x, y in zip(m15[-40:-1], m15[-39:]):
        if (x["o"] - x["c"]) * s > 0 and (y["c"] - y["o"]) * s > a:
            ob = (x["l"], x["h"])
    ob_ok = bool(ob) and 0 <= (p - (ob[1] if s == 1 else ob[0])) * s <= 2 * a
    checks = {f"S/R M15: ruang {max(room, 0) / PIP:.0f} pips": room > a or room <= 0,
              "Pola N M15": n_ok, f"Fibonacci M30: {fib_note}": fib_ok,
              "Order block M15 " + (f"{ob[0]:.2f}-{ob[1]:.2f}" if ob else "tidak ada"): ob_ok}
    return {"support": round(sup, 2), "resistance": round(res, 2), "score": sum(checks.values()),
            "notes": "\n".join(f"{'✅' if v else '❌'} {k}" for k, v in checks.items())}


# ---------- AGEN 4: entry, SL, TP1, TP2 ----------
def agen_entry(c, now):
    """Close M5 pertama yang keluar range 1 jam pertama sesi (maks 3 jam setelahnya)."""
    last = c[-1]
    local = last["t"] + 7 * 3600
    for name, h in SESI.items():
        sec = local % 86400 - h * 3600
        if not 3600 <= sec < 4 * 3600 or now - (last["t"] + 300) > 600:
            continue
        start = last["t"] - sec
        box = [x for x in c[-60:] if start <= x["t"] < start + 3600]
        if len(box) < 12:
            return None
        hi, lo = max(x["h"] for x in box), min(x["l"] for x in box)
        out = [x for x in c[-60:] if x["t"] >= start + 3600 and not lo <= x["c"] <= hi]
        if not out or out[0]["t"] != last["t"]:
            return None
        s = 1 if last["c"] > hi else -1
        e = last["c"]
        risk = min(max(hi - lo, 40 * PIP), 150 * PIP)
        info = agen_strategi(c, s)
        return {"s": s, "type": "BUY" if s == 1 else "SELL", "session": name, "key": str(start),
                "t": last["t"], "entry": round(e, 2), "risk": risk, "sl": round(e - s * risk, 2),
                "tp1": round(e + s * risk * RR1, 2), "tp2": round(e + s * risk * RR2, 2),
                "lot": int(EQUITY * RISK_PCT / 100 / ((risk / PIP + SPREAD) * 10) * 100) / 100,
                "status": "OPEN", "range": [round(lo, 2), round(hi, 2)], **info}
    return None


def track(o, x):
    """OPEN -> TP1 -> TP2/BE, atau SL/TIME. Return hasil R jika selesai, selain itu None."""
    s = o["s"]
    worst, best = (x["l"], x["h"]) if s == 1 else (x["h"], x["l"])
    cost = SPREAD / (o["risk"] / PIP)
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
        return 0.5 * RR1 + 0.5 * RR2 - cost
    if x["t"] - o["t"] >= 48 * 300:
        now_r = (x["c"] - o["entry"]) * s / o["risk"]
        r = now_r if o["status"] == "OPEN" else 0.5 * RR1 + 0.5 * now_r
        o["status"] = "TIME"
        return r - cost
    return None


def agen4_tolak(o, c):
    """Keputusan Agen 4 dari Agen 1 dan 3 (Agen 2/news dicek saat live). None = disetujui."""
    if GATE_TREND:
        m, against = agen_market(c), "TURUN" if o["s"] == 1 else "NAIK"
        if against in (m["M15"], m["M30"]):
            return f"Agen 1: melawan tren (M15 {m['M15']}, M30 {m['M30']})"
    if o["score"] < FILTER_AGEN3:
        return f"Agen 3: skor {o['score']}/4 kurang dari {FILTER_AGEN3}"
    return None


# ---------- AGEN 5: rekap harian ----------
def rekap(day, results):
    win, loss = sum(r > 0 for r in results), sum(r <= 0 for r in results)
    rate = f"{win / len(results):.0%}" if results else "-"
    return (f"📊 Agen 5 | Rekap {day}\nWin: {win} | Lose: {loss} | Winrate: {rate}\n"
            f"Total: {sum(results):+.2f}R (perkiraan dari data bot, bukan akun HFM)")


def telegram(text, png=None, silent=False):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    for chat in filter(None, os.getenv("TELEGRAM_CHAT_IDS", "").split(",")):
        base = f"https://api.telegram.org/bot{token}/"
        try:
            msg = {"chat_id": chat.strip(), "text": text, **({"disable_notification": "true"} if silent else {})}
            http(base + "sendMessage", urllib.parse.urlencode(msg).encode())   # teks dulu, paling cepat
            if png:                                   # gambar menyusul
                b = uuid.uuid4().hex
                body = (f'--{b}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{chat.strip()}\r\n'
                        f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="s.png"\r\n'
                        "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{b}--\r\n".encode()
                http(base + "sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={b}"})
        except Exception as ex:
            print("[TELEGRAM]", type(ex).__name__, getattr(ex, "code", ""))
    print(text)


def chart(o, c, title=""):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(7.2, 8))
        for i, x in enumerate(c[-60:]):
            col = "#26a69a" if x["c"] >= x["o"] else "#ef5350"
            ax.vlines(i, x["l"], x["h"], color=col, lw=1)
            ax.vlines(i, min(x["o"], x["c"]), max(x["o"], x["c"]), color=col, lw=4)
        ax.axhspan(*o["range"], color="grey", alpha=.15)
        for key, col in (("entry", "orange"), ("sl", "red"), ("tp1", "green"), ("tp2", "green"),
                         ("support", "blue"), ("resistance", "purple")):
            side = 1 if key in ("support", "resistance") else 61
            ax.axhline(o[key], color=col, lw=1, ls=":" if side == 1 else "--")
            ax.text(side, o[key], f"{key.upper()} {o[key]:.2f}", fontsize=8, va="center",
                    color="white", bbox={"fc": col, "ec": "none", "pad": 2})
        ax.set_xlim(-1, 78)
        ax.set_xticks([])
        ax.yaxis.tick_right()
        ax.set_title(f"{title}Mode : Breakout | {o['type']} XAUUSD M5 | {wib(o['t'] + 300)}")
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=120)
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("[CHART]", ex)
        return None


def signal_message(o, m):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"🚀 SINYAL MASUK\nMode : Breakout\n📌 SINYAL #{o.get('no', 1)}: {o['type']} XAUUSD (sesi {o['session']})\n"
            f"🟡 Entry sekarang: ±{o['entry']:.2f}\n🔴 SL: {o['sl']:.2f}\n🟢 TP1: {o['tp1']:.2f} (tutup 50%)\n"
            f"🟢 TP2: {o['tp2']:.2f}\nLot: {lot} (bagi 2 jika bisa)\n\n"
            f"Agen 1: M15 {m['M15']}, M30 {m['M30']}, ATR M5 {m['atr']:.0f} pips\n"
            f"Agen 3 (skor {o['score']}/4):\n{o['notes']}\n"
            f"Range sesi: {o['range'][0]:.2f} - {o['range'][1]:.2f}\n"
            "Agen 4: ENTRY DISETUJUI\n\n"
            "⛔ Jangan entry jika harga sudah jauh >10 pips dari entry, atau spread >5 pips.\n"
            "⚠️ DEMO dulu: strategi belum terbukti.")


def tp2_odds(c):
    """Dari data lalu: setelah TP1, seberapa sering sampai TP2."""
    hit = total = 0
    o, done = None, None
    for i in range(1500, len(c)):
        if o:
            r = track(o, c[i])
            if r is not None:
                if o["status"] != "SL" and o.pop("was_tp1", o["status"] in ("TP2", "BE")):
                    total += 1
                    hit += o["status"] == "TP2"
                o = None
            elif o["status"] == "TP1":
                o["was_tp1"] = True
        if not o:
            new = agen_entry(c[i - 1499:i + 1], c[i]["t"] + 300)
            if new and new["key"] != done:
                done = new["key"]
                o = None if agen4_tolak(new, c[i - 1499:i + 1]) else new
    return hit, total


def follow_up(o, c, result):
    head = f"Mode : Breakout\nSinyal #{o.get('no', 1)} {o['type']} @ {o['entry']:.2f}: "
    m = agen_market(c)
    trend = f"M15 {m['M15']}, M30 {m['M30']}"
    same = m["M15"] == m["M30"] == ("NAIK" if o["s"] == 1 else "TURUN")
    if o["status"] == "SL":
        return head + (f"⛔ kena SL {o['sl']:.2f}.\nAlasan: breakout gagal, harga berbalik ({trend}).\n"
                       "⛔ Jangan Entry, tunggu sinyal masuk lagi.")
    if o["status"] == "TP1":
        try:
            hit, n = tp2_odds(fetch_candles(5000))
        except Exception as ex:
            print("[ODDS]", ex)
            hit, n = 0, 0
        chance = f"{hit / n:.0%} ({hit}/{n}{', sampel kecil' if n < 30 else ''})" if n else "belum diketahui"
        advice = (f"✅ LANJUT sisa 50% ke TP2. Alasan: tren searah ({trend})." if same else
                  f"💰 TUTUP KEUNTUNGAN. Alasan: tren belum searah ({trend}).")
        return head + (f"🎯 kena TP1 {o['tp1']:.2f}.\nPeluang historis sampai TP2: {chance}\n{advice}\n"
                       "Jika lanjut, geser SL ke entry.")
    if o["status"] == "TP2":
        return head + f"🎯 kena TP2 {o['tp2']:.2f}.\n💰 TUTUP KEUNTUNGAN. Alasan: target akhir tercapai."
    if o["status"] == "BE":
        return head + f"➖ sisa posisi kembali ke entry setelah TP1. Tutup. ({trend})"
    return head + f"⏱️ 4 jam habis, tutup posisi di ±{c[-1]['c']:.2f} ({result:+.2f}R)."


def save(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(STATE)


def once():
    time.sleep(max(0, 3 - time.time() % 300))
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = time.time()
    try:
        events = load_news()
    except Exception as ex:
        print("[NEWS]", ex)
        events = []
        if now - st.get("news_warn", 0) > 3600:
            st["news_warn"] = now
            telegram("⚠️ Agen 2: kalender news gagal dimuat, filter news tidak aktif.")
    day = market_day(now)
    for k, v in (("results", []), ("no", 0), ("alerted", [])):
        st.setdefault(k, v)           # aman untuk state.json versi lama
    if st.get("day") != day:                      # Agen 5: rekap lalu reset
        if st.get("day"):
            telegram(rekap(st["day"], st.get("results", [])))
        st.update(day=day, results=[], no=0, alerted=[])
    for e in events:
        key = f"{e['t']}{e['title']}"
        if 0 < e["t"] - now <= 360 and key not in st["alerted"]:
            st["alerted"].append(key)
            telegram(f"⚠️ Agen 2 | {int((e['t'] - now) // 60)} menit lagi: {e['title']} "
                     f"(USD, {e['impact']}) {wib(e['t'])}\nSinyal tidak diblokir. Hati-hati: amankan posisi.")
    save(st)
    slot = int(now // 300) * 300 - 300
    for _ in range(5):
        c = fetch_candles()
        if c and c[-1]["t"] >= slot:
            break
        time.sleep(5)
    if not c or c[-1]["t"] <= st.get("last", 0) or len(c) < 700:
        return
    o = st.get("trade")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                telegram(follow_up(o, c, r or 0))
            if r is not None:
                st["results"].append(r)
                st["trade"] = o = None
                break
    st["last"] = c[-1]["t"]
    m, block = agen_market(c), news_block(events, now)
    if not o:
        new = agen_entry(c, now)
        if new and new["key"] != st.get("done"):
            st["done"] = new["key"]
            why = f"Agen 2: ada news {block}" if block and NEWS_BLOCK else agen4_tolak(new, c)
            if why:
                telegram(f"Mode : Breakout\n⛔ Agen 4 menolak {new['type']} ±{new['entry']:.2f}\n{why}")
            else:
                st["no"] += 1
                new["no"] = st["no"]
                st["trade"] = new
                warn = (f"⚠️ RISIKO NEWS: {block}. Spread bisa melebar dan harga bisa melompati SL.\n\n"
                        if block else "")
                telegram(warn + signal_message(new, m))   # kirim dulu, gambar dibuat sesudahnya
                png = chart(new, c)
                if png:
                    telegram(f"Grafik sinyal #{new['no']} (Mode : Breakout)", png, silent=True)
    if now - (c[-1]["t"] + 300) <= 600:
        info = agen_strategi(c, 1 if m["M30"] != "TURUN" else -1)
        telegram(f"ℹ️ Agen 1 | {wib(now)}\nHarga {c[-1]['c']:.2f} | M15 {m['M15']} | M30 {m['M30']}\n"
                 f"Support {info['support']:.2f} | Resistance {info['resistance']:.2f}", silent=True)
    save(st)


def stats(r):
    if not r:
        return "0 trade"
    return f"{len(r)} trade, winrate {sum(x > 0 for x in r) / len(r):.0%}, total {sum(r):+.1f}R"


def backtest():
    global FILTER_AGEN3, GATE_TREND
    c = history()
    cut = c[int(len(c) * 0.7)]["t"]
    out = [f"UJI AGEN 4 {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for name, trend, need in (("Tanpa filter", False, 0), ("Tren Agen 1", True, 0),
                              ("Tren + Agen 3 min 2 (dipakai live)", True, 2)):
        GATE_TREND, FILTER_AGEN3, o, done, res = trend, need, None, None, []
        for i in range(1500, len(c)):
            if o:
                r = track(o, c[i])
                if r is not None:
                    res.append((o["t"], r))
                    o = None
            if not o:
                new = agen_entry(c[i - 1499:i + 1], c[i]["t"] + 300)
                if new and new["key"] != done:
                    done = new["key"]
                    o = None if agen4_tolak(new, c[i - 1499:i + 1]) else new
        out += [f"\n{name}", "Latih: " + stats([r for t, r in res if t < cut]),
                "UJI: " + stats([r for t, r in res if t >= cut])]
    telegram("\n".join(out))


def backtest_2hari():
    c = fetch_candles(5000)
    days = sorted({market_day(x["t"]) for x in c})[-2:]
    o, done, rows = None, None, []
    for i in range(1500, len(c)):
        if o:
            r = track(o, c[i])
            if r is not None:
                o["r"], o = r, None
        if not o:
            new = agen_entry(c[i - 1499:i + 1], c[i]["t"] + 300)
            if new and new["key"] != done:
                done = new["key"]
                if agen4_tolak(new, c[i - 1499:i + 1]):
                    continue
                o = new
                if market_day(new["t"]) in days:
                    rows.append(new)
    out = ["BACKTEST 2 HARI (tanpa filter news)"]
    for d in days:
        out.append(f"\n📅 {d}")
        day_rows = [x for x in rows if market_day(x["t"]) == d]
        for x in day_rows:
            res = f"{x['status']} {x['r']:+.2f}R" if "r" in x else "masih terbuka"
            out.append(f"{wib(x['t'] + 300)[6:11]} {x['session']} {x['type']} {x['entry']:.2f} → {res}")
        if not day_rows:
            out.append("tidak ada sinyal")
    closed = [x["r"] for x in rows if "r" in x]
    out.append("\nTotal: " + stats(closed))
    telegram("\n".join(out))


def test():
    c = fetch_candles()
    s = 1
    p, info = c[-1]["c"], agen_strategi(c, s)
    demo = {"s": s, "type": "BUY", "session": "CONTOH", "t": c[-1]["t"], "entry": p, "sl": p - 6,
            "tp1": p + 9, "tp2": p + 15, "range": [p - 6, p], "lot": 0.01, **info}
    telegram("CONTOH, BUKAN SINYAL\n" + signal_message(demo, agen_market(c)), chart(demo, c, "CONTOH | "))


if __name__ == "__main__":
    if "--backtest" in sys.argv:
        backtest()
    elif "--hari2" in sys.argv:
        backtest_2hari()
    elif "--test" in sys.argv:
        test()
    else:
        once()
