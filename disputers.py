#!/usr/bin/env python3
"""База спорщиков: кто оспаривает исходы на новых рынках Polymarket и как часто оказывается прав.

Прав ли спорщик, решает не цена и не итог рынка, а вердикт UMA по самому оспоренному предложению:
  changed  верным признан другой исход: спор по существу, такие и интересны
  early    «ещё рано решать»: предложили до конца события, исход рынка потом обычно тот же
  upheld   предложение было верным, спорщик проиграл залог
Пока голосование идёт, вердикта нет (в контракте в это время лежит 0, верить ему нельзя: смотрим settled).

  python3 disputers.py stats [--file data/disputers.json]    таблица по кошелькам
  python3 disputers.py show 0xадрес                           все споры кошелька
  python3 disputers.py backfill --days 38 [--skip 0]          собрать историю в disputers_seed.json

Публичный узел отдаёт события примерно за 39 дней, поэтому старая история лежит в disputers_seed.json.
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import oracle as OR

SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "disputers_seed.json")
RECHECK = 3600  # как часто спрашивать вердикт по идущему голосованию, секунд
RESULTS = ("changed", "early", "upheld")


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def load(path=None):
    """Споры из затравки и из файла бота; запись бота новее."""
    out = _read(SEED)
    for k, d in (_read(path) if path else {}).items():
        if k not in out or d.get("result") or not out[k].get("result"):
            out[k] = d
    return out


def save(path, base):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(dict(sorted(base.items(), key=lambda x: (x[1]["ts"], x[0]))), f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def key(cid, d):
    return f"{d['tx']}:{cid[2:10]}"


def verdict(cid, tx):
    """Что UMA решила по оспоренному предложению. None, пока не решила."""
    rc = OR.rpc("eth_getTransactionReceipt", [tx])
    lg = next((x for x in rc["logs"] if x["address"].lower() == OR.REPORTER
               and x["topics"][0] in (OR.FIRST, OR.SECOND) and x["topics"][1].lower() == cid), None)
    best = lg and OR.dispute_log(rc, lg)
    if not best:
        return None
    q = OR.disputed_request(best)
    if not int(q[3], 16):  # settled
        return None
    return OR._int(q[12]) / 1e18


def result_of(proposed, final):
    return "early" if final < -1e30 else "upheld" if abs(final - proposed) < 1e-9 else "changed"


def _titles(get, cids):
    out = {}
    for i in range(0, len(cids), 20):
        for closed in ("false", "true"):
            for m in get("/markets", [("condition_ids", c) for c in cids[i:i + 20]]
                         + [("closed", closed), ("limit", 100)]) or []:
                out[m["conditionId"].lower()] = (m.get("question"), (m.get("events") or [{}])[0].get("slug"))
    return out


def sync(base, disputes, get, checked=None):
    """Дописать новые споры и вердикты. disputes: {conditionId: [записи oracle.py]}. True, если база изменилась."""
    checked = {} if checked is None else checked
    now, changed = time.time(), False
    new = [(cid, d) for cid, ds in disputes.items() for d in ds if key(cid, d) not in base]
    if new:
        cids = list(dict.fromkeys(cid for cid, _ in new))
        titles = _titles(get, cids)
        with ThreadPoolExecutor(6) as ex:
            names = dict(zip(cids, ex.map(lambda c: (OR.request(c) or {}).get("names") or {}, cids)))
        for cid, d in new:
            q, slug = titles.get(cid, (None, None))
            base[key(cid, d)] = {"ts": d["ts"], "cid": cid, "slug": slug, "question": q, "by": d["by"],
                                 "disputer": d["disputer"], "price": d["price"],
                                 "proposed": OR.outcome(d["price"], names[cid]), "names": names[cid],
                                 "result": None, "final": None}
            changed = True
    wait = [k for k, d in base.items() if not d["result"] and now - checked.get(k, 0) >= RECHECK]

    def ask(k):
        try:
            return verdict(base[k]["cid"], k.split(":")[0])
        except Exception as ex:  # noqa: BLE001 — спросим через час
            print(f"спорщики: {str(ex)[:100]}", file=sys.stderr)
            return None
    with ThreadPoolExecutor(6) as ex:
        for k, v in zip(wait, ex.map(ask, wait)):
            checked[k] = now
            if v is not None:
                d = base[k]
                d["result"], d["final"] = result_of(d["price"], v), OR.outcome(v, d.pop("names", None) or {})
                checked.pop(k, None)
                changed = True
    return changed


def stats(base, role="disputer"):
    """{кошелёк: {n, changed, early, upheld, wait}}; role="by" — те же числа для предлагавших."""
    out = {}
    for d in base.values():
        s = out.setdefault(d[role], dict.fromkeys(("n", "wait") + RESULTS, 0))
        s["n"] += 1
        s[d["result"] or "wait"] += 1
    return out


def short(w):
    return f"{w[:6]}…{w[-4:]}"


def about(w, st):
    """«0xa0b6…3891: прав в 5 из 6 (сменили исход 2, рано предложили 3)»"""
    s = st.get(w)
    done = s["n"] - s["wait"] if s else 0
    if not done:
        return f"{short(w)}: решённых споров в базе ещё нет"
    return (f"{short(w)}: прав в {s['changed'] + s['early']} из {done} "
            f"(сменили исход {s['changed']}, рано предложили {s['early']})")


def lines(o, st):
    """Пометки к сигналу по m["_oracle"]: кто спорит и не технический ли это спор."""
    ds = o["disputes"]
    out = ["спорщик " + about(w, st) for w in dict.fromkeys(d["disputer"] for d in ds)]
    cur = o["current"] or {}
    if ds and not cur.get("resolved") and cur.get("by") == ds[-1]["disputer"] and cur.get("price") == ds[-1]["price"]:
        out.append("он же предложил тот же исход снова: спор технический")
    return out


def backfill(days, skip, get):
    head = int(OR.rpc("eth_blockNumber", []), 16)
    per_day = int(86400 / OR.BLOCK_SEC)
    logs = OR.dispute_events(head - days * per_day, head - skip * per_day)
    disputes = {}
    with ThreadPoolExecutor(6) as ex:
        for lg, d in zip(logs, ex.map(OR._dispute_in, logs)):
            if d:
                disputes.setdefault(lg["topics"][1].lower(), []).append(d)
    base = load()
    sync(base, disputes, get)
    save(SEED, base)
    print(f"событий {len(logs)}, в базе споров {len(base)}, без вердикта {sum(not d['result'] for d in base.values())}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("stats")
    p.add_argument("--file")
    p.add_argument("--proposers", action="store_true", help="то же для тех, кого оспаривали")
    p = sub.add_parser("show")
    p.add_argument("wallet")
    p.add_argument("--file")
    p = sub.add_parser("backfill")
    p.add_argument("--days", type=int, default=38)
    p.add_argument("--skip", type=int, default=0, help="не брать последние N дней")
    a = ap.parse_args()
    if a.cmd == "backfill":
        import polymarket_disputes as PM
        return backfill(a.days, a.skip, PM.get)
    base = load(a.file)
    if a.cmd == "show":
        for d in sorted(base.values(), key=lambda d: d["ts"]):
            if d["disputer"].startswith(a.wallet.lower()):
                print(OR._when(d["ts"]), d["result"] or "ждём", f"«{d['proposed']}» → {d['final'] or '?'}",
                      d["question"], d["slug"], sep=" | ")
        return None
    st = stats(base, "by" if a.proposers else "disputer")
    print(f"споров {len(base)}, кошельков {len(st)}\n{'кошелёк':<44}{'всего':>6}{'сменил':>8}{'рано':>6}{'проиграл':>10}{'ждём':>6}")
    for w, s in sorted(st.items(), key=lambda x: (-x[1]["changed"], -x[1]["n"])):
        print(f"{w:<44}{s['n']:>6}{s['changed']:>8}{s['early']:>6}{s['upheld']:>10}{s['wait']:>6}")
    return None


if __name__ == "__main__":
    main()
