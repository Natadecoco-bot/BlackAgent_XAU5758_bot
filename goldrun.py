#!/usr/bin/env python3
"""Gold Run Scalping XAUUSD M5.
Mode: tanpa argumen / --loop (VPS/PC, menu langsung keluar) | --once (GitHub/cron, menu menunggu jadwal)
      --test | --backtest | --smc | --fibo [btc] [intraday|swing] | --trap [btc]
Env : TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS, ACCOUNT_EQUITY
Catatan: data tidak memuat spread broker. "Spread guard" memakai perkiraan (jam, news, lonjakan).
"""
import base64, bisect, io, json, os, sys, threading, time, uuid, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from pathlib import Path

PIP = 0.10
PAIR = "XAUUSD"                        # diatur lewat tombol panel
# simbol Twelve Data, simbol order flow Binance, nama aset, ukuran 1 lot (cek di broker Anda)
PAIRS = {"XAUUSD": ("XAU/USD", "PAXGUSDT", "PAXG", 100), "BTCUSD": ("BTC/USD", "BTCUSDT", "BTC", 1)}
FOREX = ("EURUSD GBPUSD USDJPY USDCHF AUDUSD USDCAD NZDUSD EURGBP EURJPY EURCHF EURAUD EURCAD EURNZD GBPJPY "
         "GBPCHF GBPAUD GBPCAD GBPNZD AUDJPY AUDCHF AUDCAD AUDNZD NZDJPY NZDCHF NZDCAD CADJPY CADCHF CHFJPY").split()
for _p in FOREX:             # order flow hanya ada untuk EURUSD (pasar EURUSDT Binance)
    PAIRS[_p] = (f"{_p[:3]}/{_p[3:]}", "EURUSDT" if _p == "EURUSD" else None, _p[:3], 100000)
DP, QUOTE_USD, _RATES = 2, 1.0, {}
EQUITY = float(os.getenv("ACCOUNT_EQUITY") or "10000")
RISK_PCT = float(os.getenv("RISK_PCT") or "0.5")
SPREAD = float(os.getenv("SPREAD_PIPS") or "1.5")
RR1, RR2 = 1.0, 1.8                    # TP1 tutup 50%, SL ke entry; sisanya TP2
SL_MIN, SL_MAX = 25, 60                # pips
ATR_MIN, ATR_MAX = 10, 60              # pips
MAX_TRADES_DAY = int(os.getenv("MAX_TRADES_DAY") or "100")
COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC") or "300")
WIB = timezone(timedelta(hours=7))
TF, HOLD, SMC_RR = 300, 12, (2.0, 3.0)          # diatur lewat tombol panel
TFS = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400}
TD_IV = dict(zip(TFS.values(), ("1min", "5min", "15min", "30min", "1h", "4h")))
BN_IV = dict(zip(TFS.values(), ("1m", "5m", "15m", "30m", "1h", "4h")))
# gaya: RR1, RR2 order flow, pengali SL, batas candle, RR1 & RR2 SMC
STYLES = {"Scalping": (1.0, 1.8, 1.0, 12, 2.0, 3.0), "Intraday": (1.5, 3.0, 1.5, 32, 2.0, 4.0),
          "Swing": (2.0, 4.0, 2.0, 120, 3.0, 5.0)}
DEFAULT = {"pair": "XAUUSD", "of": True, "smc": True, "fibo": False, "trap": False, "tf": "M5", "style": "Scalping", "running": False}
# khusus Fibo: gaya -> (timeframe tren, timeframe entry). Scalping bisa entry M1 jika tombol M1 dipilih
FIBO = {"Scalping": ("M15", "M5"), "Intraday": ("H1", "M15"), "Swing": ("H4", "H1")}
FIBO_TREND = 900
STATE = Path("state.json")
STATE_LOCK = threading.Lock()
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def http(url, data=None, headers=None, timeout=20):
    h = {"User-Agent": "Mozilla/5.0 GoldRun", **(headers or {})}
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=timeout) as r:
        return r.read()


def wib(ts):
    return datetime.fromtimestamp(ts, WIB).strftime("%d/%m %H:%M:%S WIB")


