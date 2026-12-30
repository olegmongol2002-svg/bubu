"""Предложения и диспуты исходов из блокчейна Polygon.

У новых рынков Polymarket (resolutionMechanism = "oracle") поля umaResolutionStatus и umaResolutionStatuses
в Gamma API всегда пустые, даже когда идёт спор (Pandilo – Troll, 27.12.2026). Здесь они заполняются по
событиям контракта OOReporter: он заводит запрос в оракуле UMA и узнаёт о каждом диспуте.

  RequestRerequested      первый диспут, исход можно предлагать заново
  RequestRerequestAllowed второй диспут, дальше голосование UMA

Кто и что предлагал, лежит в событии DisputePrice той же транзакции; текущее предложение — в самом оракуле.
Код контрактов: github.com/UMAprotocol/managed-oracle, src/reporters.
"""
import datetime as dt
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

RPC = os.environ.get("POLYGON_RPC") or "https://polygon-bor-rpc.publicnode.com"
REPORTER = "0x53703dd6129d723066b6362510e5ae2fecd48218"
ORACLE = "0x2c0367a9db231ddebd88a94b4f6461a6e47c58b1"
FIRST = "0x1697ba06de6a0e2a38dc4c609ab93189957850e912bf756d09d120dd72bf3a71"   # RequestRerequested
SECOND = "0x0da82188464da1355b490ee42a526c28580146c7541d74b2b93ac12ddd75cab2"  # RequestRerequestAllowed
DISPUTE = "0x5165909c3d1c01c5d1e121ac6f6d01dda1ba24bc9e1f975b5a375339c15be7f3"  # DisputePrice
REPORTER_GET = "0xfb1e61ca"  # getRequest(bytes32)
ORACLE_GET = "0xa9904f9b"    # getRequest(address,bytes32,uint256,bytes)
STEP = 999              # публичный узел отдаёт логи не больше чем за 1000 блоков
BLOCK_SEC = 1.5
LOOKBACK_DAYS = 7
KEEP_DAYS = 45
FAIR = "последняя справедливая цена"

last_error = None


def rpc(method, params, tries=3):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for i in range(tries):
        try:
            req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json",
                                                                  "User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                d = json.load(r)
            if "error" in d:
                raise RuntimeError(str(d["error"])[:200])
            return d["result"]
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(0.5 * (i + 1))


def _words(h):
    h = h[2:]
    return [h[i:i + 64] for i in range(0, len(h) - len(h) % 64, 64)]


def _int(w):
    v = int(w, 16)
    return v - 2 ** 256 if v >> 255 else v


def _addr(w):
    a = "0x" + w[-40:].lower()
    return None if int(a, 16) == 0 else a


def _pad(v):
    return f"{v:064x}"


