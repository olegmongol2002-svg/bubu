#!/usr/bin/env python3
"""Бумажный журнал: что купил бы автомат по сигналам CHEAP_WINNER и чем это кончилось. Денег не тратит.

При первом появлении сигнала запоминаем стакан (все заявки до --max-ask), при закрытии рынка — итог. Сколько
вышло бы при разном бюджете, считается потом по сохранённому стакану, с комиссией Polymarket:
  комиссия = акции × ставка × цена × (1 − цена), ставка своя у каждого рынка (спорт 0.05)

  python3 paper.py stats [--file data/paper.json] [--budget 100]

Чего журнал не знает: заявки могли снять, пока мы покупали, а другие боты бывают быстрее.
"""
import argparse
import json
import os
import time

SETTLE_EVERY = 600  # как часто спрашивать, закрылись ли рынки, секунд


def load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save(path, base):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(base, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def fee_rate(m):
    return float((m.get("feeSchedule") or {}).get("rate") or 0) if m.get("feesEnabled") else 0.0


def fill(asks, rate, budget):
    """Купить по стакану от дешёвых к дорогим на budget $ вместе с комиссией: (акции, потрачено)."""
    shares = spent = 0.0
    for p, q in asks:
        one = p + rate * p * (1 - p)
        take = min(q, (budget - spent) / one)
        if take <= 0:
            break
        shares += take
        spent += take * one
    return shares, spent


def update(path, findings, ctx, get, book_asks, max_ask, state=None, dry_run=False):
    """Записать новые сигналы, отметить, что старые ещё живы, и проставить итоги. True, если журнал изменился."""
    base, now, changed = load(path), int(time.time()), False
    for f in findings:
        if f["kind"] != "CHEAP_WINNER" or f.get("pick") not in (0, 1) or str(f["market_id"]) not in ctx:
            continue
        e, m = ctx[str(f["market_id"])]
        names = json.loads(m["outcomes"]) if isinstance(m.get("outcomes"), str) else m["outcomes"]
        pick = names[f["pick"]]
        k = f"{m['id']}:{pick}"
        if k in base:
            base[k].update(last=now, passes=base[k]["passes"] + 1)
            changed = True
            continue
        asks = book_asks(m, f["pick"], max_ask)  # стакан на момент записи, а не на начало прохода
        if not asks:
            continue
        cur = (m.get("_oracle") or {}).get("current") or {}
        said = (cur.get("names") or {}).get(f"{cur['price']:g}") if cur.get("price") is not None else None
        base[k] = {"ts": now, "last": now, "passes": 1, "event": e.get("title"), "slug": e.get("slug"),
                   "question": m.get("question"), "cid": m.get("conditionId"), "pick": pick, "idx": f["pick"],
                   "score": e.get("score"), "ended": e.get("finishedTimestamp"), "asks": asks,
                   "fee": fee_rate(m), "correction": bool(f.get("suspect_correction")), "oracle": said,
                   "disputes": f.get("disputes") or 0, "final": None, "closed": None}
        changed = True
    state = {} if state is None else state
    wait = [d for d in base.values() if d["final"] is None]
    if wait and now - state.get("paper_settled", 0) >= SETTLE_EVERY:
        by_cid = {}
        cids = list(dict.fromkeys(d["cid"] for d in wait))
        for i in range(0, len(cids), 20):
            for m in get("/markets", [("condition_ids", c) for c in cids[i:i + 20]]
                         + [("closed", "true"), ("limit", 100)]) or []:
                by_cid[m["conditionId"].lower()] = m
        state["paper_settled"] = now
        for d in wait:
            m = by_cid.get(d["cid"].lower())
            if m and m.get("closed"):
                d["final"] = float(json.loads(m["outcomePrices"])[d["idx"]])
                d["closed"] = m.get("closedTime")
                changed = True
    if changed and not dry_run:
        save(path, base)
    return changed


def result(d, budget):
    """(потрачено, прибыль) по закрытому рынку."""
    shares, spent = fill(d["asks"], d["fee"], budget)
    return spent, shares * d["final"] - spent


def summary(rows, budget):
    done = [result(d, budget) for d in rows if d["final"] is not None]
    spent, gain = sum(x[0] for x in done), sum(x[1] for x in done)
    return (f"сигналов {len(rows)}, закрыто {len(done)}, в плюс {sum(x[1] > 0 for x in done)}, "
            f"вложено ${spent:,.0f}, итог ${gain:+,.0f}" + (f" ({gain / spent:+.1%})" if spent else ""))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["stats"])
    ap.add_argument("--file", default="data/paper.json")
    ap.add_argument("--budget", type=float, default=100, help="сколько $ ставить на сигнал (100)")
    a = ap.parse_args()
    rows = sorted(load(a.file).values(), key=lambda d: d["ts"])
    for d in rows:
        shares, spent = fill(d["asks"], d["fee"], a.budget)
        res = "ждём" if d["final"] is None else f"{result(d, a.budget)[1]:+.0f}$"
        marks = [t for t, on in (("поправка счёта?", d["correction"]), ("спор", d["disputes"]),
                                 (f"оракулу предложен {d['oracle']}", d["oracle"] and d["oracle"] != d["pick"])) if on]
        print(time.strftime("%d.%m %H:%M", time.gmtime(d["ts"])), f"{res:>6}", f"{d['pick']} по {spent / shares:.3f} на ${spent:.0f}",
              f"жил {(d['last'] - d['ts']) // 60} мин", d["question"], *marks, sep=" | ")
    print("\nвсе:", summary(rows, a.budget))
    clean = [d for d in rows if not d["correction"] and not d["disputes"] and d["oracle"] in (None, d["pick"])]
    print("без отметок:", summary(clean, a.budget))


if __name__ == "__main__":
    main()