def fetch_candles(size=600, end=None):
    q = {"symbol": PAIRS[PAIR][0], "interval": TD_IV[TF], "outputsize": size, "timezone": "UTC",
         "apikey": os.environ["TWELVEDATA_API_KEY"], **({"end_date": end} if end else {})}
    d = json.loads(http("https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(q)))
    if "values" not in d:
        raise RuntimeError(d.get("message", "data kosong"))
    out = []
    for r in reversed(d["values"]):
        t = int(datetime.fromisoformat(r["datetime"]).replace(tzinfo=timezone.utc).timestamp())
        if t + TF <= time.time():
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
    return [{"t": datetime.fromisoformat(e["date"]).timestamp(), "title": e["title"], "country": e["country"]}
            for e in old["data"] if e["impact"] == "High"]


# ---------- 1. regime & spread guard ----------
def quote_usd(price):
    """Nilai 1 unit mata uang kedua dalam USD, untuk hitung lot."""
    base, quote = PAIR[:3], PAIR[3:]
    if quote == "USD":
        return 1.0
    if base == "USD":
        return 1 / price
    if quote not in _RATES or time.time() - _RATES[quote][0] > 3600:
        direct = quote in ("GBP", "AUD", "NZD", "EUR")
        q = {"symbol": f"{quote}/USD" if direct else f"USD/{quote}", "apikey": os.environ["TWELVEDATA_API_KEY"]}
        v = float(json.loads(http("https://api.twelvedata.com/price?" + urllib.parse.urlencode(q)))["price"])
        _RATES[quote] = (time.time(), v if direct else 1 / v)
    return _RATES[quote][1]


def set_pip(c):
    """Emas $0.10; BTC 0,005% harga; pasangan JPY 0.01; forex lain 0.0001."""
    global PIP, QUOTE_USD
    price = c[-1]["c"]
    if PAIR == "XAUUSD":
        PIP = 0.10
    elif PAIR == "BTCUSD":
        PIP = round(price * 0.00005, 2)
    else:
        PIP = 0.01 if PAIR.endswith("JPY") else 0.0001
    try:
        QUOTE_USD = quote_usd(price) if PAIR in FOREX else 1.0
    except Exception as ex:
        print("[KURS]", type(ex).__name__)
        QUOTE_USD = 0                                     # lot tidak bisa dihitung


def lot_size(risk):
    if not QUOTE_USD:
        return 0
    return int(EQUITY * RISK_PCT / 100 / ((risk + SPREAD * PIP) * PAIRS[PAIR][3] * QUOTE_USD) * 100) / 100


def entry_warning():
    if PAIR != "BTCUSD":
        return "⛔ Jangan entry jika spread >5 pips atau harga sudah jauh >5 pips.\n"
    return f"⛔ Jangan entry jika spread >${5 * PIP:.0f} atau harga sudah jauh >${5 * PIP:.0f}.\n"


def guard(c, now, events=()):
    hm = datetime.fromtimestamp(now, WIB).strftime("%H:%M")
    if PAIR == "XAUUSD" and TF < 3600 and "03:45" <= hm < "07:00":
        return "likuiditas tipis / transisi sesi"
    for e in events:
        if e.get("country", "USD") in ("USD", PAIR[:3], PAIR[3:]) and e["t"] - 300 <= now <= e["t"] + 900:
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
    if x["t"] <= o.get("seen", 0):
        return None
    o["seen"] = x["t"]
    s, cost = o["s"], SPREAD / (o["risk"] / PIP)
    rr1, rr2 = o.get("rr1", RR1), o.get("rr2", RR2)
    worst, best = (x["l"], x["h"]) if s == 1 else (x["h"], x["l"])
    if o["status"] == "OPEN":
        if (worst - o["sl"]) * s <= 0:
            o["status"] = "SL"
            return -1.0 - cost
        if (best - o["tp1"]) * s >= 0:
            o["status"] = "TP1"
    elif (worst - o["entry"]) * s <= 0:
        o["status"] = "BE"
        return 0.5 * rr1 - cost
    if o["status"] == "TP1" and (best - o["tp2"]) * s >= 0:
        o["status"] = "TP2"
        return 0.5 * (rr1 + rr2) - cost
    if x["t"] - o["t"] >= o.get("hold_sec", o.get("hold", 12) * 300):
        now_r = (x["c"] - o["entry"]) * s / o["risk"]
        r = now_r if o["status"] == "OPEN" else 0.5 * (rr1 + now_r)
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
        fig, ax = plt.subplots(figsize=(7.2, 7), facecolor="black")
        ax.set_facecolor("black")
        ax.tick_params(colors="white")
        for side in ax.spines.values():
            side.set_color("#555555")
        for i, x in enumerate(c[-50:]):
            col = "#26a69a" if x["c"] >= x["o"] else "#ef5350"
            ax.vlines(i, x["l"], x["h"], color=col, lw=1)
            ax.vlines(i, min(x["o"], x["c"]), max(x["o"], x["c"]), color=col, lw=4)
        for key, col in (("entry", "orange"), ("sl", "red"), ("tp1", "green"), ("tp2", "green")):
            ax.axhline(o[key], color=col, ls="--", lw=1)
            ax.text(51, o[key], f"{key.upper()} {o[key]:.{DP}f}", fontsize=8, va="center",
                    color="white", bbox={"fc": col, "ec": "none", "pad": 2})
        ax.set_xlim(-1, 66)
        ax.set_xticks([])
        ax.yaxis.tick_right()
        ax.set_title(f"{o.get('mode', 'ORDER FLOW')} | {o['type']} {PAIR} {tf_name()}", color="white")
        buf = io.BytesIO()
        fig.savefig(buf, format="png", dpi=110, facecolor="black")
        plt.close(fig)
        return buf.getvalue()
    except Exception as ex:
        print("[CHART]", ex)
        return None


def signal_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"⚡ SINYAL MASUK\nMode : Order Flow (Filtered)\n{o['type']} {PAIR} {tf_name()}\n🟡 Entry: ±{o['entry']:.{DP}f}\n"
            f"🔴 SL: {o['sl']:.{DP}f}\n🟢 TP1: {o['tp1']:.{DP}f} (tutup 50%)\n🟢 TP2: {o['tp2']:.{DP}f}\n"
            f"Lot: {lot}\nAlasan: {o['why']}\n"
            f"{entry_warning()}"
            f"Candle tutup {wib(o['t'] + TF)}, dikirim {wib(now)}\n⚠️ Note : Take care of your health and manage your finances..")


def follow_up(o, c):
    head = f"Mode : Order Flow\n{o['type']} @ {o['entry']:.{DP}f}: "
    closes = [x["c"] for x in c]
    try:
        f = fetch_flow(4)
        same = sum(f.get(c[-1]["t"] - TF * i, (0, 0))[0] for i in range(3)) * o["s"] > 0
    except Exception:
        same = False
    return head + {
        "SL": f"⛔ kena SL {o['sl']:.{DP}f}. Harga bergerak melawan order flow.\nJangan Entry, tunggu sinyal baru.",
        "TP1": (f"🎯 kena TP1 {o['tp1']:.{DP}f}. Geser SL ke entry.\n"
                + ("✅ LANJUT sisa 50%: order flow masih searah." if same
                   else "💰 TUTUP KEUNTUNGAN: order flow tidak lagi searah.")),
        "TP2": f"🎯 kena TP2 {o['tp2']:.{DP}f}.\n💰 TUTUP KEUNTUNGAN: target akhir tercapai.",
        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
        "TIME": f"⏱️ Batas waktu habis. Tutup di ±{closes[-1]:.{DP}f}."}[o["status"]]


def count(st, mode, before, status):
    """Win = menyentuh TP1, Lose = menyentuh Stoploss."""
    by = st.setdefault("by", {}).setdefault(mode, [0, 0])
    if before == "OPEN" and status in ("TP1", "TP2"):
        st["win"] += 1
        by[0] += 1
    elif status == "SL":
        st["lose"] += 1
        by[1] += 1


def score(st):
    by = st.get("by", {})
    lines = [f"{m}: Win {by.get(m, [0, 0])[0]} | Lose {by.get(m, [0, 0])[1]}" for m in ("Order Flow", "SMC", "Fibo", "Trap")]
    return (f"📊 {st['day']}\n" + "\n".join(lines)
            + f"\nTotal: Win (TP1) {st['win']} | Lose (SL) {st['lose']}")


def new_day(st, now):
    day = datetime.fromtimestamp(now - 5 * 3600, WIB).strftime("%F")
    if st.get("day") != day:
        if st.get("day") and "win" in st:
            telegram("REKAP HARIAN\n" + score(st))
        st.update(day=day, win=0, lose=0, trades=0, by={})


def tick(st, c, events, now):
    smc_tick(st, c, events, now)          # mode SMC berjalan terpisah
    fibo_tick(st, c, events, now)
    trap_tick(st, c, events, now)
    o = st.get("pos")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + TF)
                count(st, "Order Flow" if o.get("mode") != "SMC" else "SMC", before, o["status"])
                telegram(follow_up(o, c) + "\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["wait"] = x["t"] + TF + COOLDOWN_SEC
                st["pos"] = o = None
                break
    st["last"] = c[-1]["t"]
    new_day(st, now)
    if o or now - (c[-1]["t"] + TF) > 600 or now < st.get("wait", 0):
        return
    if st.get("trades", 0) >= MAX_TRADES_DAY:
        return
    cfg = {**DEFAULT, **st.get("cfg", {})}
    if not (cfg.get("running") and cfg["of"] and PAIRS[PAIR][1]):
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


def tf_name():
    return next(k for k, v in TFS.items() if v == TF)


def fibo_tfs(cfg):
    trend, entry = FIBO[cfg["style"]]
    return trend, ("M1" if cfg["style"] == "Scalping" and cfg["tf"] == "M1" else entry)


def fibo_allows(style, tf):
    return tf in FIBO[style] or (style == "Scalping" and tf == "M1")


def apply_cfg(cfg):
    global PAIR, TF, HOLD, SMC_RR, RR1, RR2, SL_MIN, SL_MAX, ATR_MIN, ATR_MAX
    PAIR = cfg["pair"]
    global DP
    DP = (3 if PAIR.endswith("JPY") else 5) if PAIR in FOREX else 2
    TF = TFS[cfg["tf"]]
    if cfg.get("fibo"):
        global FIBO_TREND
        trend, entry = fibo_tfs(cfg)
        FIBO_TREND, TF = TFS[trend], TFS[entry]
    rr1, rr2, sl_k, HOLD, srr1, srr2 = STYLES[cfg["style"]]
    k = (TF / 300) ** 0.5 * (0.25 if PAIR in FOREX else 1)   # forex: SL & ATR dalam pips lebih kecil
    RR1, RR2, SMC_RR = rr1, rr2, (srr1, srr2)
    SL_MIN, SL_MAX, ATR_MIN, ATR_MAX = 25 * k * sl_k, 60 * k * sl_k, 10 * k, 60 * k


def keyboard(cfg):
    def btn(label, on, data):
        return {"text": label + (" ✓" if on else ""), "callback_data": data}

    def grid(items, n=3):
        return [items[i:i + n] for i in range(0, len(items), n)]
    back = [btn("⬅️ Kembali", False, "menu:main")]
    menu = cfg.get("menu", "main")
    if menu == "forex":
        rows = grid([btn(p, cfg["pair"] == p, "pair:" + p) for p in ["XAUUSD"] + FOREX]) + [back]
    elif menu == "strategy":
        rows = [[btn("Order Flow", cfg["of"], "of"), btn("SMC", cfg["smc"], "smc"), btn("Fibo", cfg["fibo"], "fibo")],
                [btn("🪤 Absorption Trap", cfg["trap"], "trap")],
                [btn(n, cfg["style"] == n, "style:" + n) for n in STYLES], back]
    elif menu == "tf":
        rows = grid([btn(n, cfg["tf"] == n, "tf:" + n) for n in TFS]) + [back]
    else:
        forex = cfg["pair"] != "BTCUSD"
        rows = [[btn("🌐 Market" + (f": {cfg['pair']}" if forex else ""), forex, "menu:forex"),
                 btn("₿ BTC", not forex, "pair:BTCUSD")],
                [btn("🧠 Strategi", False, "menu:strategy")],
                [btn(f"⏱ Timeframe: {cfg['tf']}", False, "menu:tf")],
                [btn("🚀 Jalankan Bot", cfg.get("running", False), "run")],
                [btn("🗺️ Map Timeframe Fibo", False, "map")]]
    return json.dumps({"inline_keyboard": rows})


BANNER = Path(__file__).with_name("banner.jpg")        # opsional: menimpa banner bawaan
_BANNER_ID = {}                                        # file_id Telegram, agar tidak unggah berulang


def banner_bytes():
    """banner.jpg di folder bot jika ada, selain itu banner yang tertanam di file ini."""
    return BANNER.read_bytes() if BANNER.exists() else base64.b64decode(BANNER_B64)


def panel_text(show_map=False):
    """Teks sambutan panel (caption banner). Baris peta memakai <code> agar rata."""
    text = ["<b>Welcome di Black Agent XAU Bot</b>",
            f"{len(PAIRS)} pasar · {len(TFS)} timeframe · 4 strategi", "──────────────",
            "• Market: Forex / BTC (Select Pair)", "• Strategy: Order Flow, SMC, Fibonacci, Absorption Trap",
            "• Timeframe: M1 – H4", "• Execution: Real-time alerts dispatch on confirmed setup"]
    if show_map:
        rows = [f"  {g:<11}{t:<3} ⇒ {e}" + ("/M1" if g == "Scalping" else "") for g, (t, e) in FIBO.items()]
        box = ["┌── PETA TIMEFRAME FIBO ──┐", *rows, "└" + "─" * 25 + "┘"]
        text += ["", *(f"<code>{line}</code>" for line in box)]
    return "\n".join(text)


def send_panel(chat, kb):
    """Kirim banner + teks + tombol dalam satu pesan. Tanpa banner, panel tetap muncul sebagai teks."""
    def _worker():
        data = {"chat_id": chat, "caption": panel_text(), "parse_mode": "HTML", "reply_markup": kb}
        try:
            if "id" in _BANNER_ID:
                api("sendPhoto", photo=_BANNER_ID["id"], **data)
                return
            b = uuid.uuid4().hex
            body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                            for k, v in data.items())
            body += (f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="banner.jpg"\r\n'
                     "Content-Type: image/jpeg\r\n\r\n").encode() + banner_bytes() + f"\r\n--{b}--\r\n".encode()
            url = f"https://api.telegram.org/bot{os.getenv('TELEGRAM_BOT_TOKEN', '')}/sendPhoto"
            res = json.loads(http(url, body, {"Content-Type": f"multipart/form-data; boundary={b}"}, timeout=60))
            _BANNER_ID["id"] = res["result"]["photo"][-1]["file_id"]
        except Exception as ex:
            print("[PANEL] banner gagal:", type(ex).__name__, getattr(ex, "code", ""))
            try:
                api("sendMessage", chat_id=chat, text=panel_text(), parse_mode="HTML", reply_markup=kb)
            except Exception as ex2:
                print("[PANEL] panel gagal:", type(ex2).__name__, getattr(ex2, "code", ""))
    threading.Thread(target=_worker, daemon=True).start()


def api(method, **data):
    url = f"https://api.telegram.org/bot{os.getenv('TELEGRAM_BOT_TOKEN', '')}/{method}"
    wait = int(data.get("timeout", 0))                 # long polling butuh batas waktu lebih panjang
    return json.loads(http(url, urllib.parse.urlencode(data).encode(), timeout=wait + 10) or b"{}")


def ensure_polling():
    """Hapus webhook lama agar getUpdates selalu bisa menerima /start & klik tombol."""
    try:
        api("deleteWebhook", drop_pending_updates="false")
    except Exception as ex:
        print("[WEBHOOK]", type(ex).__name__, getattr(ex, "code", ""))


def _api_bg(method, **data):
    def _worker():
        try:
            api(method, **data)
        except Exception as ex:
            print("[PANEL_BG]", method, type(ex).__name__, getattr(ex, "code", ""))
    threading.Thread(target=_worker, daemon=True).start()


def pilihan(cfg):
    strategi = " & ".join(n for on, n in ((cfg["of"], "Order Flow"), (cfg["smc"], "SMC"), (cfg["fibo"], "Fibo"), (cfg["trap"], "Absorption Trap")) if on)
    return ", ".join((cfg["pair"], strategi or "tanpa strategi",
                      cfg["tf"], cfg["style"]))


def aktif_message(cfg):
    """Pesan konfirmasi (HTML) setelah tombol Jalankan Bot berhasil."""
    strategi = " & ".join(n for on, n in ((cfg["of"], "Order Flow"), (cfg["smc"], "SMC"), (cfg["fibo"], "Fibonacci"),
                                      (cfg["trap"], "Absorption Trap")) if on)
    lines = ["🤖 <b>BLACK AGENT</b>", "✅ Bot Active • Real-time Monitoring", "",
             f"📊 <b>Market:</b> {cfg['pair']}", f"📐 <b>Strategi:</b> {strategi}",
             f"⏱ <b>Timeframe:</b> {cfg['tf']}", f"🎯 <b>Mode:</b> {cfg['style']}"]
    entry = cfg["tf"]
    if cfg["fibo"]:                       # hanya Fibo yang memakai pasangan timeframe tren + entry
        trend, entry = fibo_tfs(cfg)
        lines.append(f"📈 <b>Tren:</b> {trend} (Multi-timeframe Analysis)")
    lines += [f"⚡ <b>Entry:</b> {entry} (Precision Execution)",
              "💰 <b>Risk Management:</b> Atur Keuangan &amp; Lot Bijak",
              "⏳ <i>Status: Standby — Menunggu Setup Valid</i>"]
    if cfg["pair"] != "BTCUSD" and market_closed(time.time()):
        lines += ["", "Pasar forex/emas sedang tutup (akhir pekan). Sinyal muncul setelah pasar buka."]
    return "\n".join(lines)


