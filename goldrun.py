#!/usr/bin/env python3
"""Gold Run Scalping XAUUSD M5.
Mode: tanpa argumen / --loop (VPS/PC, menu langsung keluar) | --once (GitHub/cron, menu menunggu jadwal)
      --test | --backtest | --smc | --fibo [btc] [intraday|swing]
Env : TWELVEDATA_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_IDS, ACCOUNT_EQUITY
Catatan: data tidak memuat spread broker. "Spread guard" memakai perkiraan (jam, news, lonjakan).
"""
import bisect, io, json, os, sys, threading, time, uuid, urllib.parse, urllib.request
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
DEFAULT = {"pair": "XAUUSD", "of": True, "smc": True, "fibo": False, "tf": "M5", "style": "Scalping", "running": False}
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
    lines = [f"{m}: Win {by.get(m, [0, 0])[0]} | Lose {by.get(m, [0, 0])[1]}" for m in ("Order Flow", "SMC", "Fibo")]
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


BANNER = Path(__file__).with_name("banner.jpg")        # taruh di folder yang sama dengan goldrun.py
_BANNER_ID = {}                                        # file_id Telegram, agar tidak unggah berulang


def panel_text(show_map=False):
    """Teks sambutan panel (caption banner). Baris peta memakai <code> agar rata."""
    text = ["<b>Welcome di Black Agent XAU Bot</b>",
            f"{len(PAIRS)} pasar · {len(TFS)} timeframe · 3 strategi", "──────────────",
            "• Market: Forex / BTC (Select Pair)", "• Strategy: Order Flow, SMC, Fibonacci",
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
                     "Content-Type: image/jpeg\r\n\r\n").encode() + BANNER.read_bytes() + f"\r\n--{b}--\r\n".encode()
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
    strategi = " & ".join(n for on, n in ((cfg["of"], "Order Flow"), (cfg["smc"], "SMC"), (cfg["fibo"], "Fibo")) if on)
    return ", ".join((cfg["pair"], strategi or "tanpa strategi",
                      cfg["tf"], cfg["style"]))


def start_error(cfg):
    """Alasan bot tidak bisa dijalankan, atau None jika pilihan dan sumber data siap."""
    if not (cfg["of"] or cfg["smc"] or cfg["fibo"]):
        return "pilih minimal 1 strategi (Order Flow, SMC, atau Fibo)."
    tf = TFS[fibo_tfs(cfg)[1] if cfg["fibo"] else cfg["tf"]]
    try:
        q = {"symbol": PAIRS[cfg["pair"]][0], "interval": TD_IV[tf], "outputsize": 1,
             "apikey": os.environ.get("TWELVEDATA_API_KEY", "")}
        d = json.loads(http("https://api.twelvedata.com/time_series?" + urllib.parse.urlencode(q), timeout=8))
        if "values" not in d:
            return f"Twelve Data: {d.get('message', 'data kosong')}"
        if cfg["of"] and not PAIRS[cfg["pair"]][1]:
            return "Order Flow hanya untuk XAUUSD, BTCUSD, EURUSD. Matikan Order Flow, pakai SMC atau Fibo."
        if cfg["of"]:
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
                        if cfg["of"] and not PAIRS[val][1]:
                            cfg["of"] = False
                            cfg["smc"] = cfg["smc"] or not cfg["fibo"]
                            note = f"Order Flow tidak tersedia untuk {val}."
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0)
                elif key in ("of", "smc", "fibo"):
                    cfg[key] = not cfg[key]
                    cfg["running"] = False
                    if cfg[key] and key == "fibo":          # Fibo punya timeframe sendiri, jalan sendirian
                        cfg["of"] = cfg["smc"] = False
                        if not fibo_allows(cfg["style"], cfg["tf"]):
                            cfg["tf"] = FIBO[cfg["style"]][0]
                    elif cfg[key]:
                        cfg["fibo"] = False
                    st.update(last=0, wait=0, smc_wait=0, fibo_wait=0)
                elif key == "tf" and val in TFS:
                    if cfg["fibo"]:                  # M15/H1/H4 = tren, M1/M5 = entry Scalping
                        style = next((g for g in FIBO if FIBO[g][0] == val), None)
                        if style or val in ("M1", "M5"):
                            cfg["style"] = style or "Scalping"
                    if cfg["fibo"] and not fibo_allows(cfg["style"], val):
                        note = "Fibo hanya untuk M1, M5, M15, H1, H4."
                    else:
                        cfg["tf"], cfg["running"] = val, False
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0)
                elif key == "style" and val in STYLES:
                    cfg["style"], cfg["running"] = val, False
                    if cfg["fibo"]:
                        cfg["tf"] = FIBO[val][0]
                    st.update(last=0, wait=0, smc_wait=0, fibo_wait=0)
                elif key == "run":
                    cfg["running"] = not error
                    if error:
                        pesan = f'Bot Gagal ❌ " {pilihan(cfg)} "\nPenyebab: {error}'
                    else:
                        st.update(last=0, wait=0, smc_wait=0, fibo_wait=0, refresh=True)
                        pesan = f'Bot Aktif ✅ " {pilihan(cfg)} "'
                        if cfg["fibo"]:
                            pesan += "\nTren {}, entry {}".format(*fibo_tfs(cfg))
                        if cfg["pair"] != "BTCUSD" and market_closed(time.time()):
                            pesan += "\nPasar forex/emas sedang tutup (akhir pekan). Sinyal muncul setelah pasar buka."
                    _api_bg("sendMessage", chat_id=chat, text=pesan)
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
    park[old] = {k: st.pop(k) for k in ("pos", "smc", "smc_done", "fibo", "fibo_done") if k in st}
    st.update(park.pop(PAIR, {}))
    st.update(active_pair=PAIR, last=0, wait=0, smc_wait=0, fibo_wait=0, status_at=0)
    if any(park[old].get(k) for k in ("pos", "smc", "fibo")):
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


if __name__ == "__main__":
    if "--backtest" in sys.argv:
        orderflow_test()
    elif "--fibo" in sys.argv:
        fibo_test()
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
