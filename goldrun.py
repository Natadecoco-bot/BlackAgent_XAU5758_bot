#!/usr/bin/env python3
"""Gold Run Pro: scalping XAUUSD M5. PAPER ONLY.
GitHub Actions: python goldrun.py --once (sekali jalan)
Server:  python goldrun.py       (terus-menerus)
Uji:      python goldrun.py --backtest
Env: TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS
"""
import io, json, os, sys, time, uuid, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

PIP = 0.10                     # 1 pip = 0.10 USD
EQUITY = float(os.getenv("ACCOUNT_EQUITY") or "1000")
RISK_PCT = 0.5
RR = 0.7                        # TP1 mode Scalping
RR_BO = 1.5                     # TP mode Breakout
SL_MIN, SL_MAX = 25, 60        # pips
SPREAD = float(os.getenv("SPREAD_PIPS") or "4.0")
EXPIRY = 3                     # order hangus setelah 3 candle (15 menit)
MAX_LOSS_DAY = 0               # 0 = tanpa batas; isi 3 untuk mengaktifkan lagi
MIN_VOTES = 3                  # dari 5 agen teknikal
WIB = timezone(timedelta(hours=7))
STATE = Path("state.json")
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def http(url, data=None, headers=None):
    h = {"User-Agent": "Mozilla/5.0 GoldRun", **(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=20) as r:
        return r.read()


def wib(ts):
    return datetime.fromtimestamp(ts, WIB).strftime("%d/%m %H:%M WIB")


# ---------------- data & indikator ----------------
def fetch_candles(size=1500, end=None):
    q = urllib.parse.urlencode({"symbol": "XAU/USD", "interval": "5min", "outputsize": size,
                                "timezone": "UTC", "apikey": os.environ["TWELVEDATA_API_KEY"],
                                **({"end_date": end} if end else {})})
    d = json.loads(http("https://api.twelvedata.com/time_series?" + q))
    if "values" not in d:
        raise RuntimeError(d.get("message", "data kosong"))
    out = []
    for r in reversed(d["values"]):
        t = int(datetime.fromisoformat(r["datetime"]).replace(tzinfo=timezone.utc).timestamp())
        if t + 300 <= time.time():           # hanya candle yang sudah tutup
            out.append({"t": t, **{k[0]: float(r[k]) for k in ("open", "high", "low", "close")}})
    return out


def ema(v, n):
    k, e = 2 / (n + 1), v[0]
    for x in v[1:]:
        e += k * (x - e)
    return e


def resample(c, sec):
    b = {}
    for x in c:
        b[x["t"] // sec] = x["c"]
    return list(b.values())


def atr(c, n=14):
    tr = [max(b["h"] - b["l"], abs(b["h"] - a["c"]), abs(b["l"] - a["c"]))
          for a, b in zip(c[-n - 1:-1], c[-n:])]
    return sum(tr) / len(tr)


def rsi(c, n=14):
    d = [b["c"] - a["c"] for a, b in zip(c[-n - 1:-1], c[-n:])]
    up, dn = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    return 50.0 if up + dn == 0 else 100 * up / (up + dn)


def swings(c, key, fn):
    return [c[i][key] for i in range(2, len(c) - 2)
            if c[i][key] == fn(x[key] for x in c[i - 2:i + 3])]


# ---------------- 9 agen ----------------
def analyze(c, losses=0, news_block=None, now=None):
    """Return (order | None, laporan agen)."""
    now = now or c[-1]["t"] + 300
    rep = []

    def stop(name, why):
        rep.append(f"{name}: STOP, {why}")
        return None, rep

    if len(c) < 700:
        return stop("1 Data", "candle kurang")
    if now - (c[-1]["t"] + 300) > 600:
        return stop("1 Data", "data basi / pasar tutup")
    if news_block:
        return stop("2 News", news_block)
    hm = datetime.fromtimestamp(now, WIB).strftime("%H:%M")
    if "03:45" <= hm < "06:15":
        return stop("3 Sesi", "jam break, spread melebar")
    a, p, last = atr(c), c[-1]["c"], c[-1]
    if not 8 * PIP <= a <= 80 * PIP:
        return stop("3 Volatilitas", f"ATR {a / PIP:.0f} pips di luar batas")
    if MAX_LOSS_DAY and losses >= MAX_LOSS_DAY:
        return stop("8 Risiko", "batas rugi harian tercapai")

    closes = [x["c"] for x in c]
    m15, h1 = resample(c, 900), resample(c, 3600)
    up = m15[-1] > ema(m15, 50) and h1[-1] > ema(h1, 50)
    down = m15[-1] < ema(m15, 50) and h1[-1] < ema(h1, 50)
    if not (up or down):
        return stop("4 Tren", "M15 dan H1 tidak searah")
    s = 1 if up else -1
    side = "BUY" if up else "SELL"

    hist = c[-60:]
    lows, highs = swings(hist, "l", min), swings(hist, "h", max)
    levels = [x for x in (lows if up else highs) if 0 < (p - x) * s <= 1.2 * a]
    e21 = ema(closes[-150:], 21)
    if 0 < (p - e21) * s <= 1.2 * a:
        levels.append(e21)
    entry = (max(levels) if up else min(levels)) if levels else p - s * 0.4 * a
    if (p - entry) * s < 0.15 * a:
        entry = p - s * 0.15 * a

    prior = c[-23:-3]
    ext = min(x["l"] for x in prior) if up else max(x["h"] for x in prior)
    sweep = any((ext - (x["l"] if up else x["h"])) * s > 0 and (x["c"] - ext) * s > 0 for x in c[-3:])
    ob = any((x["o"] - x["c"]) * s > 0 and (y["c"] - y["o"]) * s > a
             and abs(entry - x["o"]) <= a for x, y in zip(c[-20:-1], c[-19:]))
    r = rsi(c)
    votes = {
        "4 Tren M15+H1": True,
        "5 Level S/R atau EMA21": bool(levels),
        "6 Likuiditas sweep / order block": sweep or ob,
        "7 Momentum EMA9/21": (ema(closes[-100:], 9) - ema(closes[-150:], 21)) * s > 0,
        "7b RSI tidak jenuh": (40 <= r <= 68) if up else (32 <= r <= 60),
    }
    rep += [f"{k}: {'✅' if v else '❌'}" for k, v in votes.items()]
    n = sum(votes.values())
    if n < MIN_VOTES + 1:          # tren wajib + minimal 3 konfirmasi lain
        return stop("9 Auditor", f"skor {n}/5 kurang")

    sl_dist = min(max(1.3 * a, SL_MIN * PIP), SL_MAX * PIP)
    sl_pips = sl_dist / PIP
    lot = int(EQUITY * RISK_PCT / 100 / ((sl_pips + SPREAD) * 10) * 100) / 100   # 1 lot: $10/pip
    if lot < 0.01:
        return stop("8 Risiko", "modal terlalu kecil untuk SL ini")
    why = [k.split(" ", 1)[1] for k, v in votes.items() if v]
    cancel = entry - s * sl_dist
    wide = c[-120:]
    support = max((x for x in swings(wide, "l", min) if x < p), default=min(x["l"] for x in wide))
    resistance = min((x for x in swings(wide, "h", max) if x > p), default=max(x["h"] for x in wide))
    return {
        "type": side + "_LIMIT", "s": s, "entry": round(entry, 2),
        "sl": round(entry - s * sl_dist, 2), "tp": round(entry + s * sl_dist * RR, 2),
        "tp2": round(entry + s * sl_dist * 2.0, 2),
        "support": round(support, 2), "resistance": round(resistance, 2),
        "lot": lot, "score": n, "price": p, "t": last["t"], "status": "PENDING",
        "reason": f"{side} di area pullback; " + ", ".join(why) + f" (RSI {r:.0f})",
        "do": f"harga {'turun' if up else 'naik'} ke {entry:.2f} sebelum {wib(now + EXPIRY * 300)}",
        "dont": f"harga sudah lewat {cancel:.2f}, lari ke TP tanpa menyentuh entry, "
                f"spread > {SPREAD + 1:.1f} pips, atau ada peringatan news",
    }, rep


def track(o, bar):
    """PENDING -> OPEN -> TP1 -> TP2/BE, atau SL. Stop dicek dulu (konservatif)."""
    s = o["s"]
    worst, best = (bar["l"], bar["h"]) if s == 1 else (bar["h"], bar["l"])
    filled_now = False
    if o["status"] == "PENDING":
        if (worst - o["entry"]) * s <= 0:
            o["status"], filled_now = "OPEN", True
        elif (bar["t"] - o["t"]) // 300 >= EXPIRY:
            o["status"] = "EXPIRED"
    if o["status"] == "OPEN":
        if (worst - o["sl"]) * s <= 0:
            o["status"] = "SL"
        elif not filled_now and (best - o["tp"]) * s >= 0:
            o["status"] = "TP2" if (best - o["tp2"]) * s >= 0 else "TP1"
    elif o["status"] == "TP1":            # SL sudah digeser ke entry
        if (worst - o["entry"]) * s <= 0:
            o["status"] = "BE"
        elif (best - o["tp2"]) * s >= 0:
            o["status"] = "TP2"
    return o["status"]


def trend(c):
    m15, h1 = resample(c, 900), resample(c, 3600)
    a, b = m15[-1] - ema(m15, 50), h1[-1] - ema(h1, 50)
    return 1 if a > 0 and b > 0 else -1 if a < 0 and b < 0 else 0


def context(c, s):
    closes = [x["c"] for x in c]
    mom = (ema(closes[-100:], 9) - ema(closes[-150:], 21)) * s > 0
    t = trend(c)
    return (f"tren M15+H1 {'searah' if t == s else 'berlawanan' if t == -s else 'campur'}, "
            f"momentum EMA9/21 {'searah' if mom else 'melemah'}, RSI {rsi(c):.0f}")


def odds(c, from_r, goal_r, floor_r):
    """Dari data lalu: setelah harga capai from_r, seberapa sering lanjut ke goal_r."""
    o, hit, total, run = None, 0, 0, None
    for i in range(1500, len(c)):
        x = c[i]
        if run:
            s, goal, floor = run
            if ((x["l"] if s == 1 else x["h"]) - floor) * s <= 0:
                total, run = total + 1, None
            elif ((x["h"] if s == 1 else x["l"]) - goal) * s >= 0:
                total, hit, run = total + 1, hit + 1, None
            continue
        if o:
            st = track(o, x)
            if st in ("TP1", "TP2"):
                s, e, risk = o["s"], o["entry"], abs(o["entry"] - o["sl"])
                if from_r <= RR or st == "TP2":
                    run = (s, e + s * risk * goal_r, e + s * risk * floor_r)
                    o = None
            elif st in ("SL", "BE", "EXPIRED"):
                o = None
        if not o and not run:
            o, _ = analyze(c[i - 1499:i + 1])
    return hit, total


def outcome(o, status, c):
    """Pesan hasil order, alasan berdasarkan indikator saat ini."""
    head = f"Sinyal #{o.get('no', '-')} {o['type'].replace('_', ' ')} @ {o['entry']:.2f}"
    why = context(c, o["s"])
    if status == "OPEN":
        return f"▶️ {head}: entry tersentuh (posisi terbuka)."
    if status == "EXPIRED":
        return f"⌛ {head}: hangus, harga tidak menyentuh entry dalam 15 menit. Hapus pending order."
    if status == "SL":
        return (f"⛔ {head}: kena SL {o['sl']:.2f}.\nAlasan: harga bergerak melawan sinyal; kondisi kini {why}.\n"
                "⛔ Jangan Entry, tunggu sinyal masuk lagi (Mode : Scalping atau Breakout).\nAnalisis ulang Scalping dalam 10 menit.")
    if status == "BE":
        return f"➖ {head}: kembali ke entry setelah TP1 (impas). Kondisi: {why}."
    price, goal, extra = (o["tp"], 2.0, "") if status == "TP1" else (o["tp2"], 3.0, "")
    try:
        hit, n = odds(fetch_candles(5000), RR if status == "TP1" else 2.0, goal,
                      0.0 if status == "TP1" else RR)
        if n:
            pct = round(100 * hit / n)
            extra = (f"Peluang historis lanjut ke {'TP2' if status == 'TP1' else '3R'}: {pct}% "
                     f"({hit} dari {n} kejadian){', sampel kecil' if n < 30 else ''}.")
        else:
            pct, extra = 0, "Belum cukup data untuk menghitung peluang."
    except Exception as ex:
        print("[ODDS]", ex)
        pct, extra = 0, "Peluang tidak bisa dihitung saat ini."
    good = trend(c) == o["s"] and pct >= 50
    if status == "TP1":
        advice = ("✅ Saran: LANJUT, jangan tutup dulu. Alasan: tren masih searah dan peluang historis "
                  "minimal 50%. Geser SL ke entry." if good
                  else "💰 Saran: TUTUP KEUNTUNGAN. Alasan: tren tidak searah, atau peluang historis "
                  "di bawah 50% / belum diketahui.")
    else:
        advice = "💰 Saran: TUTUP KEUNTUNGAN. Alasan: TP2 adalah target akhir rencana ini."
    return f"🎯 {head}: kena {status} {price:.2f}.\nAlasan: {why}.\n{extra}\n{advice}"


# ---------------- news ----------------
def load_news():
    cache = Path("news.json")        # hemat request: unduh ulang tiap 1 jam
    old = json.loads(cache.read_text()) if cache.exists() else None
    if not old or time.time() - old["at"] > 3600:
        try:
            old = {"at": time.time(), "data": json.loads(http(CAL_URL))}
            cache.write_text(json.dumps(old))
        except Exception:
            if not old:
                raise
    out = []
    for e in old["data"]:
        if e.get("country") == "USD":
            out.append({"t": datetime.fromisoformat(e["date"]).timestamp(),
                        "title": e["title"], "impact": e["impact"]})
    return out


def news_block(events, now):
    for e in events:
        before, after = (900, 900) if e["impact"] == "High" else (300, 300)
        if e["t"] - before <= now <= e["t"] + after:
            return f"{e['title']} ({e['impact']}) {wib(e['t'])}"
    return None


# ---------------- telegram ----------------
def telegram(text, png=None):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    for chat in filter(None, os.getenv("TELEGRAM_CHAT_IDS", "").split(",")):
        base = f"https://api.telegram.org/bot{token}/"
        try:
            if png:
                b = uuid.uuid4().hex
                body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                                for k, v in (("chat_id", chat.strip()), ("caption", text[:1024])))
                body += (f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="s.png"\r\n'
                         "Content-Type: image/png\r\n\r\n").encode() + png + f"\r\n--{b}--\r\n".encode()
                http(base + "sendPhoto", body, {"Content-Type": f"multipart/form-data; boundary={b}"})
            else:
                http(base + "sendMessage", urllib.parse.urlencode({"chat_id": chat.strip(), "text": text}).encode())
        except Exception as ex:
            print("[TELEGRAM]", type(ex).__name__, getattr(ex, "code", ""))
    print(text)


def chart(o, c, title=""):
    """Gambar dan teks dibuat dari objek order yang SAMA."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        bg, gold, green, red, grey = "#0f131a", "#e8c15a", "#2fd18a", "#f0524f", "#9aa4b2"
        fig, (ax, rx) = plt.subplots(2, 1, figsize=(7.2, 10), facecolor=bg,
                                     gridspec_kw={"height_ratios": [4, 1]})
        view, start = c[-60:], len(c) - len(c[-60:])
        for p in (ax, rx):
            p.set_facecolor(bg)
            p.tick_params(colors=grey)
            p.yaxis.tick_right()
            p.set_xlim(-1, 78)
            p.set_xticks([])
        for i, x in enumerate(view):
            col = "#26a69a" if x["c"] >= x["o"] else red
            ax.vlines(i, x["l"], x["h"], color=col, lw=1)
            ax.vlines(i, min(x["o"], x["c"]), max(x["o"], x["c"]), color=col, lw=4)
        a = abs(o["entry"] - o["sl"]) * 0.15
        ax.axhspan(o["entry"] - a, o["entry"] + a, color=gold, alpha=.25)
        ax.axhspan(*sorted((o["entry"], o["sl"])), color=red, alpha=.12)
        ax.axhspan(*sorted((o["tp"], o["tp2"])), color=green, alpha=.15)
        for name, key, col in (("ENTRY", "entry", gold), ("SL", "sl", red), ("TP1", "tp", green),
                               ("TP2", "tp2", green), ("SUPPORT", "support", "#58a6ff"),
                               ("RESISTANCE", "resistance", "#c58af9")):
            sr = key in ("support", "resistance")
            ax.axhline(o[key], color=col, lw=1.2, ls=":" if sr else "--")
            ax.text(1 if sr else 61, o[key], f"{name} {o[key]:.2f}", va="center", fontsize=8,
                    color="black", bbox={"fc": col, "ec": "none", "pad": 2})
        ax.set_title(f"{title}SINYAL MASUK MODE: {o.get('mode', 'Scalping').upper()}\n"
                     f"XAUUSD M5 | {o['type'].replace('_', ' ')} | {wib(o['t'] + 300)}", color=gold, weight="bold")
        rx.plot([rsi(c[:start + i + 1]) for i in range(len(view))], color="#58a6ff")
        for y in (30, 50, 70):
            rx.axhline(y, color=grey, lw=.6, ls="--")
        rx.set_ylim(0, 100)
        rx.set_ylabel("RSI (14)", color=grey)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=120, facecolor=bg)
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("[CHART]", ex)
        return None


def next_news(events, now):
    up = sorted((e for e in events if e["t"] > now and e["impact"] in ("High", "Medium")),
                key=lambda e: e["t"])[:3]
    if not up:
        return "Tidak ada news USD High/Medium lagi di kalender minggu ini."
    return "\n".join(f"• {wib(e['t'])}: {e['title']} ({e['impact']})" for e in up)


def breakout_signal(c, now):
    """Aturan sama dengan uji: ikut close M5 pertama yang keluar range 1 jam pertama sesi."""
    last = c[-1]
    local = last["t"] + 7 * 3600
    for name, h in SESI.items():
        sec = local % 86400 - h * 3600
        if not 3600 <= sec < 4 * 3600 or now - (last["t"] + 300) > 600:
            continue
        start = last["t"] - sec
        box = [x for x in c if start <= x["t"] < start + 3600]
        if len(box) < 12:
            return None
        hi, lo = max(x["h"] for x in box), min(x["l"] for x in box)
        outside = [x for x in c if x["t"] >= start + 3600 and not lo <= x["c"] <= hi]
        if not outside or outside[0]["t"] != last["t"]:
            return None
        s = 1 if last["c"] > hi else -1
        entry = last["c"]
        risk = min(max(hi - lo, 40 * PIP), 150 * PIP)
        tp = round(entry + s * risk * RR_BO, 2)
        return {"mode": "Breakout", "type": "BUY" if s == 1 else "SELL", "s": s, "session": name,
                "key": f"{start}", "entry": round(entry, 2), "sl": round(entry - s * risk, 2),
                "tp": tp, "tp2": tp, "support": round(lo, 2), "resistance": round(hi, 2),
                "lot": int(EQUITY * RISK_PCT / 100 / ((risk / PIP + SPREAD) * 10) * 100) / 100,
                "t": last["t"], "status": "OPEN"}
    return None


def breakout_message(o):
    edge = "di atas" if o["s"] == 1 else "di bawah"
    level = o["resistance"] if o["s"] == 1 else o["support"]
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"🚀 SINYAL MASUK\nMode : Breakout\n📌 SINYAL #{o.get('no', '-')}: {o['type']} XAUUSD (sesi {o['session']})\n"
            f"🟡 Entry sekarang: ±{o['entry']:.2f}\n🔴 SL: {o['sl']:.2f}\n🟢 TP: {o['tp']:.2f}\n"
            f"Range: {o['support']:.2f} - {o['resistance']:.2f}\nLot: {lot}\n\n"
            f"Alasan: candle M5 tutup {edge} range {level:.2f}.\n"
            "⛔ Jangan entry jika harga sudah jauh dari entry (>10 pips) atau ada news.\n"
            "Keluar paksa setelah 4 jam.\n⚠️ DEMO: keunggulan hasil uji masih sangat tipis.")


def message(o):
    """Ringkas: caption foto Telegram maksimal 1024 karakter."""
    buy = o["s"] == 1
    return (f"⚡ SINYAL MASUK\nMode : Scalping\n📌 SINYAL #{o.get('no', '-')}: {o['type'].replace('_', ' ')} XAUUSD M5 (skor {o['score']}/5)\n"
            f"🟡 Entry: {o['entry']:.2f}\n🔴 SL: {o['sl']:.2f}\n"
            f"🟢 TP1: {o['tp']:.2f}\n🟢 TP2: {o['tp2']:.2f}\n"
            f"Support: {o['support']:.2f} | Resistance: {o['resistance']:.2f}\n"
            f"Lot: {o['lot']:.2f}\n"
            f"{'Sell' if buy else 'Buy'} limit: tidak aktif (tren {'naik' if buy else 'turun'})\n\n"
            f"Alasan: {o['reason']}\n"
            f"✅ Entry harus: {o['do']}\n⛔ Jangan entry jika: {o['dont']}\n"
            "Di TP1: tutup sebagian, geser SL ke entry.\n"
            "⚠️ DEMO: mode ini rugi dalam uji.")


# ---------------- loop utama ----------------
def save(st):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(STATE)


def live(once=False):
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    events, next_cal, next_try = [], 0, 0
    if once:                          # tunggu candle baru tersedia
        time.sleep(max(0, 8 - time.time() % 300))
    else:
        telegram("🤖 Gold Run Pro aktif (paper mode)")
    deadline = time.time() + 90
    while True:
        try:
            now = time.time()
            if now >= next_cal:
                try:
                    events, next_cal = load_news(), now + 3600
                except Exception as ex:
                    print("[NEWS]", ex)
                    next_cal = now + 600
                    if not events:
                        telegram("⚠️ Kalender news gagal dimuat, filter news tidak aktif.")
            day = datetime.now(WIB).strftime("%F")
            if st.get("day") != day:
                st.update(day=day, losses=0, alerted=[])
            for e in events:
                key = f"{e['t']}{e['title']}"
                if 0 < e["t"] - now <= 360 and key not in st["alerted"]:
                    st["alerted"].append(key)
                    telegram(f"⚠️ {int((e['t'] - now) // 60)} menit lagi: {e['title']} (USD, {e['impact']}) {wib(e['t'])}\n"
                             "Jangan entry baru. Batalkan pending order; amankan posisi terbuka.")
                    save(st)
            block = news_block(events, now)
            o = st.get("order")
            if block and o and o["status"] == "PENDING":
                telegram(f"Mode : Scalping\n❌ BATALKAN {o['type']} @ {o['entry']:.2f}: news {block}")
                st["order"] = o = None
                save(st)

            slot = int(now // 300) * 300 - 300       # candle terakhir yang sudah tutup
            if st.get("last", 0) < slot and now % 300 >= 5 and now >= next_try \
                    and datetime.now(timezone.utc).weekday() != 5:
                next_try = now + (15 if once else 30)
                c = fetch_candles()
                if not c or c[-1]["t"] <= st.get("last", 0):
                    next_try = now + (15 if once else 60)  # belum ada candle baru
                else:
                    if o:
                        for bar in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
                            before = o["status"]
                            after = track(o, bar)
                            if after != before:
                                telegram("Mode : Scalping\n" + outcome(o, after, c))
                            if after == "SL":
                                st["losses"] += 1
                                st["after_sl"] = {"s": o["s"], "until": bar["t"] + 300 + 600}
                            if after in ("SL", "TP2", "BE", "EXPIRED"):
                                st["order"] = o = None
                                break
                    if o and trend(c) != o["s"]:         # sinyal berubah
                        if o["status"] == "PENDING":
                            telegram(f"Mode : Scalping\n🔁 BATALKAN sinyal #{o.get('no', '-')}: tren sudah berubah. "
                                     "Hapus pending order.")
                            st["order"] = o = None
                        elif trend(c) == -o["s"] and not o.get("warned"):
                            o["warned"] = True
                            telegram(f"Mode : Scalping\n⚠️ Sinyal #{o.get('no', '-')}: tren berbalik. "
                                     "Pertimbangkan tutup posisi atau amankan SL.")
                    b = st.get("bo")
                    if b:
                        for bar in [x for x in c if x["t"] > max(st.get("last", 0), b["t"])]:
                            res = track(b, bar)
                            late = bar["t"] - b["t"] >= 48 * 300
                            if res in ("SL", "TP2") or late:
                                label = {
                                    "SL": f"⛔ kena SL {b['sl']:.2f}.\nAlasan: harga berbalik ke dalam range, "
                                          "breakout gagal.\n⛔ Jangan Entry, tunggu sinyal masuk lagi (Mode : Scalping atau Breakout).",
                                    "TP2": f"🎯 kena TP {b['tp']:.2f}.\n💰 Saran: TUTUP KEUNTUNGAN.\nAlasan: target "
                                           "1,5R tercapai, sesuai aturan yang diuji."
                                }.get(res, f"⏱️ 4 jam habis.\nSaran: TUTUP posisi di ±{bar['c']:.2f}.\n"
                                            "Alasan: batas waktu breakout sudah lewat.")
                                telegram(f"Mode : Breakout\nSinyal #{b.get('no', '-')} {b['type']}: {label}")
                                st["bo"] = None
                                break
                    nb = None if st.get("bo") or block else breakout_signal(c, now)
                    if nb and nb["key"] != st.get("bo_done"):
                        session = (datetime.now(WIB) - timedelta(hours=5)).strftime("%F")
                        if st.get("session") != session:
                            st.update(session=session, no=0)
                        st["no"] += 1
                        nb["no"] = st["no"]
                        st["bo"], st["bo_done"] = nb, nb["key"]
                        telegram(breakout_message(nb), chart(nb, c))
                    st["last"] = c[-1]["t"]
                    wait = st.get("after_sl")
                    if not o and not (wait and now < wait["until"]):
                        new, rep = analyze(c, st["losses"], block, now)
                        if wait:
                            st.pop("after_sl")
                            verdict = ("JANGAN ENTRY dulu. " + rep[-1] if not new else
                                       "setup searah muncul lagi (re-entry)." if new["s"] == wait["s"] else
                                       "tren berbalik, muncul setup arah sebaliknya.")
                            telegram("Mode : Scalping\n🔍 Konfirmasi setelah SL: " + verdict)
                        print(wib(now), " | ".join(rep))
                        if not new and now - st.get("status_at", 0) >= 3600:
                            st["status_at"] = now    # tanda bot masih hidup, maks 1x per jam
                            telegram(f"ℹ️ Bot aktif, belum ada sinyal ({wib(now)})\n{rep[-1]}")
                        if new:
                            session = (datetime.now(WIB) - timedelta(hours=5)).strftime("%F")
                            if st.get("session") != session:    # reset tiap pasar buka
                                st.update(session=session, no=0)
                            st["no"] += 1
                            new["no"] = st["no"]
                            st["order"] = new
                            telegram(message(new), chart(new, c))
                            telegram("📅 News USD berikutnya:\n" + next_news(events, now))
                    save(st)
        except Exception as ex:
            print("[ERROR]", type(ex).__name__, ex)
            next_try = time.time() + 60
        if once and (st.get("last", 0) >= int(time.time() // 300) * 300 - 300
                     or time.time() > deadline):
            break
        time.sleep(2)


def backtest():
    c = fetch_candles(5000)
    o, res, expired = None, [], 0
    for i in range(1500, len(c)):
        if o:
            st = track(o, c[i])
            if st in ("TP1", "TP2", "SL"):
                cost = SPREAD / (abs(o["entry"] - o["sl"]) / PIP)
                res.append((-1 if st == "SL" else RR) - cost)
                o = None
            elif st == "EXPIRED":
                expired, o = expired + 1, None
        if not o:
            o, _ = analyze(c[i - 1499:i + 1])
    n, wins = len(res), sum(r > 0 for r in res)
    print(f"Periode: {wib(c[1500]['t'])} s/d {wib(c[-1]['t'])}")
    print(f"Trade: {n} | hangus: {expired}")
    if n:
        print(f"Winrate: {wins / n:.0%} | total: {sum(res):+.1f}R | rata-rata: {sum(res) / n:+.2f}R")


# ---------------- optimize ----------------
def history(pages=4):
    data, end = {}, None
    for _ in range(pages):                       # 4 x 5000 candle M5
        part = fetch_candles(5000, end)
        if not part or (data and part[0]["t"] >= min(data)):
            break
        data.update({x["t"]: x for x in part})
        end = datetime.fromtimestamp(part[0]["t"], timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        time.sleep(10)                           # batas request per menit
    return [data[t] for t in sorted(data)]


def simulate(c, sigs, lo, hi, score, slm, rr, hours, limit):
    """Return daftar hasil trade dalam R untuk satu variasi."""
    o, res, wait, losses, day = None, [], 0, 0, None
    for i in range(lo, hi):
        x = c[i]
        d = (x["t"] + 7 * 3600 - 5 * 3600) // 86400          # hari pasar, mulai 05:00 WIB
        if d != day:
            day, losses = d, 0
        if o:
            st = track(o, x)
            if st in ("SL", "TP1", "TP2"):
                cost = SPREAD / (abs(o["entry"] - o["sl0"]) / PIP)
                res.append((-1 if st == "SL" else rr) - cost)
                if st == "SL":
                    losses, wait = losses + 1, i + 2         # jeda 10 menit
                o = None
            elif st == "EXPIRED":
                o = None
        sig = sigs.get(i)
        if o or not sig or i < wait or (limit and losses >= limit):
            continue
        base, a = sig
        h = (x["t"] + 300 + 7 * 3600) // 3600 % 24
        if base["score"] < score or not hours[0] <= h < hours[1]:
            continue
        risk = min(max(slm * a, SL_MIN * PIP), SL_MAX * PIP)
        sl = base["entry"] - base["s"] * risk
        o = {**base, "sl": sl, "sl0": sl, "tp": base["entry"] + base["s"] * risk * rr,
             "tp2": base["entry"] + base["s"] * risk * 99, "status": "PENDING"}
    return res


def stats(r):
    if not r:
        return "0 trade"
    return (f"{len(r)} trade, winrate {sum(x > 0 for x in r) / len(r):.0%}, "
            f"total {sum(r):+.1f}R, rata-rata {sum(r) / len(r):+.2f}R")


def optimize():
    global MIN_VOTES, EQUITY
    MIN_VOTES, EQUITY = 2, 1e9                   # kumpulkan semua kandidat sinyal
    c = history()
    if len(c) < 6000:
        print("Data kurang:", len(c), "candle")
        return
    sigs = {}
    for i in range(1500, len(c)):
        o, _ = analyze(c[i - 1499:i + 1])
        if o:
            sigs[i] = (o, atr(c[i - 20:i + 1]))
    cut = 1500 + int((len(c) - 1500) * 0.7)
    sessions = {"24 jam": (0, 24), "London+NY 14-23": (14, 23), "NY 19-23": (19, 23)}
    rows = []
    for score in (3, 4, 5):
        for slm in (1.0, 1.3, 2.0):
            for rr in (0.8, 1.2, 2.0):
                for name, hours in sessions.items():
                    for limit in (0, 3):
                        p = (score, slm, rr, hours, limit)
                        label = (f"skor>={score}, SL {slm}xATR, TP {rr}R, {name}, "
                                 f"{'stop 3 SL' if limit else 'tanpa batas'}")
                        rows.append((simulate(c, sigs, 1500, cut, *p), label, p))
    rows = [r for r in rows if len(r[0]) >= 60]
    rows.sort(key=lambda r: sum(r[0]) / len(r[0]), reverse=True)
    out = [f"OPTIMIZE {wib(c[1500]['t'])} s/d {wib(c[-1]['t'])} ({len(rows)} variasi)",
           f"Data UJI (belum dipakai memilih) mulai {wib(c[cut]['t'])}"]
    for k, (train, label, p) in enumerate(rows[:3], 1):
        test = simulate(c, sigs, cut, len(c), *p)
        ok = sum(train) > 0 and len(test) >= 50 and sum(test) > 0
        out += [f"\n{k}. {label}", f"Latih: {stats(train)}", f"UJI: {stats(test)}",
                "Status: layak dicoba di DEMO" if ok else "Status: TIDAK layak"]
    cur = (4, 1.3, 1.2, (0, 24), 0)
    out += ["\nSetelan sekarang (UJI): " + stats(simulate(c, sigs, cut, len(c), *cur))]
    telegram("\n".join(out))


# ---------------- uji breakout sesi ----------------
SESI = {"Asia": 7, "London": 14, "New York": 19}       # jam buka (WIB)


def breakout_trades(c, mode, rr):
    """1 jam pertama sesi = range. Close M5 keluar range (maks 3 jam) -> entry. Maks 1 trade per sesi."""
    days = {}
    for i, x in enumerate(c):
        local = x["t"] + 7 * 3600
        for name, h in SESI.items():
            sec = local % 86400 - h * 3600
            if 0 <= sec < 4 * 3600:
                days.setdefault((local // 86400, name), []).append((sec, i))
    out = []
    for (_, name), bars in sorted(days.items()):
        box = [c[i] for sec, i in bars if sec < 3600]
        if len(box) < 12:
            continue
        hi, lo = max(x["h"] for x in box), min(x["l"] for x in box)
        for sec, i in bars:
            if sec < 3600 or i + 1 >= len(c):
                continue
            close = c[i]["c"]
            s = 1 if close > hi else -1 if close < lo else 0
            if not s:
                continue
            if mode == "lawan":                        # anggap breakout palsu
                s = -s
            entry = c[i + 1]["o"]
            risk = min(max(hi - lo, 40 * PIP), 150 * PIP)
            sl, tp = entry - s * risk, entry + s * risk * rr
            r = None
            for x in c[i + 1:i + 49]:                  # keluar paksa setelah 4 jam
                if ((x["l"] if s == 1 else x["h"]) - sl) * s <= 0:
                    r = -1
                    break
                if ((x["h"] if s == 1 else x["l"]) - tp) * s >= 0:
                    r = rr
                    break
                last = x["c"]
            if r is None:
                if i + 49 > len(c):
                    break
                r = (last - entry) * s / risk
            out.append((c[i]["t"], name, r - SPREAD / (risk / PIP)))
            break
    return out


def breakout():
    c = history(15)                                    # kira-kira 1 tahun jika tersedia
    cut = c[int(len(c) * 0.7)]["t"]
    rows = []
    for mode in ("ikut", "lawan"):
        for rr in (1.0, 1.5, 2.0):
            t = breakout_trades(c, mode, rr)
            train = [x for x in t if x[0] < cut]
            rows.append((sum(x[2] for x in train), mode, rr, train, [x for x in t if x[0] >= cut]))
    _, mode, rr, train, test = max(rows)               # dipilih HANYA dari data latih
    months = {}
    for t, _, r in train + test:
        key = datetime.fromtimestamp(t, WIB).strftime("%y-%m")
        months[key] = months.get(key, 0) + r
    good = sum(v > 0 for v in months.values())
    ok = (sum(x[2] for x in train) > 0 and sum(x[2] for x in test) > 0
          and len(test) >= 100 and good >= 0.6 * len(months))
    out = [f"UJI BREAKOUT {datetime.fromtimestamp(c[0]['t'], WIB):%d/%m/%y} s/d "
           f"{datetime.fromtimestamp(c[-1]['t'], WIB):%d/%m/%y}",
           f"Terpilih: {mode} breakout, TP {rr}R",
           "Latih: " + stats([x[2] for x in train]),
           "UJI: " + stats([x[2] for x in test])]
    out += [f"- UJI {n}: " + stats([x[2] for x in test if x[1] == n]) for n in SESI]
    out += [f"Bulan positif: {good} dari {len(months)}",
            "Status: layak dicoba di DEMO" if ok else "Status: TIDAK layak"]
    telegram("\n".join(out))


# ---------------- uji: scalping ikut breakout ----------------
def breakout_direction(c):
    """Arah breakout yang berlaku di tiap candle. Kosong lagi saat sesi baru dibuka."""
    out, box, s = [0] * len(c), [], 0
    for i, x in enumerate(c):
        sod = (x["t"] + 7 * 3600) % 86400
        since = min((sod - h * 3600) % 86400 for h in SESI.values())
        if since == 0:
            box, s = [], 0
        if since < 3600:
            box.append(x)
        elif since < 4 * 3600 and not s and len(box) >= 12:
            if x["c"] > max(b["h"] for b in box):
                s = 1
            elif x["c"] < min(b["l"] for b in box):
                s = -1
        out[i] = s
    return out


def filter_test():
    global EQUITY
    EQUITY = 1e9
    c = history(15)
    cut = 1500 + int((len(c) - 1500) * 0.7)
    sigs = {}
    for i in range(1500, len(c)):
        o, _ = analyze(c[i - 1499:i + 1])
        if o:
            sigs[i] = (o, atr(c[i - 20:i + 1]))
    way = breakout_direction(c)
    follow = {i: v for i, v in sigs.items() if v[0]["s"] == way[i]}
    out = [f"UJI FILTER {datetime.fromtimestamp(c[0]['t'], WIB):%d/%m/%y} s/d "
           f"{datetime.fromtimestamp(c[-1]['t'], WIB):%d/%m/%y}"]
    for name, use in (("Scalping tanpa filter", sigs), ("Scalping ikut Breakout", follow)):
        train = simulate(c, use, 1500, cut, 4, 1.3, RR, (0, 24), 0)
        test = simulate(c, use, cut, len(c), 4, 1.3, RR, (0, 24), 0)
        ok = sum(train) > 0 and sum(test) > 0 and len(test) >= 100
        out += [f"\n{name}", "Latih: " + stats(train), "UJI: " + stats(test),
                "Status: layak dicoba di DEMO" if ok else "Status: TIDAK layak"]
    bo = [r for t, _, r in breakout_trades(c, "ikut", RR_BO) if t >= c[cut]["t"]]
    out += ["\nPembanding, Breakout saja", "UJI: " + stats(bo)]
    telegram("\n".join(out))


if __name__ == "__main__":
    if "--test" in sys.argv:
        telegram("✅ Tes Gold Run Pro: bot Telegram terhubung.")
        c = fetch_candles()
        p, a = c[-1]["c"], atr(c)
        demo = {"type": "BUY_LIMIT", "s": 1, "score": 0, "t": c[-1]["t"], "lot": 0.01,
                "entry": p - a, "sl": p - a - 3.0, "tp": p - a + 3.6, "tp2": p - a + 6.0,
                "support": min(x["l"] for x in c[-120:]), "resistance": max(x["h"] for x in c[-120:])}
        telegram(f"✅ Data XAUUSD masuk: {p:.2f}. CONTOH TAMPILAN, BUKAN SINYAL.",
                 chart(demo, c, "CONTOH | "))
        telegram("📅 News USD berikutnya:\n" + next_news(load_news(), time.time()))
    elif "--filter" in sys.argv:
        filter_test()
    elif "--breakout" in sys.argv:
        breakout()
    elif "--optimize" in sys.argv:
        optimize()
    else:
        backtest() if "--backtest" in sys.argv else live("--once" in sys.argv)