def start_error(cfg):
    """Alasan bot tidak bisa dijalankan, atau None jika pilihan dan sumber data siap."""
    if not (cfg["of"] or cfg["smc"] or cfg["fibo"] or cfg["trap"]):
        return "pilih minimal 1 strategi (Order Flow, SMC, Fibo, atau Absorption Trap)."
    tf = TFS[fibo_tfs(cfg)[1] if cfg["fibo"] else cfg["tf"]]
    try:
        q = {"symbol": PAIRS[cfg["pair"]][0], "interval": TD_IV[tf], "outputsize": 1,
             "apikey": os.environ.get("TWELVEDATA_API_KEY", "")}
        d = json.loads(http("https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(q), timeout=8))
        if "values" not in d:
            return f"Twelve Data: {d.get('message', 'data kosong')}"
        if (cfg["of"] or cfg["trap"]) and not PAIRS[cfg["pair"]][1]:
            return "Order Flow dan Trap hanya untuk XAUUSD, BTCUSD, EURUSD. Matikan keduanya, pakai SMC atau Fibo."
        if cfg["of"] or cfg["trap"]:
            q = {"symbol": PAIRS[cfg["pair"]][1], "interval": BN_IV[tf], "limit": 1}
            http(FLOW_URL + "?" + urllib.parse.urlencode(q), timeout=8)
    except Exception as ex:
        return f"data tidak bisa diambil ({type(ex).__name__} {getattr(ex, 'code', '')}). Cek internet."
    return None


def panel(st, wait=0):
    """Baca /start dan klik tombol secepat mungkin. Hanya chat di TELEGRAM_CHAT_IDS. Return True jika ada aktivitas, None jika gagal."""
    allowed = {x.strip() for x in os.getenv("TELEGRAM_CHAT_IDS", "").split(",") if x.strip()}
    try:
        res = api("getUpdates", offset=st.get("offset", 0), timeout=wait, allowed_updates='["message","callback_query"]')
        updates = res.get("result", [])
    except Exception as ex:
        code = getattr(ex, "code", "")
        print("[PANEL]", type(ex).__name__, code)
        if code == 409:
            print("[PANEL] Ada bot lain yang memakai token ini (cron/GitHub/VPS lain). Matikan salah satu.")
        return None
    with STATE_LOCK:
        cfg = st["cfg"] = {**DEFAULT, **st.get("cfg", {})}
    used = False
    for u in updates:
        uid = u["update_id"] + 1
        q = u.get("callback_query")
        msg = q["message"] if q else u.get("message", {})
        chat = str(msg.get("chat", {}).get("id", ""))
        if not chat:
            with STATE_LOCK:
                st["offset"] = uid
            continue
        if allowed and chat not in allowed:
            print(f"[PANEL] Abaikan chat_id={chat} (tidak ada di TELEGRAM_CHAT_IDS={sorted(allowed)})")
            with STATE_LOCK:
                st["offset"] = uid
            continue
        used = True
        try:
            if not q:
                cmd = msg.get("text", "").strip().split()[0].split("@")[0].lower() if msg.get("text") else ""
                if cmd in ("/start", "/panel"):
                    with STATE_LOCK:
                        cfg["menu"] = "main"
                        kb = keyboard(cfg)
                        st["offset"] = uid
                    print(f"[PANEL] Fast /start -> chat_id={chat}")
                    send_panel(chat, kb)
                else:
                    with STATE_LOCK:
                        st["offset"] = uid
                continue
            key, _, val = q["data"].partition(":")
            if key == "map":                        # klik: tampilkan peta, klik lagi: sembunyikan
                with STATE_LOCK:
                    kb = keyboard(cfg)
                    st["offset"] = uid
                photo = "photo" in msg
                show = "PETA TIMEFRAME" not in msg.get("caption" if photo else "text", "")
                _api_bg("answerCallbackQuery", callback_query_id=q["id"])
                _api_bg("editMessageCaption" if photo else "editMessageText", chat_id=chat,
                        message_id=msg["message_id"], parse_mode="HTML", reply_markup=kb,
                        **{"caption" if photo else "text": panel_text(show)})
                continue
            note = None
            error = start_error(cfg) if key == "run" else None     # cek data sebelum bot dinyalakan
            with STATE_LOCK:
                if key == "menu":
                    cfg["menu"] = val
                elif key == "pair" and val in PAIRS:
                    if val != cfg["pair"]:
                        cfg["pair"], cfg["running"] = val, False
                        if (cfg["of"] or cfg["trap"]) and not PAIRS[val][1]:
                            cfg["of"] = cfg["trap"] = False
                            cfg["smc"] = cfg["smc"] or not cfg["fibo"]
                            note = f"Order Flow/Trap tidak tersedia untuk {val}."
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0)
                elif key in ("of", "smc", "fibo", "trap"):
                    cfg[key] = not cfg[key]
                    cfg["running"] = False
                    if cfg[key] and key == "fibo":          # Fibo punya timeframe sendiri, jalan sendirian
                        cfg["of"] = cfg["smc"] = cfg["trap"] = False
                        if not fibo_allows(cfg["style"], cfg["tf"]):
                            cfg["tf"] = FIBO[cfg["style"]][0]
                    elif cfg[key]:
                        cfg["fibo"] = False
                        if key == "trap":                   # timeframe awal yang disarankan
                            cfg["tf"] = "M5"
                    st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0)
                elif key == "tf" and val in TFS:
                    if cfg["fibo"]:                  # M15/H1/H4 = tren, M1/M5 = entry Scalping
                        style = next((g for g in FIBO if FIBO[g][0] == val), None)
                        if style or val in ("M1", "M5"):
                            cfg["style"] = style or "Scalping"
                    if cfg["fibo"] and not fibo_allows(cfg["style"], val):
                        note = "Fibo hanya untuk M1, M5, M15, H1, H4."
                    else:
                        cfg["tf"], cfg["running"] = val, False
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0)
                elif key == "style" and val in STYLES:
                    cfg["style"], cfg["running"] = val, False
                    if cfg["fibo"]:
                        cfg["tf"] = FIBO[val][0]
                    st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0)
                elif key == "run":
                    cfg["running"] = not error
                    if error:
                        pesan = f'Bot Gagal ❌ " {pilihan(cfg)} "\nPenyebab: {error}'
                    else:
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0, refresh=True)
                        pesan = aktif_message(cfg)
                    _api_bg("sendMessage", chat_id=chat, text=pesan, **({} if error else {"parse_mode": "HTML"}))
                kb = keyboard(cfg)
                st["offset"] = uid
            _api_bg("answerCallbackQuery", callback_query_id=q["id"], text=note or ("Gagal" if error else "Tersimpan"))
            _api_bg("editMessageReplyMarkup", chat_id=chat, message_id=msg["message_id"], reply_markup=kb)
        except Exception as ex:
            print("[PANEL]", type(ex).__name__, getattr(ex, "code", ""))
            with STATE_LOCK:
                st["offset"] = uid
    return used                      # cfg diterapkan oleh loop utama, bukan di tengah analisa


def save(st):
    with STATE_LOCK:
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(STATE)


def market_closed(now):
    """Perkiraan libur akhir pekan XAUUSD: Jumat 22:00 UTC s/d Minggu 22:00 UTC."""
    d = datetime.fromtimestamp(now, timezone.utc)
    return d.weekday() == 5 or (d.weekday() == 4 and d.hour >= 22) or (d.weekday() == 6 and d.hour < 22)


def switch_pair(st):
    """Simpan posisi pair lama dan ambil posisi pair baru, agar harga emas & BTC tidak tercampur."""
    old = st.get("active_pair", "XAUUSD")
    if old == PAIR:
        return
    park = st.setdefault("park", {})
    park[old] = {k: st.pop(k) for k in ("pos", "smc", "smc_done", "fibo", "fibo_done", "trap") if k in st}
    st.update(park.pop(PAIR, {}))
    st.update(active_pair=PAIR, last=0, wait=0, smc_wait=0, fibo_wait=0, trap_wait=0, status_at=0)
    if any(park[old].get(k) for k in ("pos", "smc", "fibo", "trap")):
        telegram(f"⚠️ Posisi {old} yang masih terbuka TIDAK dipantau selama pair {PAIR} aktif. Cek manual di broker.")


def panel_loop(st):
    """Thread khusus Telegram. Long polling: /start dan klik tombol diterima seketika."""
    while True:
        try:
            used = panel(st, 25)
            if used is None:
                time.sleep(3)
            elif used:
                save(st)
        except Exception as ex:
            print("[PANEL_LOOP]", type(ex).__name__, ex)
            time.sleep(3)


