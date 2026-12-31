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
RISK_PCT = 1.0
RR = 1.2
SL_MIN, SL_MAX = 25, 60        # pips
SPREAD = float(os.getenv("SPREAD_PIPS") or "4.0")
EXPIRY = 3                     # order hangus setelah 3 candle (15 menit)
MAX_LOSS_DAY = 3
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
def fetch_candles(size=1500):
    q = urllib.parse.urlencode({"symbol": "XAU/USD", "interval": "5min", "outputsize": size,
                                "timezone": "UTC", "apikey": os.environ["TWELVEDATA_API_KEY"]})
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
    if losses >= MAX_LOSS_DAY:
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
    """Update order dengan satu candle. SL dicek dulu (konservatif)."""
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
            o["status"] = "TP"
    return o["status"]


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


def chart(o, c, title="SCALP"):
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
        ax.set_title(f"GOLD RUN | XAUUSD M5 | {title} {o['type'].replace('_', ' ')}\n"
                     f"Skor {o['score']}/5 | {wib(o['t'] + 300)}", color=gold, weight="bold")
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


def message(o):
    """Ringkas: caption foto Telegram maksimal 1024 karakter."""
    buy = o["s"] == 1
    return (f"📌 {o['type'].replace('_', ' ')} XAUUSD M5 (skor {o['score']}/5)\n"
            f"🟡 Entry: {o['entry']:.2f}\n🔴 SL: {o['sl']:.2f}\n"
            f"🟢 TP1: {o['tp']:.2f}\n🟢 TP2: {o['tp2']:.2f}\n"
            f"Support: {o['support']:.2f} | Resistance: {o['resistance']:.2f}\n"
            f"Lot: {o['lot']:.2f}\n"
            f"{'Sell' if buy else 'Buy'} limit: tidak aktif (tren {'naik' if buy else 'turun'})\n\n"
            f"Alasan: {o['reason']}\n"
            f"✅ Entry harus: {o['do']}\n⛔ Jangan entry jika: {o['dont']}\n"
            "Di TP1: tutup sebagian, geser SL ke entry.\n"
            "⚠️ Risiko tinggi: backtest strategi ini masih rugi.")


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
                telegram(f"❌ BATALKAN {o['type']} @ {o['entry']:.2f}: news {block}")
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
                                telegram(f"🔄 {o['type']} @ {o['entry']:.2f}: {after}")
                            if after == "SL":
                                st["losses"] += 1
                                st["after_sl"] = {"s": o["s"], "until": bar["t"] + 300 + 900}
                                telegram("⛔ Kena SL. Jangan entry ulang atau balik arah dulu. "
                                         "Analisis ulang dalam 15 menit.")
                            if after in ("SL", "TP", "EXPIRED"):
                                st["order"] = o = None
                                break
                    st["last"] = c[-1]["t"]
                    wait = st.get("after_sl")
                    if not o and not (wait and now < wait["until"]):
                        new, rep = analyze(c, st["losses"], block, now)
                        if wait:
                            st.pop("after_sl")
                            verdict = ("JANGAN ENTRY dulu. " + rep[-1] if not new else
                                       "setup searah muncul lagi (re-entry)." if new["s"] == wait["s"] else
                                       "tren berbalik, muncul setup arah sebaliknya.")
                            telegram("🔍 Konfirmasi setelah SL: " + verdict)
                        print(wib(now), " | ".join(rep))
                        if not new and now - st.get("status_at", 0) >= 3600:
                            st["status_at"] = now    # tanda bot masih hidup, maks 1x per jam
                            telegram(f"ℹ️ Bot aktif, belum ada sinyal ({wib(now)})\n{rep[-1]}")
                        if new:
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
            if st in ("TP", "SL"):
                cost = SPREAD / (abs(o["entry"] - o["sl"]) / PIP)
                res.append((RR if st == "TP" else -1) - cost)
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


if __name__ == "__main__":
    if "--test" in sys.argv:
        telegram("✅ Tes Gold Run Pro: bot Telegram terhubung.")
        c = fetch_candles()
        p, a = c[-1]["c"], atr(c)
        demo = {"type": "BUY_LIMIT", "s": 1, "score": 0, "t": c[-1]["t"], "lot": 0.01,
                "entry": p - a, "sl": p - a - 3.0, "tp": p - a + 3.6, "tp2": p - a + 6.0,
                "support": min(x["l"] for x in c[-120:]), "resistance": max(x["h"] for x in c[-120:])}
        telegram(f"✅ Data XAUUSD masuk: {p:.2f}. CONTOH TAMPILAN, BUKAN SINYAL.",
                 chart(demo, c, "CONTOH"))
        telegram("📅 News USD berikutnya:\n" + next_news(load_news(), time.time()))
    else:
        backtest() if "--backtest" in sys.argv else live("--once" in sys.argv)
