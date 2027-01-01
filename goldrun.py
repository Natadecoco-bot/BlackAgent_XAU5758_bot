import json
import os
import importlib
from collections import Counter
from datetime import datetime, timedelta, timezone

# Konfigurasi terbaik dari hasil uji cache_aktif.json (baseline + grid tipis)
# Menang di kedua spread (4.0 & 1.5 pips):
#   SP=4.0: Latih 9tr (56%, -0.79R), UJI 5tr (80%, +2.53R), Aktif 11tr (73%, +2.57R), Total 14tr (64%, +1.74R)
#   SP=1.5: Latih 9tr (56%, -0.30R), UJI 5tr (80%, +2.77R), Aktif 11tr (73%, +3.15R), Total 14tr (64%, +2.46R)
FLOW_MIN_BEST = float(os.getenv("FLOW_MIN", "0.45"))
VOL_MULT_BEST = float(os.getenv("VOL_MULT", "1.35"))
SPREAD_BEST = float(os.getenv("SPREAD_PIPS", "4.0"))

WIB = timezone(timedelta(hours=7))


def in_active_session_wib(ts: int) -> bool:
    """Rentang sesi aktif (London/NY) dalam WIB: 14:00 - 04:00."""
    h = datetime.fromtimestamp(ts, tz=WIB).hour
    return (h >= 14) or (h < 4)


def load_goldrun():
    os.environ["FLOW_MIN"] = str(FLOW_MIN_BEST)
    os.environ["VOL_MULT"] = str(VOL_MULT_BEST)
    os.environ["SPREAD_PIPS"] = str(SPREAD_BEST)
    import goldrun as g
    importlib.reload(g)
    g.SPREAD = SPREAD_BEST
    g.FLOW_MIN = FLOW_MIN_BEST
    g.VOL_MULT = VOL_MULT_BEST
    return g


def evaluate_cache(cache_path: str, flow_min: float = FLOW_MIN_BEST, vol_mult: float = VOL_MULT_BEST, spread: float = SPREAD_BEST):
    os.environ["FLOW_MIN"] = str(flow_min)
    os.environ["VOL_MULT"] = str(vol_mult)
    os.environ["SPREAD_PIPS"] = str(spread)
    import goldrun as g
    importlib.reload(g)
    g.SPREAD = float(spread)

    with open(cache_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    candles = data["c"]
    flow = {int(k): tuple(v) for k, v in data["flow"].items()}

    pos = None
    wait = 0
    trades = []
    guard_hits = Counter()

    for i in range(300, len(candles)):
        x = candles[i]
        ts = x["t"] + 300
        is_act = in_active_session_wib(ts)

        if pos is not None:
            r = g.track(pos, x)
            if r is not None:
                trades.append((pos["t"], r, pos.get("status", "?"), is_act))
                if pos.get("status") == "SL":
                    wait = x["t"] + g.COOLDOWN_SEC
                pos = None

        window = candles[i - 299:i + 1]
        blk = g.guard(window, ts)
        if blk:
            guard_hits[blk.split("(")[0].strip()] += 1
            continue

        if pos is None and ts >= wait:
            sig, _ = g.flow_signal(window, flow)
            if sig:
                sig["act"] = is_act
                pos = sig

    cut = candles[int(len(candles) * 0.7)]["t"] if len(candles) > 300 else 0

    def summarize(rows):
        if not rows:
            return {"trades": 0, "win_rate": 0.0, "sum_r": 0.0, "avg_r": 0.0}
        wins = sum(1 for _, r, _, _ in rows if r > 0)
        tot = sum(r for _, r, _, _ in rows)
        return {
            "trades": len(rows),
            "win_rate": wins / len(rows),
            "sum_r": tot,
            "avg_r": tot / len(rows),
        }

    return {
        "config": {"FLOW_MIN": flow_min, "VOL_MULT": vol_mult, "SPREAD_PIPS": spread},
        "latih": summarize([t for t in trades if t[0] < cut]),
        "uji": summarize([t for t in trades if t[0] >= cut]),
        "aktif_wib": summarize([t for t in trades if t[3]]),
        "total": summarize(trades),
        "top_guards": guard_hits.most_common(4),
    }


def run_once_with_best_config(extra_args=None):
    g = load_goldrun()
    print(f"[orderflow_best] FLOW_MIN={g.FLOW_MIN} VOL_MULT={g.VOL_MULT} SPREAD={g.SPREAD}")
    if hasattr(g, "main"):
        import sys
        old_argv = sys.argv[:]
        try:
            sys.argv = ["goldrun.py", "--once"] + (extra_args or [])
            return g.main()
        finally:
            sys.argv = old_argv
    raise RuntimeError("goldrun.py tidak memiliki fungsi main()")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Runner & evaluator order flow terbaik dari cache_aktif.json")
    parser.add_argument("--once", action="store_true", help="Jalankan satu siklus goldrun.py dengan konfigurasi terbaik")
    parser.add_argument("--eval-cache", default="", help="Path ke cache_aktif.json untuk evaluasi ulang")
    parser.add_argument("--spread", type=float, default=SPREAD_BEST, help="Override SPREAD_PIPS saat evaluasi")
    args = parser.parse_args()

    if args.eval_cache:
        report = evaluate_cache(
            os.path.expanduser(args.eval_cache),
            flow_min=FLOW_MIN_BEST,
            vol_mult=VOL_MULT_BEST,
            spread=args.spread,
        )
        print(json.dumps(report, indent=2))
    else:
        run_once_with_best_config()