def run(loop=False):
    if not os.getenv("TELEGRAM_BOT_TOKEN"):
        print("[ERROR] TELEGRAM_BOT_TOKEN belum diset!")
    if not os.getenv("TELEGRAM_CHAT_IDS"):
        print("[WARN] TELEGRAM_CHAT_IDS kosong — semua chat_id akan diizinkan sementara untuk memudahkan cek ID.")
    ensure_polling()
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    apply_cfg({**DEFAULT, **st.get("cfg", {})})
    if loop:
        print("[BOT] Mode --loop aktif (thread panel terpisah). Menunggu /start (respon langsung)...")
        t = threading.Thread(target=panel_loop, args=(st,), daemon=True)
        t.start()
    if not loop:
        if panel(st, 0):
            until = time.time() + 15
            while time.time() < until:
                if panel(st, 0):
                    until = time.time() + 15
                else:
                    time.sleep(0.25)
        save(st)
    next_try = 0
    while True:
        try:
            with STATE_LOCK:
                apply_cfg({**DEFAULT, **st.get("cfg", {})})
                refresh = st.pop("refresh", False)
            switch_pair(st)
            now = time.time()
            slot = int(now // TF) * TF - TF
            if not loop or refresh or (now >= next_try and st.get("last", 0) < slot and now % TF >= 1):
                try:
                    events = load_news()
                except Exception as ex:
                    print("[NEWS]", ex)
                    events = []
                c = []
                for _ in range(5):
                    c = fetch_candles(1500 if TF == 60 else 600)
                    if c and (c[-1]["t"] >= slot or c[-1]["t"] < slot - 2 * TF):
                        break                    # sudah terbaru, atau pasar tutup
                    time.sleep(2)
                # data belum terbaru: beri jeda agar kuota Twelve Data tidak habis
                next_try = 0 if c and c[-1]["t"] >= slot else time.time() + (300 if PAIR != "BTCUSD" and market_closed(now) else 30)
                if c and len(c) >= 200 and c[-1]["t"] > st.get("last", 0):
                    set_pip(c)
                    tick(st, c, events, time.time())
                    save(st)
        except Exception as ex:
            print("[ERROR]", type(ex).__name__, ex)
            next_try = time.time() + 30
        if not loop:
            return
        time.sleep(1)


# ---------- order flow: PAXG/USDT Binance (token emas), BUKAN XAUUSD/COMEX ----------
FLOW_URL = "https://data-api.binance.vision/api/v3/klines"
FLOW_MIN = float(os.getenv("FLOW_MIN") or "0.45")          # delta minimal 45% dari volume 3 candle
VOL_MULT = float(os.getenv("VOL_MULT") or "1.35")          # volume 3 candle >= 1.35x rata-rata (hasil grid terbaik)


def fetch_flow(limit=10, end=None):
    q = {"symbol": PAIRS[PAIR][1], "interval": BN_IV[TF], "limit": limit, **({"endTime": end * 1000} if end else {})}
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
    rows = [flow.get(t - TF * i) for i in range(23)]
    if None in rows:
        return None, "data order flow belum lengkap"
    vol, usual = sum(r[1] for r in rows[:3]), 3 * sum(r[1] for r in rows[3:]) / 20
    if not vol or vol < usual:
        return None, f"volume order flow sepi ({vol:.2f} {PAIRS[PAIR][2]})"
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
    lot = lot_size(risk)
    zone = "support" if s == 1 else "resistance"
    return {"s": s, "type": "BUY" if s == 1 else "SELL", "t": t, "entry": round(entry, DP), "risk": risk,
            "sl": round(entry - s * risk, DP), "tp1": round(entry + s * risk * RR1, DP),
            "tp2": round(entry + s * risk * RR2, DP), "lot": lot, "status": "OPEN",
            "rr1": RR1, "rr2": RR2, "hold_sec": HOLD * TF,
            "why": (f"pantulan dari {zone} {level:.{DP}f}, delta candle {now_d / now_v:+.0%} ({PAIRS[PAIR][2]} Binance)"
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
        if not o and x["t"] + TF >= wait and not guard(w, x["t"] + TF):
            o, _ = flow_signal(w, flow)
    out = [f"UJI SINYAL ORDER FLOW {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for label, part in (("Latih", [r for t, r in res if t < cut_t]), ("UJI", [r for t, r in res if t >= cut_t])):
        out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                   f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


# ---------- SMC: bias M15/H1, sweep + CHoCH + OB/FVG di M5, konfirmasi M1 ----------
def fetch_m1(size=30, end=None):
    q = {"symbol": PAIRS[PAIR][0], "interval": "1min", "outputsize": size, "timezone": "UTC",
         "apikey": os.environ["TWELVEDATA_API_KEY"], **({"end_date": end} if end else {})}
    d = json.loads(http("https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(q)))
    if "values" not in d:
        raise RuntimeError(d.get("message", "data M1 kosong"))
    return {int(datetime.fromisoformat(r["datetime"]).replace(tzinfo=timezone.utc).timestamp()):
            {k[0]: float(r[k]) for k in ("open", "high", "low", "close")} for r in d["values"]}


def structure(c, sec):
    """1 = struktur bullish (BOS naik terakhir), -1 = bearish, 0 = belum jelas."""
    bars = {}
    for x in c:
        k = x["t"] // sec
        if k not in bars:
            bars[k] = dict(x)
        else:
            b = bars[k]
            b["h"], b["l"], b["c"] = max(b["h"], x["h"]), min(b["l"], x["l"]), x["c"]
    if (c[-1]["t"] + TF) % sec:
        bars.pop(c[-1]["t"] // sec)             # candle belum lengkap
    w, hi, lo, trend = list(bars.values()), None, None, 0
    for i in range(4, len(w)):
        p = w[i - 2]
        if p["h"] == max(x["h"] for x in w[i - 4:i + 1]):
            hi = p["h"]
        if p["l"] == min(x["l"] for x in w[i - 4:i + 1]):
            lo = p["l"]
        if hi is not None and w[i]["c"] > hi:
            trend = 1
        elif lo is not None and w[i]["c"] < lo:
            trend = -1
    return trend


def smc_setup(c):
    """Return (setup | None, alasan). Logika ditulis untuk BUY; SELL memakai harga yang dicerminkan."""
    hm = datetime.fromtimestamp(c[-1]["t"] + TF, WIB).hour
    if PAIR == "XAUUSD" and hm < 14 and TF <= 900:
        return None, "di luar sesi London/New York"
    s = structure(c, 3 * TF)
    if not s or structure(c, 12 * TF) == -s:
        return None, "bias timeframe besar belum searah"
    w = c[-150:]
    if s == -1:
        w = [{"t": x["t"], "o": -x["o"], "h": -x["l"], "l": -x["h"], "c": -x["c"]} for x in w]
    n, x, a = len(w), w[-1], atr(w)
    for j in range(n - 4, n - 30, -1):
        level = min(k["l"] for k in w[j - 20:j])
        if not (w[j]["l"] < level < w[j]["c"]):
            continue                                            # bukan liquidity sweep
        minor = max(k["h"] for k in w[j - 6:j])
        k = next((i for i in range(j + 1, n - 1) if w[i]["c"] > minor), None)
        if k is None or any(w[i]["c"] < w[j]["l"] for i in range(j + 1, n - 1)):
            continue                                            # belum CHoCH / sudah batal
        poi, kind, ready = None, "OB", k
        for i in range(k - 1, j - 1, -1):
            if w[i]["c"] < w[i]["o"]:
                poi = (w[i]["l"], w[i]["h"])
                break
        if poi is None:
            for m in range(j + 1, min(k + 1, n - 2)):
                if w[m + 1]["l"] > w[m - 1]["h"]:
                    poi, kind, ready = (w[m - 1]["h"], w[m + 1]["l"]), "FVG", max(k, m + 1)
        if poi is None or any(w[i]["l"] <= poi[1] for i in range(ready + 1, n - 1)):
            continue                                            # tidak ada POI / sudah diretest
        if ready >= n - 1 or not (x["l"] <= poi[1] and x["c"] > poi[0]):
            continue
        top = max(k_["h"] for k_ in w[k:n - 1])
        depth = (top - x["l"]) / (top - w[j]["l"]) if top > w[j]["l"] else 0
        entry = x["c"]
        risk = max(entry - (w[j]["l"] - SPREAD * PIP - 0.1 * a), SL_MIN * PIP)
        if risk > 1.7 * SL_MAX * PIP:
            return None, "SL SMC terlalu jauh"
        liq = (max(k_["h"] for k_ in w) - entry) / risk
        rr1, base = SMC_RR
        rr2 = round(liq, 1) if rr1 + 0.5 <= liq <= base + 2 else base
        price, edge = entry * s, w[j]["l"] * s
        return {"mode": "SMC", "s": s, "type": "BUY" if s == 1 else "SELL", "t": x["t"], "key": str(w[j]["t"]),
                "entry": round(price, DP), "risk": risk, "sl": round(price - s * risk, DP),
                "tp1": round(price + s * risk * rr1, DP), "tp2": round(price + s * risk * rr2, DP),
                "rr1": rr1, "rr2": rr2, "hold_sec": 4 * HOLD * TF, "tf": TF, "status": "OPEN",
                "lot": lot_size(risk),
                "why": (f"bias {'bullish' if s == 1 else 'bearish'}, sweep {edge:.{DP}f}, CHoCH {tf_name()}, retest {kind}"
                        + (", masuk zona OTE" if 0.618 <= depth <= 0.79 else ""))}, "OK"
    return None, "belum ada sweep + CHoCH + retest POI"


def m1_confirm(m1, o):
    """Micro-CHoCH atau rejection di M1 pada akhir candle M5 pemicu."""
    rows = [m1[t] for t in sorted(m1) if t < o["t"] + TF][-6:]
    if len(rows) < 6:
        return False
    x, s = rows[-1], o["s"]
    if s == 1 and x["c"] > max(k["h"] for k in rows[1:-1]):
        return True
    if s == -1 and x["c"] < min(k["l"] for k in rows[1:-1]):
        return True
    rng = x["h"] - x["l"]
    wick = min(x["o"], x["c"]) - x["l"] if s == 1 else x["h"] - max(x["o"], x["c"])
    return rng > 0 and wick >= 0.5 * rng and (x["c"] - x["o"]) * s > 0


def smc_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"🧠 SINYAL MASUK\nMode : SMC\n{o['type']} {PAIR} {tf_name()}\n🟡 Entry: ±{o['entry']:.{DP}f}\n🔴 SL: {o['sl']:.{DP}f}\n"
            f"🟢 TP1: {o['tp1']:.{DP}f} ({o['rr1']}R, tutup 50%)\n🟢 TP2: {o['tp2']:.{DP}f} ({o['rr2']}R)\nLot: {lot}\n"
            f"Alasan: {o['why']}, konfirmasi entry\n{entry_warning()}"
            f"Dikirim {wib(now)}\n⚠️ DEMO dulu: belum terbukti.")


def smc_tick(st, c, events, now):
    o = st.get("smc")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + TF)
                count(st, "SMC", before, o["status"])
                text = {"SL": f"⛔ kena SL {o['sl']:.{DP}f}. Struktur setup batal.\nJangan Entry, tunggu sinyal baru.",
                        "TP1": f"🎯 kena TP1 {o['tp1']:.{DP}f}. Tutup 50%, geser SL ke entry.\n"
                               + ("✅ LANJUT sisa: struktur besar masih searah." if structure(c, 3 * TF) == o["s"]
                                  else "💰 TUTUP KEUNTUNGAN: struktur besar tidak searah."),
                        "TP2": f"🎯 kena TP2 {o['tp2']:.{DP}f}.\n💰 TUTUP KEUNTUNGAN: target likuiditas tercapai.",
                        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
                        "TIME": f"⏱️ Batas waktu habis. Tutup di ±{x['c']:.{DP}f}."}[o["status"]]
                telegram(f"Mode : SMC\n{o['type']} @ {o['entry']:.{DP}f}: {text}\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["smc_wait"] = x["t"] + TF + COOLDOWN_SEC
                st["smc"] = o = None
                break
    new_day(st, now)
    if o or now - (c[-1]["t"] + TF) > 600 or now < st.get("smc_wait", 0) or guard(c, now, events):
        return
    cfg = {**DEFAULT, **st.get("cfg", {})}
    if not (cfg.get("running") and cfg["smc"]):
        return
    new, why = smc_setup(c)
    if not new or new["key"] == st.get("smc_done"):
        return
    try:
        if TF in (300, 900) and not m1_confirm(fetch_m1(30), new):
            print("[SMC] menunggu konfirmasi M1")
            return
    except Exception as ex:
        print("[SMC] M1 gagal", type(ex).__name__, ex)
        return
    st["smc"], st["smc_done"] = new, new["key"]
    other = st.get("pos")
    warn = ("⚠️ Arah BERLAWANAN dengan posisi Order Flow yang masih terbuka.\n"
            if other and other["s"] != new["s"] else "")
    telegram(warn + smc_message(new, time.time()))
    png = chart(new, c)
    if png:
        telegram("Grafik sinyal (Mode : SMC)", png, silent=True)


def smc_test():
    c = history(5)
    m1, end = {}, None
    for _ in range(17):                                   # sekitar 2-3 bulan candle M1
        part = fetch_m1(5000, end)
        if not part or (m1 and min(part) >= min(m1)):
            break
        m1.update(part)
        end = datetime.fromtimestamp(min(part), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        time.sleep(10)
    first = max(min(m1), c[300]["t"])
    cut_t = first + (c[-1]["t"] - first) * 0.7
    keys = sorted(m1)
    o, wait, done, res = None, 0, None, []
    for i in range(600, len(c)):
        x = c[i]
        if x["t"] < first:
            continue
        if o:
            r = track(o, x)
            if r is not None:
                res.append((o["t"], r))
                if o["status"] == "SL":
                    wait = x["t"] + TF + COOLDOWN_SEC
                o = None
        w = c[i - 599:i + 1]
        if not o and x["t"] + TF >= wait and not guard(w, x["t"] + TF):
            new, _ = smc_setup(w)
            if new and new["key"] != done:
                p = bisect.bisect_left(keys, new["t"] + TF)
                if m1_confirm({t: m1[t] for t in keys[max(0, p - 6):p]}, new):
                    o, done = new, new["key"]
    out = [f"UJI SMC {wib(first)} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for label, part in (("Latih", [r for t, r in res if t < cut_t]), ("UJI", [r for t, r in res if t >= cut_t])):
        out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                   f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


# ---------- Fibonacci: tren di timeframe besar, entry di zona 50-61.8 pada timeframe kecil ----------
def fibo_setup(c):
    """Return (setup | None, alasan). Ditulis untuk BUY; SELL memakai harga yang dicerminkan."""
    s = structure(c, FIBO_TREND)
    if not s:
        return None, "tren timeframe besar belum jelas"
    w = c if s == 1 else [{"t": k["t"], "o": -k["o"], "h": -k["l"], "l": -k["h"], "c": -k["c"]} for k in c]
    bars = {}
    for k in w:
        b = bars.setdefault(k["t"] // FIBO_TREND, dict(k))
        b["h"], b["l"], b["c"] = max(b["h"], k["h"]), min(b["l"], k["l"]), k["c"]
    if (c[-1]["t"] + TF) % FIBO_TREND:
        bars.pop(c[-1]["t"] // FIBO_TREND, None)        # candle tren belum tutup
    bars = list(bars.values())
    if len(bars) < 35:
        return None, "data tren belum cukup"
    ih = max(range(len(bars) - 30, len(bars)), key=lambda i: bars[i]["h"])
    il = min(range(max(0, ih - 30), ih + 1), key=lambda i: bars[i]["l"])
    high, low, a, x, prev = bars[ih]["h"], bars[il]["l"], atr(w), w[-1], w[-2]
    size = high - low
    if size < 3 * a:
        return None, "ayunan terlalu kecil untuk ditarik Fibo"
    f50, f618, f786 = (high - size * r for r in (0.5, 0.618, 0.786))
    zone = f"zona 50-61.8: {min(f50 * s, f618 * s):.{DP}f} - {max(f50 * s, f618 * s):.{DP}f}"
    top = max((i for i, k in enumerate(w) if k["h"] >= high), default=None)
    if top is None or top >= len(w) - 1:
        return None, f"menunggu koreksi, {zone}"
    after = w[top + 1:]
    if max(k["h"] for k in after) > high or min(k["l"] for k in after) < f786:
        return None, "ayunan sudah berubah atau koreksi terlalu dalam"
    if not (min(x["l"], prev["l"]) <= f50 and x["c"] >= f618):
        return None, f"menunggu harga di {zone}"
    rng = x["h"] - x["l"]
    reject = rng > 0 and min(x["o"], x["c"]) - x["l"] >= 0.5 * rng
    engulf = prev["c"] < prev["o"] and x["c"] > prev["o"]
    breakout = x["c"] > max(k["h"] for k in w[-4:-1])
    if not (x["c"] > x["o"] and (reject or engulf or breakout)):
        return None, f"di {zone}, menunggu candle konfirmasi"
    entry, sl = x["c"], low - 0.1 * a
    tp1, tp2 = high, low + 1.272 * size
    risk = entry - sl
    if risk < SL_MIN * PIP or (tp1 - entry) / risk < 0.8:
        return None, "jarak SL/TP tidak layak"
    kind = "rejection" if reject else "engulfing" if engulf else "break struktur kecil"
    trend_tf = next(k for k, v in TFS.items() if v == FIBO_TREND)
    return {"mode": "FIBO", "s": s, "type": "BUY" if s == 1 else "SELL", "t": x["t"],
            "key": f"{PAIR}-{FIBO_TREND}-{bars[il]['t']}-{bars[ih]['t']}",
            "entry": round(entry * s, DP), "risk": risk, "sl": round(sl * s, DP),
            "tp1": round(tp1 * s, DP), "tp2": round(tp2 * s, DP),
            "rr1": round((tp1 - entry) / risk, 1), "rr2": round((tp2 - entry) / risk, 1),
            "hold_sec": 4 * HOLD * TF, "status": "OPEN", "lot": lot_size(risk),
            "why": f"tren {trend_tf}, Fibo {low * s:.{DP}f} ke {high * s:.{DP}f}, {zone}, {kind}"}, "OK"


def fibo_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"📐 SINYAL MASUK\nMode : Fibo\n{o['type']} {PAIR} {tf_name()}\n🟡 Entry: ±{o['entry']:.{DP}f}\n🔴 SL: {o['sl']:.{DP}f}\n"
            f"🟢 TP1: {o['tp1']:.{DP}f} ({o['rr1']}R, tutup 50%)\n🟢 TP2: {o['tp2']:.{DP}f} ({o['rr2']}R)\nLot: {lot}\n"
            f"Alasan: {o['why']}\n{entry_warning()}Dikirim {wib(now)}\n⚠️ DEMO dulu: belum terbukti.")


def fibo_tick(st, c, events, now):
    o = st.get("fibo")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + TF)
                count(st, "Fibo", before, o["status"])
                text = {"SL": f"⛔ kena SL {o['sl']:.{DP}f}. Ayunan Fibo batal.",
                        "TP1": f"🎯 kena TP1 {o['tp1']:.{DP}f}. Tutup 50%, geser SL ke entry.",
                        "TP2": f"🎯 kena TP2 {o['tp2']:.{DP}f}. Tutup semua.",
                        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
                        "TIME": f"⏱️ Batas waktu habis. Tutup di ±{x['c']:.{DP}f}."}[o["status"]]
                telegram(f"Mode : Fibo\n{o['type']} @ {o['entry']:.{DP}f}: {text}\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["fibo_wait"] = x["t"] + TF + COOLDOWN_SEC
                st["fibo"] = o = None
                break
    new_day(st, now)
    cfg = {**DEFAULT, **st.get("cfg", {})}
    if not (cfg.get("running") and cfg["fibo"]):
        return
    if o or now - (c[-1]["t"] + TF) > 600 or now < st.get("fibo_wait", 0):
        return
    block = guard(c, now, events)
    new, why = (None, "guard: " + block) if block else fibo_setup(c)
    print(wib(now), "[FIBO]", why)
    if new and new["key"] != st.get("fibo_done"):
        st["fibo"], st["fibo_done"] = new, new["key"]
        telegram(fibo_message(new, time.time()))
        png = chart(new, c)
        if png:
            telegram("Grafik sinyal (Mode : Fibo)", png, silent=True)
    elif not new and now - st.get("status_at", 0) >= 3600:
        st["status_at"] = now
        telegram(f"ℹ️ Bot aktif (Fibo {PAIR}, entry {tf_name()}) | {wib(now)}\n{why}", silent=True)


def fibo_test():
    """Uji data historis: python goldrun.py --fibo [btc] [intraday|swing]"""
    args = [a.lower() for a in sys.argv]
    style = "Intraday" if "intraday" in args else "Swing" if "swing" in args else "Scalping"
    apply_cfg({**DEFAULT, "fibo": True, "style": style, "pair": "BTCUSD" if "btc" in args else "XAUUSD",
               "tf": FIBO[style][0]})
    c = history(3)
    cut_t = c[int(len(c) * 0.7)]["t"]
    o, wait, done, res = None, 0, None, []
    for i in range(600, len(c)):
        x, w = c[i], c[i - 599:i + 1]
        set_pip(w)
        if o:
            r = track(o, x)
            if r is not None:
                res.append((o["t"], r))
                if o["status"] == "SL":
                    wait = x["t"] + TF + COOLDOWN_SEC
                o = None
        if not o and x["t"] + TF >= wait and not guard(w, x["t"] + TF):
            new, _ = fibo_setup(w)
            if new and new["key"] != done:
                o, done = new, new["key"]
    out = [f"UJI FIBO {PAIR} {style} {wib(c[0]['t'])} s/d {wib(c[-1]['t'])} (tanpa news)"]
    for label, part in (("Latih", [r for t, r in res if t < cut_t]), ("UJI", [r for t, r in res if t >= cut_t])):
        out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                   f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


# ---------- Absorption Trap: tekanan beli/jual besar yang gagal menggerakkan harga ----------
TRAP_LOOK, TRAP_VOL, TRAP_DELTA, TRAP_BODY = 48, 1.5, 0.35, 0.30


def trap_signal(c, flow):
    """c[-2] = candle penyerapan, c[-1] = konfirmasi. Aturan baru, belum terbukti."""
    if len(c) < TRAP_LOOK + 2:
        return None, "data belum cukup"
    k, x = c[-2], c[-1]
    rows = [flow.get(b["t"]) for b in c[-22:-1]]
    if None in rows:
        return None, "data order flow belum lengkap"
    delta, vol = rows[-1]
    usual = sum(r[1] for r in rows[:-1]) / 20
    if not vol or vol < TRAP_VOL * usual:
        return None, "volume belum cukup besar"
    if abs(delta) / vol < TRAP_DELTA:
        return None, "delta belum cukup kuat"
    if abs(k["c"] - k["o"]) > TRAP_BODY * (k["h"] - k["l"]):
        return None, "harga masih bergerak, belum terserap"
    s = -1 if delta > 0 else 1                  # pembeli terserap = SELL, penjual terserap = BUY
    before = c[-TRAP_LOOK - 2:-2]
    if s == -1 and not (k["h"] >= max(b["h"] for b in before) and x["c"] < k["l"]):
        return None, "belum ada jebakan di puncak"
    if s == 1 and not (k["l"] <= min(b["l"] for b in before) and x["c"] > k["h"]):
        return None, "belum ada jebakan di dasar"
    a, entry = atr(c), x["c"]
    edge = min(k["l"], x["l"]) if s == 1 else max(k["h"], x["h"])
    risk = (entry - (edge - s * 0.2 * a)) * s
    if risk > SL_MAX * PIP:
        return None, "SL terlalu jauh"
    risk = max(risk, SL_MIN * PIP)
    return {"mode": "TRAP", "s": s, "type": "BUY" if s == 1 else "SELL", "t": x["t"], "entry": round(entry, DP),
            "risk": risk, "sl": round(entry - s * risk, DP), "tp1": round(entry + s * risk, DP),
            "tp2": round(entry + s * risk * 2, DP), "rr1": 1.0, "rr2": 2.0, "hold_sec": HOLD * TF,
            "status": "OPEN", "lot": lot_size(risk),
            "why": (f"{'penjual' if s == 1 else 'pembeli'} terserap di {'dasar' if s == 1 else 'puncak'}, "
                    f"delta {delta / vol:+.0%}, volume {vol / usual:.1f}x rata-rata")}, "OK"


def trap_message(o, now):
    lot = f"{o['lot']:.2f}" if o["lot"] >= 0.01 else "modal terlalu kecil, LEWATI"
    return (f"🪤 SINYAL MASUK\nMode : Absorption Trap\n{o['type']} {PAIR} {tf_name()}\n🟡 Entry: ±{o['entry']:.{DP}f}\n"
            f"🔴 SL: {o['sl']:.{DP}f}\n🟢 TP1: {o['tp1']:.{DP}f} (1R, tutup 50%)\n🟢 TP2: {o['tp2']:.{DP}f} (2R)\nLot: {lot}\n"
            f"Alasan: {o['why']}\n{entry_warning()}Dikirim {wib(now)}\n⚠️ DEMO dulu: belum terbukti.")


def trap_tick(st, c, events, now):
    o = st.get("trap")
    if o:
        for x in [x for x in c if x["t"] > max(st.get("last", 0), o["t"])]:
            before = o["status"]
            r = track(o, x)
            if o["status"] != before:
                new_day(st, x["t"] + TF)
                count(st, "Trap", before, o["status"])
                text = {"SL": f"⛔ kena SL {o['sl']:.{DP}f}. Jebakan batal.",
                        "TP1": f"🎯 kena TP1 {o['tp1']:.{DP}f}. Tutup 50%, geser SL ke entry.",
                        "TP2": f"🎯 kena TP2 {o['tp2']:.{DP}f}. Tutup semua.",
                        "BE": "➖ sisa posisi kembali ke entry. Tutup.",
                        "TIME": f"⏱️ Batas waktu habis. Tutup di ±{x['c']:.{DP}f}."}[o["status"]]
                telegram(f"Mode : Absorption Trap\n{o['type']} @ {o['entry']:.{DP}f}: {text}\n" + score(st))
            if r is not None:
                if o["status"] == "SL":
                    st["trap_wait"] = x["t"] + TF + COOLDOWN_SEC
                st["trap"] = o = None
                break
    new_day(st, now)
    cfg = {**DEFAULT, **st.get("cfg", {})}
    if not (cfg.get("running") and cfg["trap"] and PAIRS[PAIR][1]):
        return
    if o or now - (c[-1]["t"] + TF) > 600 or now < st.get("trap_wait", 0):
        return
    block = guard(c, now, events)
    try:
        new, why = (None, "guard: " + block) if block else trap_signal(c, fetch_flow(40))
    except Exception as ex:
        new, why = None, f"data order flow gagal ({type(ex).__name__} {getattr(ex, 'code', '')})"
    print(wib(now), "[TRAP]", why)
    if new:
        st["trap"] = new
        telegram(trap_message(new, time.time()))
        png = chart(new, c)
        if png:
            telegram("Grafik sinyal (Mode : Absorption Trap)", png, silent=True)
    elif not cfg["of"] and now - st.get("status_at", 0) >= 3600:
        st["status_at"] = now
        telegram(f"ℹ️ Bot aktif (Trap {PAIR}, entry {tf_name()}) | {wib(now)}\n{why}", silent=True)


def trap_test():
    """Bandingkan timeframe: python goldrun.py --trap [btc]"""
    pair = "BTCUSD" if "btc" in [a.lower() for a in sys.argv] else "XAUUSD"
    out = [f"UJI ABSORPTION TRAP {pair} (tanpa news)"]
    for name in ("M5", "M15"):
        apply_cfg({**DEFAULT, "pair": pair, "tf": name})
        c = history(5)
        flow = flow_history(c[0]["t"] - 30 * TF, c[-1]["t"])
        cut_t = c[int(len(c) * 0.7)]["t"]
        o, wait, res = None, 0, []
        for i in range(300, len(c)):
            x, w = c[i], c[i - 299:i + 1]
            set_pip(w)
            if o:
                r = track(o, x)
                if r is not None:
                    res.append((o["t"], r))
                    if o["status"] == "SL":
                        wait = x["t"] + TF + COOLDOWN_SEC
                    o = None
            if not o and x["t"] + TF >= wait and not guard(w, x["t"] + TF):
                o, _ = trap_signal(w, flow)
        out.append(f"\n{name}: {wib(c[0]['t'])} s/d {wib(c[-1]['t'])}")
        for label, part in (("Latih", [r for t, r in res if t < cut_t]), ("UJI", [r for t, r in res if t >= cut_t])):
            out.append(f"{label}: {len(part)} trade, winrate {sum(r > 0 for r in part) / len(part):.0%}, "
                       f"total {sum(part):+.1f}R" if part else f"{label}: 0 trade")
    telegram("\n".join(out))


# ---------- banner panel (JPEG, base64) ----------
BANNER_B64 = """
/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAMCAgMCAgMDAwMEAwMEBQgFBQQEBQoHBwYIDAoMDAsKCwsNDhIQDQ4RDgsLEBYQERMUFRUVDA8XGBYUGBIU
FRT/2wBDAQMEBAUEBQkFBQkUDQsNFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBT/wAARCAPAB4ADASIAAhEB
AxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS
0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKz
tLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgEC
BAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpj
ZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6
/9oADAMBAAIRAxEAPwD8zKKKK1ICiiigAooooAKctNpy0ALRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSxVp1NWnUFIKKKKACiiigAooooAKKKKAC
iiigAooooJClWkpVoBC0UUUFBRRRQAUUUUAFFFFABRRRQJhSr1pKVetMQ6iiiqAKKKKllIKKKKQBRRRQAUUUUAPoooqyQooooAKKKKACiiikwQUUUVJQ
UUUU0AU4dKbTh0qhMKKKKBBRRRQAUUUUAFFFFABRRRQUgooooAKeOlMp46UCYUUUUCCiiigAooooAKKKKACiiigEFFFFBQ4dKWkHSloJYUUUUAFFFFAB
RRRQAUUUUAFFFFABSr0pKVelA+gtFFFAgooooAKKKKACiiigAooooAKKKKACnLTactNgLRRRSAKKKKACiiigAooooAKKKKsAooopAFFFFSAq06mrTqAC
iiigAooopoAoooqgCiiigAoooqWAUUUUgClWkpVoAWiiiqAKKKKYBRRRQAUUUUAFFFFSwCiiimgCiiimA5aWkWloAKKKKACiiigAooooAKKKKACiiigA
ooooAKVaSlWgB1FFFABRRRQAUUUUAFFFFABRRRQAUUUUAFKtJSrQJi0UUUAgooooGFFFFABRRRQAUUUUAKOtOpo606glhRRRQIKKKKBoKKKKCgooooAK
cOlNpw6UEsWiiigQUUUUAFFFFABRRRQAUUUUFIVelLSL0paBMKKKKBBRRRQBx9FFFYmoUUUUAFFFFABTlptOWgBaKKKACiiigAooooAKKKKACiiigAoo
ooAKKKKCWKtOpq06gpBRRRQAUUUUAFFFFABRRRQAUUUUAFFFFBIUq0lKtAIWiiigoKKKKACiiigAooooAKKKKBMKVetJSr1piHUUUVQBRRRUspBRRRSA
KKKKACiiigB9FFFWSFFFFABRRRQAUUUUmCCiiipKCiiimgCnDpTacOlUJhRRRQIKKKKACiiigAooooAKKKKCkFFFFABTx0plPHSgTCiiigQUUUUAFFFF
ABRRRQAUUUUAgooooKHDpS0g6UtBLCiiigAooooAKKKKACiiigAooooAKVelJSr0oH0FooooEFFFFABRRRQAUUUUAFFFFABRRRQAU5abTlpsBaKKKQBR
RRQAUUUUAFFFFABRRRVgFFFFIAoooqQFWnU1adQAUUUUAFFFFNAFFFFUAUUUUAFFFFSwCiiikAUq0lKtAC0UUVQBRRRTAKKKKACiiigAoooqWAUUUU0A
UUUUwHLS0i0tABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABSrSUq0AOooooAKKKKACiiigAooooAKKKKACiiigApVpKVaBMWiiigEFFFFAwooooAKKKKA
CiiigBR1p1NHWnUEsKKKKBBRRRQNBRRRQUFFFFABTh0ptOHSgli0UUUCCiiigAooooAKKKKACiiigpCr0paRelLQJhRRRQIKKKKAOPooorE1CiiigAoo
ooAKctNpy0ALRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSxVp1NWnUFIKKKKACiiigAooooAKKKKACiiigAooooJClWkpVoBC0UUUFBRRRQAUUUUA
FFFFABRRRQJhSr1pKVetMQ6iiiqAKKKKllIKKKKQBRRRQAUUUUAPoooqyQooooAKKKKACiiikwQUUUVJQUUUU0AU4dKbTh0qhMKKKKBBRRRQAUUUUAFF
FFABRRRQUgooooAKeOlMp46UCYUUUUCCiiigAooooAKKKKACiiigEFFFFBQ4dKWkHSloJYUUUUAFFFFABRRRQAUUUUAFFFFABSr0pKVelA+gtFFFAgoo
ooAKKKKACiiigAooooAKKKKACnLTactNgLRRRSAKKKKACiiigAooooAKKKKsAooopAFFFFSAq06mrTqACiiigAooopoAoooqgCiiigAoooqWAUUUUgCl
WkpVoAWiiiqAKKKKYBRRRQAUUUUAFFFFSwCiiimgCiiimA5aWkWloAKKKKACiiigAooooAKKKKACiiigAooooAKVaSlWgB1FFFABRRRQAUUUUAFFFFAB
RRRQAUUUUAFKtJSrQJi0UUUAgooooGFFFFABRRRQAUUUUAKOtOpo606glhRRRQIKKKKBoKKKKCgooooAKcOlNpw6UEsWiiigQUUUUAFFFFABRRRQAUUU
UFIVelLSL0paBMKKKKBBRRRQBx9FFFYmoUUUUAFFFFABTlptOWgBaKKKACiiigAooooAKKKKACiiigAooooAKKKKCWKtOpq06gpBRRRQAUUUUAFFFFAB
RRRQAUUUUAFFFFBIUq0lKtAIWiiigoKKKKACiiigAooooAKKKKBMKVetJSr1piHUUUVQBRRRUspBRRRSAKKKKACiiigB9FFFWSFFFFABRRRQAUUUUmCC
iiipKCiiimgCnDpTacOlUJhRRRQIKKKKACiiigAooooAKKKKCkFFFFABTx0plPHSgTCiiigQUUUUAFFFFABRRRQAUUUUAgooooKHDpS0g6UtBLCiiigA
ooooAKKKKACiiigAooooAKVelJSr0oH0FooooEFFFFABRRRQAUUUUAFFFFABRRRQAU5abTlpsBaKKKQBRRRQAUUUUAFFFFABRRRVgFFFFIAoooqQFWnU
1adQAUUUUAFFFFNAFFFFUAUUUUAFFFFSwCiiikAUq0lKtAC0UUVQBRRRTAKKKKACiiigAoooqWAUUUU0AUUUUwHLS0i0tABRRRQAUUUUAFFFFABRRRQA
UUUUAFFFFABSrSUq0AOooooAKKKKACiiigAooooAKKKKACiiigApVpKVaBMWiiigEFFFFAwooooAKKKKACiiigBR1p1NHWnUEsKKKKBBRRRQNBRRRQUF
FFFABTh0ptOHSgli0UUUCCiiigAooooAKKKKACiiigpCr0paRelLQJhRRRQIKKKKAOPooorE1CiiigAooooAKctNpy0ALRRRQAUUUUAFFFFABRRRQAUU
UUAFFFFABRRRQSxVp1NWnUFIKKKKACiiigAooooAKKKKACiiigAooooJClWkpVoBC0UUUFBRRRQAUUUUAFFFFABRRRQJhSr1pKVetMQ6iiiqAKKKKllI
KKKKQBRRRQAUUUUAPoooqyQooooAKKKKACiiikwQUUUVJQUUUU0AU4dKbTh0qhMKKKKBBRRRQAUUUUAFFFFABRRRQUgooooAKeOlMp46UCYUUUUCCiii
gAooooAKKKKACiiigEFFFFBQ4dKWkHSloJYUUUUAFFFFABRRRQAUUUUAFFFFABSr0pKVelA+gtFFFAgooooAKKKKACiiigAooooAKKKKACnLTactNgLR
RRSAKKKKACiiigAooooAKKKKsAooopAFFFFSAq06mrTqACiiigAooopoAoooqgCiiigAoooqWAUUUUgClWkpVoAWiiiqAKKKKYBRRRQAUUUUAFFFFSwC
iiimgCiiimA5aWkWloAKKKKACiiigAooooAKKKKACiiigAooooAKVaSlWgB1FFFABRRRQAUUUUAFFFFABRRRQAUUUUAFKtJSrQJi0UUUAgooooGFFFFA
BRRRQAUUUUAKOtOpo606glhRRRQIKKKKBoKKKKCgooooAKcOlNpw6UEsWiiigQUUUUAFFFFABRRRQAUUUUFIVelLSL0paBMKKKKBBRRRQBx9FFFYmoUU
UUAFFFFABTlptOWgBaKKKACiiigAooooAKKKKACiiigAooooAKKKKCWKtOpq06gpBRRRQAUUUUAFFFFABRRRQAUUUUAFFFFBIUq0lKtAIWiiigoKKKKA
CiiigAooooAKKKKBMKVetJSr1piHUUUVQBRRRUspBRRRSAKKKKACiiigB9FFFWSFFFFABRRRQAUUUUmCCiiipKCiiimgCnDpTacOlUJhRRRQIKKKKACi
iigAooooAKKKKCkFFFFABTx0plPHSgTCiiigQUUUUAFFFFABRRRQAUUUUAgooooKHDpS0g6UtBLCiiigAooooAKKKKACiiigAooooAKVelJSr0oH0Foo
ooEFFFFABRRRQAUUUUAFFFFABRRRQAU5abTlpsBaKKKQBRRRQAUUUUAFFFFABRRRVgFFFFIAoooqQFWnU1adQAUUUUAFFFFNAFFFFUAUUUUAFFFFSwCi
iikAUq0lKtAC0UUVQBRRRTAKKKKACiiigAoooqWAUUUU0AUUUUwHLS0i0tABRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABSrSUq0AOooooAKKKKACiiigA
ooooAKKKKACiiigApVpKVaBMWiiigEFFFFAwooooAKKKKACiiigBR1p1NHWnUEsKKKKBBRRRQNBRRRQUFFFFABTh0ptOHSgli0UUUCCiiigAooooAKKK
KACiiigpCr0paRelLQJhRRRQIKKKKAOPooorE1CiiigAooooAKctNpy0ALRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSxVp1NWnUFIKKKKACiiigA
ooooAKKKKACiiigAooooJClWkpVoBC0UUUFBRRRQAUUUUAFFFFABRRRQJhSr1pKVetMQ6iiiqAKKKKllIKKKKQBRRRQAUUUUAPoooqyQooooAKKKKACi
iikwQUUUVJQUUUU0AU4dKbTh0qhMKKKKBBRRRQAUUUUAFFFFABRRRQUgooooAKeOlMp46UCYUUUUCCiiigAooooAKKKKACiiigEFFFFBQ4dKWkHSloJY
UUUUAFFFFABRRRQAUUUUAFFFFABSr0pKVelA+gtFFFAgooooAKKKKACiiigAooooAKKKKACnLTactNgLRRRSAKKKKACiiigAooooAKKKKsAooopAFFFF
SAq06mrTqACiiigAooopoAoooqgCiiigAoooqWAUUUUgClWkpVoAWiiiqAKKKKYBRRRQAUUUUAFFFFSwCiiimgCiiimA5aWkWloAKKKKACiiigAooooA
KKKKACiiigAooooAKVaSlWgB1FFFABRRRQAUUUUAFFFFABRRRQAUUUUAFKtJSrQJi0UUUAgooooGFFFFABRRRQAUUUUAKOtOpo606glhRRRQIKKKKBoK
KKKCgooooAKcOlNpw6UEsWiiigQUUUUAFFFFABRRRQAUUUUFIVelLSL0paBMKKKKBBRRRQBx9FFFYmoUUUUAFFFFABTlptOWgBaKKKACiiigAooooAKK
KKACiiigAooooAKKKKCWKtOpq06gpBRRRQAUUUUAFFFFABRRRQAUUUUAFFFFBIUq0lKtAIWiiigoKKKKACiiu9+CfwP8X/tBeObfwr4N043l848ye5ly
tvaRd5JX/hX9T2qZSUVdjSb0RwVFfoO3/BKW3sNOWPUvippseuqo8yyt4gyI3+8ecfhXiXxM/wCCffxQ8Cx3N3pNvaeMtNiBbztGk8yQj/d9a4I5jhZT
5OfU6Hh6iV7HzLRU+o2Nxo129rqVvNp11GSGhuomRwfpirPh7w9qni7VYtM0LTbvWdQlOEtrKFndv0ru542vfQ53F3tYz6VetfVHgL/gnL8UvENquoeK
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
skKKKKACiiigAooopMEFFFFSUFFFFNAFOHSm04dKoTCiiigQUUUUAFFFFABRRRQAUUUUFIKKKKACnjpTKeOlAmFFFFAgooooAKKKKACiiigAooooBBRR
RQUOHSlpB0paCWFFFFABRRRQAUUUUAFFFFABRRRQAUq9KSlXpQPoLRRRQIKKKKACiiigAooooAKKKKACiiigApy02nLTYC0UUUgCiiigAooooAKKKKAC
iiirAKKKKQBRRRUgKtOpq06gAooooAKKKKaAKKKKoAooooAKKKKlgFFFFIApVpKVaAFoooqgCiiimAUUUUAFFFFABRRRUsAooopoAooopgOWlpFpaACi
iigAooooAKKKKACiiigAooooAKKKKAClWkpVoAdRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABSrSUq0CYtFFFAIKKKKBhRRRQAUUUUAFFFFACjrTqaOtOo
JYUUUUCCiiigaCiiigoKKKKACnDpTacOlBLFooooEFFFFABRRRQAUUUUAFFFFBSFXpS0i9KWgTCiiigQUUUUAcfRRRWJqFFFFABRRRQAU5abTloAWiii
gAooooAKKKKACiiigAooooAKKKKACiiiglirTqatOoKQUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSFKtJSrQCFooooKCiiigAooooAKKKKACiiigTClXr
SUq9aYh1FFFUAUUUVLKQUUUUgCiiigAooooAfRRRVkhRRRQAUUUUAFFFFJggoooqSgooopoApw6U2nDpVCYUUUUCCiiigAooooAKKKKACiiigpBRRRQA
U8dKZTx0oEwooooEFFFFABRRRQAUUUUAFFFFAIKKKKChw6UtIOlLQSwooooAKKKKACiiigAooooAKKKKAClXpSUq9KB9BaKKKBBRRRQAUUUUAFFFFABR
RRQAUUUUAFOWm05abAWiiikAUUUUAFFFFABRRRQAUUUVYBRRRSAKKKKkBVp1NWnUAFFFFABRRRTQBRRRVAFFFFABRRRUsAooopAFKtJSrQAtFFFUAUUU
UwCiiigAooooAKKKKlgFFFFNAFFFFMBy0tItLQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUq0lKtADqKKKACiiigAooooAKKKKACiiigAooooAKVaSl
WgTFooooBBRRRQMKKKKACiiigAooooAUdadTR1p1BLCiiigQUUUUDQUUUUFBRRRQAU4dKbTh0oJYtFFFAgooooAKKKKACiiigAooooKQq9KWkXpS0CYU
UUUCCiiigDj6KKKxNQooooAKKKKACnLTactAC0UUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUEsVadTVp1BSCiiigAooooAKKKKACiiigAooooAKKKKC
QpVpKVaAQtFFFBQUUUUAFFFFABRRRQAUUUUCYUq9aSlXrTEOoooqgCiiipZSCiiikAUUUUAFFFFAD6KKKskKKKKACiiigAooopMEFFFFSUFFFFNAFOHS
m04dKoTCiiigQUUUUAFFFFABRRRQAUUUUFIKKKKACnjpTKeOlAmFFFFAgooooAKKKKACiiigAooooBBRRRQUOHSlpB0paCWFFFFABRRRQAUUUUAFFFFA
BRRRQAUq9KSlXpQPoLRRRQIKKKKACiiigAooooAKKKKACiiigApy02nLTYC0UUUgCiiigAooooAKKKKACiiirAKKKKQBRRRUgKtOpq06gAooooAKKKKa
AKKKKoAooooAKKKKlgFFFFIApVpKVaAFoooqgCiiimAUUUUAFFFFABRRRUsAooopoAooopgOWlpFpaACiiigAooooAKKKKACiiigAooooAKKKKAClWkp
VoAdRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABSrSUq0CYtFFFAIKKKKBhRRRQAUUUUAFFFFACjrTqaOtOoJYUUUUCCiiigaCiiigoKKKKACnDpTacOlBL
FooooEFFFFABRRRQAUUUUAFFFFBSFXpS0i9KWgTCiiigQUUUUAcfRRRWJqFFFFABRRRQAU5abTloAWiiigAooooAKKKKACiiigAooooAKKKKACiiigli
rTqatOoKQUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSFKtJSrQCFooooKCiiigAooooAKKKKACiiigTClXrSUq9aYh1FFFUAUUUVLKQUUUUgCiiigAoooo
AfRRRVkhRRRQAUUUUAFFFFJggoooqSgooopoApw6U2nDpVCYUUUUCCiiigAooooAKKKKACiiigpBRRRQAU8dKZTx0oEwooooEFFFFABRRRQAUUUUAFFF
FAIKKKKChw6UtIOlLQSwooooAKKKKACiiigAooooAKKKKAClXpSUq9KB9BaKKKBBRRRQAUUUUAFFFFABRRRQAUUUUAFOWm05abAWiiikAUUUUAFFFFAB
RRRQAUUUVYBRRRSAKKKKkBVp1NWnUAFFFFABRRRTQBRRRVAFFFFABRRRUsAooopAFKtJSrQAtFFFUAUUUUwCiiigAooooAKKKKlgFFFFNAFFFFMBy0tI
tLQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUq0lKtADqKKKACiiigAooooAKKKKACiiigAooooAKVaSlWgTFooooBBRRRQMKKKKACiiigAooooAUdad
TR1p1BLCiiigQUUUUDQUUUUFBRRRQAU4dKbTh0oJYtFFFAgooooAKKKKACiiigAooooKQq9KWkXpS0CYUUUUCCiiigDj6KKKxNQooooAKKKKACnLTact
AC0UUUAFFFFABRRRQAUUUUAFFFFABRRRQAUUUUEsVadTVp1BSCiiigAooooAKKKKACiiigAooooAKKKKCQpVpKVaAQtFFFBQUUUUAFFFFABRRRQAUUUU
CYUq9aSlXrTEOoooqgCiiipZSCiiikAUUUUAFFFFAD6KKKskKKKKACiiigAooopMEFFFFSUFFFFNAFOHSm04dKoTCiiigQUUUUAFFFFABRRRQAUUUUFI
KKKKACnjpTKeOlAmFFFFAgooooAKKKKACiiigAooooBBRRRQUOHSlpB0paCWFFFFABRRRQAUUUUAFFFFABRRRQAUq9KSlXpQPoLRRRQIKKKKACiiigAo
oooAKKKKACiiigApy02nLTYC0UUUgCiiigAooooAKKKKACiiirAKKKKQBRRRUgKtOpq06gAooooAKKKKaAKKKKoAooooAKKKKlgFFFFIApVpKVaAFooo
qgCiiimAUUUUAFFFFABRRRUsAooopoAooopgOWlpFpaACiiigAooooAKKKKACiiigAooooAKKKKAClWkpVoAdRRRQAUUUUAFFFFABRRRQAUUUUAFFFFA
BSrSUq0CYtFFFAIKKKKBhRRRQAUUUUAFFFFACjrTqaOtOoJYUUUUCCiiigaCiiigoKKKKACnDpTacOlBLFooooEFFFFABRRRQAUUUUAFFFFBSFXpS0i9
KWgTCiiigQUUUUAcfRRRWJqFFFFABRRRQAU5abTloAWiiigAooooAKKKKACiiigAooooAKKKKACiiiglirTqatOoKQUUUUAFFFFABRRRQAUUUUAFFFFA
BRRRQSFKtJSrQCFooooKCiiigAooooAKKKKACiiigTClXrSUq9aYh1FFFUAUUUVLKQUUUUgCiiigAooooAfRRRVkhRRRQAUUUUAFFFFJggoooqSgooop
oApw6U2nDpVCYUUUUCCiiigAooooAKKKKACiiigpBRRRQAU8dKZTx0oEwooooEFFFFABRRRQAUUUUAFFFFAIKKKKChw6UtIOlLQSwooooAKKKKACiiig
AooooAKKKKAClXpSUq9KB9BaKKKBBRRRQAUUUUAFFFFABRRRQAUUUUAFOWm05abAWiiikAUUUUAFFFFABRRRQAUUUVYBRRRSAKKKKkBVp1NWnUAFFFFA
BRRRTQBRRRVAFFFFABRRRUsAooopAFKtJSrQAtFFFUAUUUUwCiiigAooooAKKKKlgFFFFNAFFFFMBy0tItLQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQ
AUq0lKtADqKKKACiiigAooooAKKKKACiiigAooooAKVaSlWgTFooooBBRRRQMKKKKACiiigAooooAUdadTR1p1BLCiiigQUUUUDQUUUUFBRRRQAU4dKb
Th0oJYtFFFAgooooAKKKKACiiigAooooKQq9KWkXpS0CYUUUUCCiiigDj6KKKxNQooooAKKKKACnLTactAC0UUUAFFFFABRRRQAUUUUAFFFFABRRRQAU
UUUEsVadTVp1BSCiiigAooooAKKKKACiiigAooooAKKKKCQpVpKVaAQtFFFBQUUUUAFFFFABRRRQAUUUUCYUq9aSlXrTEOoooqgCiiipZSCiiikAUUUU
AFFFFAD6KKKskKKKKACiiigAooopMEFFFFSUFFFFNAFOHSm04dKoTCiiigQUUUUAFFFFABRRRQAUUUUFIKKKKACnjpTKeOlAmFFFFAgooooAKKKKACii
igAooooBBRRRQUOHSlpB0paCWFFFFABRRRQAUUUUAFFFFABRRRQAUq9KSlXpQPoLRRRQIKKKKACiiigAooooAKKKKACiiigApy02nLTYC0UUUgCiiigA
ooooAKKKKACiiirAKKKKQBRRRUgKtOpq06gAooooAKKKKaAKKKKoAooooAKKKKlgFFFFIApVpKVaAFoooqgCiiimAUUUUAFFFFABRRRUsAooopoAooop
gOWlpFpaACiiigAooooAKKKKACiiigAooooAKKKKAClWkpVoAdRRRQAUUUUAFFFFABRRRQAUUUUAFFFFABSrSUq0CYtFFFAIKKKKBhRRRQAUUUUAFFFF
ACjrTqaOtOoJYUUUUCCiiigaCiiigoKKKKACnDpTacOlBLFooooEFFFFABRRRQAUUUUAFFFFBSFXpS0i9KWgTCiiigQUUUUAcfRRRWJqFFFFABRRRQAU
5abTloAWiiigAooooAKKKKACiiigAooooAKKKKACiiiglirTqatOoKQUUUUAFFFFABRRRQAUUUUAFFFFABRRRQSFKtJSrQCFooooKCiiigAooooAKKKK
ACiiigTClXrSUq9aYh1FFFUAUUUVLKQUUUUgCiiigAooooAfRRRVkhRRRQAUUUUAFFFFJggoooqSgooopoApw6U2nDpVCYUUUUCCiiigAooooAKKKKAC
iiigpBRRRQAU8dKZTx0oEwooooEFFFFABRRRQAUUUUAFFFFAIKKKKChw6UtIOlLQSwooooAKKKKACiiigAooooAKKKKAClXpSUq9KB9BaKKKBBRRRQAU
UUUAFFFFABRRRQAUUUUAFOWm05abAWiiikAUUUUAFFFFABRRRQAUUUVYBRRRSAKKKKkBVp1NWnUAFFFFABRRRTQBRRRVAFFFFABRRRUsAooopAFKtJSr
QAtFFFUAUUUUwCiiigAooooAKKKKlgFFFFNAFFFFMBy0tItLQAUUUUAFFFFABRRRQAUUUUAFFFFABRRRQAUq0lKtADqKKKACiiigAooooAKKKKACiiig
AooooAKVaSlWgTFooooBBRRRQMKKKKACiiigAooooAUdadTR1p1BLCiiigQUUUUDQUUUUFBRRRQAU4dKbTh0oJYtFFFAgooooAKKKKACiiigAooooKQq
9KWkXpS0CYUUUUCCiiigD//Z
"""


if __name__ == "__main__":
    if "--backtest" in sys.argv:
        orderflow_test()
    elif "--fibo" in sys.argv:
        fibo_test()
    elif "--trap" in sys.argv:
        trap_test()
    elif "--smc" in sys.argv:
        smc_test()
    elif "--orderflow" in sys.argv:
        orderflow_test()
    elif "--test" in sys.argv:
        c = fetch_candles()
        set_pip(c)
        p = c[-1]["c"]
        demo = {"mode": "CONTOH, BUKAN SINYAL", "type": "BUY", "entry": p, "sl": p - 3, "tp1": p + 3, "tp2": p + 5.4}
        png = chart(demo, c)
        if png:
            telegram(f"Grafik candle asli s/d {wib(c[-1]['t'] + 300)}. Garis hanya CONTOH, BUKAN SINYAL.", png)
        telegram(f"✅ Tes: data masuk, {PAIR} {c[-1]['c']:.{DP}f}\nStatus guard: {guard(c, time.time()) or 'lolos'}\n"
                 f"Sinyal sekarang: hanya dari order flow (filtered)")
        try:
            f = fetch_flow()
            d, v = f[max(f)]
            telegram(f"✅ Order flow PAXG masuk: delta {d:+.2f} dari volume {v:.2f} (candle {wib(max(f))})")
        except Exception as ex:
            telegram(f"❌ Order flow gagal: {type(ex).__name__} {getattr(ex, 'code', '')}. "
                     "Selama ini gagal, tidak ada sinyal.")
    else:
        # default menyala terus; sekali jalan hanya untuk --once atau GitHub Actions
        run("--loop" in sys.argv or ("--once" not in sys.argv and not os.getenv("GITHUB_ACTIONS")))