def _bytes_at(words, i):
    """Динамические bytes: words[i] — смещение от начала words."""
    k = int(words[i], 16) // 32
    n = int(words[k], 16)
    return bytes.fromhex("".join(words[k + 1:k + 1 + (n + 31) // 32]))[:n]


def supported(m):
    return m.get("resolutionMechanism") == "oracle" and str(m.get("conditionId") or "").startswith("0x")


# ---------------------------------------------------------------- диспуты

def update(state):
    """Дочитать новые диспуты в state["oracle"]. При ошибке узла продолжим с того же блока в следующий проход."""
    global last_error
    st = state.setdefault("oracle", {})
    known = st.setdefault("disputes", {})
    try:
        head = int(rpc("eth_blockNumber", []), 16)
        start = st["block"] - 60 if st.get("block") else head - int(LOOKBACK_DAYS * 86400 / BLOCK_SEC)

        logs = dispute_events(start, head)
        fresh = [lg for lg in logs
                 if not any(d["tx"] == lg["transactionHash"] for d in known.get(lg["topics"][1].lower(), []))]
        with ThreadPoolExecutor(6) as ex:
            for lg, found in zip(fresh, ex.map(_dispute_in, fresh)):
                if found:
                    known.setdefault(lg["topics"][1].lower(), []).append(found)
        old = time.time() - KEEP_DAYS * 86400
        for cid in [c for c, ds in known.items() if ds[-1]["ts"] < old]:
            del known[cid]
        for ds in known.values():
            ds.sort(key=lambda d: d["ts"])
        st["block"] = head
        last_error = None
        return len(fresh)
    except Exception as ex:  # noqa: BLE001 — без блокчейна остальные сигналы должны работать
        last_error = str(ex)[:120]
        print(f"оракул: {last_error}", file=sys.stderr)
        return 0


def dispute_events(start, head):
    """События OOReporter о первом и втором диспуте в блоках start…head."""
    def part(b):
        return rpc("eth_getLogs", [{"address": REPORTER, "topics": [[FIRST, SECOND]], "fromBlock": hex(b),
                                    "toBlock": hex(min(b + STEP - 1, head))}])
    with ThreadPoolExecutor(6) as ex:
        return [lg for p in ex.map(part, range(start, head + 1, STEP)) for lg in p]


def dispute_log(rc, lg):
    """Событие DisputePrice, относящееся к этому запросу. В одной транзакции диспутов бывает несколько:
    своё стоит в логе перед событием OOReporter, поэтому берём ближайшее предыдущее."""
    ours = [x for x in rc["logs"] if x["address"].lower() == ORACLE and x["topics"][0] == DISPUTE
            and _addr(x["topics"][1]) == REPORTER and int(x["logIndex"], 16) < int(lg["logIndex"], 16)]
    return max(ours, key=lambda x: int(x["logIndex"], 16)) if ours else None


def disputed_request(best):
    """Состояние в оракуле того запроса, который оспорили (после диспута у рынка заводится новый)."""
    w = _words(best["data"])
    rules = _bytes_at(w, 2)
    data = rules.hex()
    args = (_pad(int(REPORTER, 16)) + w[0] + w[1] + _pad(128) + _pad(len(rules))
            + data + "0" * (-len(data) % 64))
    return _words(rpc("eth_call", [{"to": ORACLE, "data": ORACLE_GET + args}, "latest"]))


def _dispute_in(lg):
    rc = rpc("eth_getTransactionReceipt", [lg["transactionHash"]])
    best = dispute_log(rc, lg)
    if not best:
        return None
    ts = int(rpc("eth_getBlockByNumber", [rc["blockNumber"], False])["timestamp"], 16)
    return {"tx": lg["transactionHash"], "ts": ts, "price": _int(_words(best["data"])[3]) / 1e18,
            "by": _addr(best["topics"][2]), "disputer": _addr(best["topics"][3])}


# ---------------------------------------------------------------- состояние рынка

def request(cid):
    """Текущий запрос рынка: предложение, кто его оспорил, решён ли. None, если запроса ещё нет."""
    w = _words(rpc("eth_call", [{"to": REPORTER, "data": REPORTER_GET + cid[2:]}, "latest"]))
    w = w[1:]  # w[0] — смещение структуры
    if len(w) < 18 or not int(w[5], 16):  # initialized
        return None
    rules = _bytes_at(w, 12)
    out = {"resolved": bool(int(w[6], 16)), "names": _names(rules)}
    if out["resolved"]:
        out["price"] = _int(w[13]) / 1e18
        return out
    data = rules.hex()
    args = (_pad(int(REPORTER, 16)) + w[11] + w[0] + _pad(128) + _pad(len(rules))
            + data + "0" * (-len(data) % 64))
    q = _words(rpc("eth_call", [{"to": ORACLE, "data": ORACLE_GET + args}, "latest"]))
    out["by"], out["disputer"] = _addr(q[0]), _addr(q[1])
    if out["by"]:
        out["price"] = _int(q[11]) / 1e18
        out["until"], out["ts"] = int(q[13], 16), int(q[16], 16) if len(q) > 16 else None
    return out


def _names(rules):
    """Что означает каждая цена: в правилах запроса есть res_data = [[0, "Troll"], [1, "Pandilo"], [0.5, "LFMP"]]."""
    try:
        d = json.loads(rules.decode("utf-8", "replace"), strict=False)
        return {f"{float(p):g}": str(n) for p, n in d.get("res_data") or []}
    except Exception:
        return {}


def outcome(price, names):
    if price is None:
        return "?"
    if price < -1e30:
        return "«ещё рано решать»"
    n = names.get(f"{price:g}")
    if n and n.upper() == "LFMP":
        return FAIR
    return n or f"{price:g}"


def apply(m, state):
    """Заполнить у рынка umaResolutionStatus/umaResolutionStatuses и m["_oracle"] по данным блокчейна."""
    if m.get("_oracle") is not None or m.get("closed") or not supported(m):
        return m
    cid = m["conditionId"].lower()
    disputes = ((state or {}).get("oracle") or {}).get("disputes", {}).get(cid, [])
    try:
        cur = request(cid)
    except Exception as ex:  # noqa: BLE001
        print(f"оракул: рынок {m.get('id')}: {str(ex)[:100]}", file=sys.stderr)
        cur = None
        if not disputes:
            return m
    st = ["proposed", "disputed"] * len(disputes)
    if cur and not cur["resolved"] and cur.get("by") and not cur.get("disputer"):
        st.append("proposed")
    m["_oracle"] = {"disputes": disputes, "current": cur}
    if cur and cur["resolved"]:
        m["umaResolutionStatus"] = "resolved"
    elif st:
        m["umaResolutionStatus"] = st[-1]
    m["umaResolutionStatuses"] = json.dumps(st)
    return m


def fill(events, state):
    """Проставить статусы всем рынкам событий, по которым был диспут."""
    known = ((state or {}).get("oracle") or {}).get("disputes", {})
    ms = [m for e in events for m in e.get("markets") or []
          if not m.get("closed") and str(m.get("conditionId") or "").lower() in known]
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(lambda m: apply(m, state), ms))
    return len(ms)


def _when(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%d.%m %H:%M") if ts else "?"


def history(m):
    """Строки «кто что предложил»: по одной на предложение, последняя — что сейчас."""
    o = m.get("_oracle")
    if not o:
        return []
    cur = o["current"] or {}
    names = cur.get("names") or {}
    out = [f"{_when(d['ts'])} UTC оспорили исход «{outcome(d['price'], names)}»" for d in o["disputes"]]
    if cur.get("resolved"):
        out.append(f"оракул решил: «{outcome(cur.get('price'), names)}»")
    elif cur.get("by") and not cur.get("disputer"):
        out.append(f"{_when(cur.get('ts'))} UTC предложили «{outcome(cur['price'], names)}», спор возможен до "
                   f"{_when(cur.get('until'))}" + (" (срок вышел, ещё не закрыт)" if cur.get("until", 0) < time.time() else ""))
    elif len(o["disputes"]) >= 2:
        out.append("теперь голосование UMA")
    elif o["disputes"]:
        out.append("нового предложения пока нет")
    return out


def extra_events(get, state, known_ids, limit=40):
    """События оспоренных рынков, которых нет в выборке сканера (политика, фильмы): для базы прецедентов."""
    cids = list(((state or {}).get("oracle") or {}).get("disputes", {}))
    out = {}
    for i in range(0, len(cids), 20):
        try:
            ms = get("/markets", [("condition_ids", c) for c in cids[i:i + 20]] + [("closed", "false"), ("limit", 100)])
        except Exception as ex:  # noqa: BLE001
            print(f"оракул: рынки по диспутам: {str(ex)[:100]}", file=sys.stderr)
            continue
        for m in ms or []:
            if str(m.get("id")) in known_ids or not m.get("events"):
                continue
            slug = m["events"][0].get("slug")
            out.setdefault(slug, dict(m["events"][0], markets=[]))["markets"].append(m)
    out = list(out.values())[:limit]
    fill(out, state)
    return out
