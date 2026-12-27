#!/usr/bin/env python3
"""Досье на спорный рынок: всё, что можно собрать автоматически, одним текстом.

Сканер (polymarket_disputes.py --dossier) прикладывает его к новым алертам DISPUTED, WRONG_PROPOSAL
и SCORE_MISMATCH отдельным сообщением. Вручную:

  python3 dossier.py <slug события> [--market-id ID]

Разделы:
  правила      ключевые пункты: источник, момент фиксации, 50-50 / справедливая цена, форфейт, ошибки источника
  статус       предложения и диспуты UMA
  событие      соседние рынки: какие закрыты и как (корзины — исключение интервалов)
  деньги       кто крупно покупал каждую сторону за сутки и что у них во всём событии
  ончейн       диспуты UMA: кто предлагал, кто оспаривал, свежий ли кошелёк спорщика и кто его пополнял
  обсуждение   последние комментарии
  прецеденты   похожие закрытые кейсы из базы
  проверить    чего бот не смог и что нужно глянуть руками
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request

import oracle as OR
import pandascore as PS
from precedents import count_runs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DATA_API = "https://data-api.polymarket.com"
POLYGON_RPC = os.environ.get("POLYGON_RPC", "https://polygon-bor-rpc.publicnode.com")
ALCHEMY = "https://polygon-mainnet.g.alchemy.com/v2"  # ключ — в POLYGON_RPC_KEY
USDC = ["0x2791bca1f2de4661ed88a30c99a7a9449aa84174", "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359"]
TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DISPUTE_PRICE = "0x5165909c3d1c01c5d1e121ac6f6d01dda1ba24bc9e1f975b5a375339c15be7f3"
PROPOSE_PRICE = "0x6e51dd00371aabffa82cd401592f76ed51e98a9ea4b58751c70463a2c78b5ca1"

RULE_PATTERNS = [
    ("источник", r"resolution source|primary (?:resolution )?source|according to|official (?:information|results)"),
    ("момент", r"at the time|first shows|closing value|final(?:ized)? when|considered final|within \d+ hours|after .* is resolved"),
    ("50-50 / цена", r"50-50|last fair (?:market )?price"),
    ("форфейт", r"forfeit|walkover|disqualif|retire"),
    ("ошибки", r"clearly erroneous|correction|revised|revision"),
    ("разъяснение", r"clarification|additional context|update:"),
]


# ---------------------------------------------------------------- сеть

def _P():
    import polymarket_disputes as P
    return P


def data_get(path, params):
    return _P().get(path, params, base=DATA_API)


def rpc(method, params):
    req = urllib.request.Request(POLYGON_RPC, data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        d = json.load(r)
    if "error" in d:
        raise RuntimeError(d["error"])
    return d["result"]


def _addr(topic):
    return "0x" + topic[-40:]


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _jl(v, default=None):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return default
    return v if v is not None else default


def disputes(m):
    return count_runs(m.get("umaResolutionStatuses"))


def short(w):
    return (w or "")[:6] + "…" + (w or "")[-4:] if w else "?"


# ---------------------------------------------------------------- разделы

def rules_section(m, e):
    text = m.get("description") or e.get("description") or ""
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z\"(])", text.replace("\n", " "))
    out, used = [], set()
    for label, rx in RULE_PATTERNS:
        hits = [s.strip() for s in sents if re.search(rx, s, re.I) and s.strip() not in used
                and not re.search(r"listed team name|name discrepanc", s, re.I)]
        if hits:
            used.add(hits[0])
            s = hits[0] if label != "50-50 / цена" else " / ".join(sorted({h[:140] for h in hits})[:2])
            out.append(f"{label}: {s[:260]}")
    src = m.get("resolutionSource") or e.get("resolutionSource")
    if src and not any(x.startswith("источник") for x in out):
        out.insert(0, f"источник: {src}")
    return out


def status_section(m):
    props = count_runs(m.get("umaResolutionStatuses"), "proposed")
    disp = disputes(m)
    line = f"сейчас {m.get('umaResolutionStatus') or '-'}; предложений {props}, диспутов {disp}"
    if disp >= 2:
        line += " — дело у голосования UMA (DVM) или пойдёт туда"
    bond, reward = m.get("umaBond"), m.get("umaReward")
    if bond:
        line += f"; залог ${_f(bond):,.0f}, награда ${_f(reward) or 0:,.0f}"
    return [line]


def siblings_section(e, m):
    others = [x for x in e.get("markets") or [] if x.get("id") != m.get("id")]
    if not others:
        return []
    closed = [x for x in others if x.get("closed")]
    out = []
    winners = []
    for x in closed:
        p = [_f(v) for v in _jl(x.get("outcomePrices"), [])]
        o = _jl(x.get("outcomes"), [])
        if p and o and p[0] is not None:
            w = o[0] if p[0] >= 0.99 else (o[1] if p[0] <= 0.01 and len(o) > 1 else "50-50")
            winners.append((x.get("question") or "", w))
    open_ = [x for x in others if not x.get("closed")]
    if e.get("negRisk") or m.get("negRisk"):
        yes = [q for q, w in winners if w == "Yes"]
        no = [q for q, w in winners if w == "No"]
        out.append(f"корзина (neg-risk): закрыто {len(closed)} из {len(others)} соседних, Yes: {len(yes)}, No: {len(no)}; "
                   f"открыто ещё {len(open_)}")
        if closed and not yes and not open_:
            out.append("все остальные варианты закрыты No — по исключению верный ответ этот рынок = Yes "
                       "(если UMA не признает вопрос неразрешимым → 50-50)")
        if yes:
            out.append("уже закрыт Yes: " + "; ".join(q[:70] for q in yes[:2]))
    else:
        for q, w in winners[:6]:
            out.append(f"закрыт: {q[:70]} → {w}")
        for x in open_[:4]:
            p = _jl(x.get("outcomePrices"), [])
            out.append(f"открыт: {(x.get('question') or '')[:70]} ({p[0] if p else '?'}), "
                       f"статус {x.get('umaResolutionStatus') or '-'}")
    return out


def money_section(m, e, hours=24, top=3, pos_lookups=2):
    cid = m.get("conditionId")
    since = time.time() - hours * 3600
    rows, cursor = [], None
    for _ in range(4):
        params = {"conditionId": cid, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        try:
            d = data_get("/v2/trades", params)
        except RuntimeError:
            break
        batch = d.get("data") or []
        rows += [r for r in batch if int(r.get("timestamp") or 0) >= since]
        pg = d.get("pagination") or {}
        if not pg.get("has_more") or (batch and int(batch[-1].get("timestamp") or 0) < since):
            break
        cursor = pg.get("next_cursor")
    if not rows:
        return [f"сделок за {hours}ч нет"]
    agg = {}
    for r in rows:
        if r.get("side") != "BUY":
            continue
        w = (r.get("proxy_wallet") or "").lower()
        k = (w, r.get("outcome"))
        a = agg.setdefault(k, {"name": r.get("name") or r.get("pseudonym") or short(w), "sh": 0, "usd": 0,
                                "pmin": 1, "pmax": 0})
        p, s = _f(r.get("price")) or 0, _f(r.get("size")) or 0
        a["sh"] += s
        a["usd"] += s * p
        a["pmin"], a["pmax"] = min(a["pmin"], p), max(a["pmax"], p)
    out = [f"сделок за {hours}ч: {len(rows)}"]
    n0 = len(out)
    for outcome in _jl(m.get("outcomes"), []) or []:
        looked = 0  # позиции смотрим у первых pos_lookups покупателей каждой стороны
        best = sorted(((k, v) for k, v in agg.items() if k[1] == outcome), key=lambda kv: -kv[1]["usd"])[:top]
        for (w, _), v in best:
            if v["usd"] < 50:
                continue
            line = (f"{outcome}: {v['name'][:22]} {v['sh']:,.0f} шт по {v['pmin']:.3f}–{v['pmax']:.3f} "
                    f"(${v['usd']:,.0f})")
            if looked < pos_lookups:
                looked += 1
                held = event_positions(w, e.get("slug"))
                if held:
                    line += "; в событии: " + ", ".join(held[:4])
            out.append(line)
    if len(out) == n0:
        out.append("крупных покупок (от $50) нет")
    return out


def event_positions(wallet, slug):
    try:
        d = data_get("/v2/positions", {"user": wallet, "limit": 100})
    except RuntimeError:
        return []
    out = []
    for p in d.get("data") or []:
        if p.get("event_slug") != slug:
            continue
        q = re.sub(r"^Will (?:the )?", "", p.get("title") or "")[:40]
        out.append(f"{q} {p.get('outcome')} {(_f(p.get('current_size')) or 0):,.0f} по {(_f(p.get('avg_price')) or 0):.3f}"
                   + (" (закрыт)" if p.get("status") not in (None, "OPEN") else ""))
    return out


def oracle_section(m):
    """Новые рынки: кто что предложил и кто оспорил, уже собрано в oracle.py."""
    o, out = m["_oracle"], []
    cur = o["current"] or {}
    for d in o["disputes"]:
        out.append(f"{OR._when(d['ts'])} UTC {who(d['by'])} предлагал «{OR.outcome(d['price'], cur.get('names') or {})}», "
                   f"оспорил {who(d['disputer'])}")
    out += OR.history(m)[len(o["disputes"]):]
    try:
        head = int(rpc("eth_blockNumber", []), 16)
        for w in list(dict.fromkeys(d["disputer"] for d in o["disputes"]))[:3]:
            out.append(f"спорщик {short(w)}: " + wallet_profile(w, head))
    except Exception as ex:
        out.append(f"узел Polygon недоступен ({str(ex)[:60]})")
    return out


def onchain_section(m, days=3):
    """Диспуты через события адаптера UMA: в транзакции диспута есть DisputePrice (предложивший и спорщик)."""
    if m.get("_oracle"):
        return oracle_section(m)
    adapter = (m.get("resolvedBy") or "").lower()
    keys = {k[2:].lower() for k in (m.get("questionID"), m.get("negRiskRequestID"), m.get("requestId")) if k}
    if not adapter or not keys:
        return ["нет адреса адаптера UMA / id вопроса"]
    try:
        head = int(rpc("eth_blockNumber", []), 16)
    except Exception as ex:
        return [f"узел Polygon недоступен ({str(ex)[:60]})"]
    start, step, txs = head - days * 43200, 5000, []
    b = start
    while b <= head:
        e_ = min(b + step - 1, head)
        try:
            logs = rpc("eth_getLogs", [{"address": adapter, "fromBlock": hex(b), "toBlock": hex(e_)}])
        except Exception:
            step //= 2
            if step < 500:
                return ["узел Polygon не отдал логи адаптера"]
            continue
        for lg in logs:
            if any(k in t for t in lg["topics"] for k in keys) or any(k in lg["data"] for k in keys):
                txs.append(lg["transactionHash"])
        b = e_ + 1
    out, seen_disputers = [], {}
    for tx in dict.fromkeys(txs):
        try:
            rc = rpc("eth_getTransactionReceipt", [tx])
            ts = int(rpc("eth_getBlockByNumber", [rc["blockNumber"], False])["timestamp"], 16)
        except Exception:
            continue
        for lg in rc["logs"]:
            if lg["topics"][0] == DISPUTE_PRICE and len(lg["topics"]) == 4:
                prop, disp = _addr(lg["topics"][2]), _addr(lg["topics"][3])
                words = [lg["data"][2 + 64 * i:2 + 64 * (i + 1)] for i in range(4)]
                price = int(words[3], 16) if len(words) > 3 and words[3] else 0
                price = price - 2 ** 256 if price >= 2 ** 255 else price
                when = dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%d.%m %H:%M")
                out.append(f"{when} UTC диспут: предлагал {who(prop)} (цена {price / 1e18:g}), "
                           f"оспорил {who(disp)}")
                seen_disputers[disp] = ts
    if not out:
        return [f"диспутов через адаптер за {days} дн. не найдено (ранние могли быть раньше окна)"]
    for disp, ts in list(seen_disputers.items())[:3]:
        out.append(f"спорщик {short(disp)}: " + wallet_profile(disp, head))
    return out


_names = {}


def who(addr):
    if addr not in _names:
        name = None
        try:
            d = data_get("/v2/leaderboard", {"user": addr, "timePeriod": "ALL"})
            name = (d.get("data") or {}).get("user_name")
        except Exception:
            pass
        _names[addr] = f"{name} ({short(addr)})" if name and not name.startswith("0x") else short(addr)
    return _names[addr]


def wallet_profile(addr, head):
    bits = []
    try:
        n = int(rpc("eth_getTransactionCount", [addr, "latest"]), 16)
        code = rpc("eth_getCode", [addr, "latest"])
        bits.append(("контракт" if code not in ("0x", "0x0") else "обычный кошелёк") + f", транзакций {n}"
                    + (" — свежий" if n < 20 and code in ("0x", "0x0") else ""))
    except Exception:
        pass
    funders, since = alchemy_funders(addr), "всего"
    if funders is None:
        funders, since = log_funders(addr, head), "за ~17ч"
    if funders:
        top = sorted(funders.items(), key=lambda kv: -kv[1])[:3]
        bits.append(f"пополняли долларами {since}: " + ", ".join(f"{who(a)} ${v:,.0f}" for a, v in top))
    return "; ".join(bits) or "нет данных"


def alchemy_funders(addr):
    """Кто присылал кошельку доллары за всё время (первые 1000 переводов). None — нет ключа или ошибка."""
    key = os.environ.get("POLYGON_RPC_KEY")
    if not key:
        return None
    body = {"jsonrpc": "2.0", "id": 1, "method": "alchemy_getAssetTransfers",
            "params": [{"toAddress": addr, "category": ["erc20"], "order": "asc", "maxCount": "0x3e8"}]}
    req = urllib.request.Request(ALCHEMY, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}",
        "User-Agent": "polymarket-disputes-scanner/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            rows = json.load(r)["result"]["transfers"]
    except Exception:
        return None
    out = {}
    for t in rows:
        if (t.get("asset") or "").upper() in ("USDC", "USDC.E", "USDT", "PUSD") and int(t["from"], 16):
            out[t["from"]] = out.get(t["from"], 0) + (t.get("value") or 0)
    return out


def log_funders(addr, head):
    funders = {}
    pad = "0x" + "0" * 24 + addr[2:]
    for tok in USDC:
        b, end, step = head - 30000, head, 10000
        while b <= end:
            try:
                logs = rpc("eth_getLogs", [{"address": tok, "topics": [TRANSFER, None, pad],
                                            "fromBlock": hex(b), "toBlock": hex(min(b + step - 1, end))}])
            except Exception:
                break
            for lg in logs:
                src = _addr(lg["topics"][1])
                funders[src] = funders.get(src, 0) + int(lg["data"], 16) / 1e6
            b += step
    return funders


def comments_section(e, n=5):
    try:
        import precedents as PR
        cs = PR.fetch_comments(_P().get, e, limit=n)
    except Exception:
        cs = []
    if not cs:
        return ["комментариев нет (или отключены)"]
    return [f"{c['at'][5:]} {c['name'][:16]}: {c['body'][:160]}" for c in cs[:n]]


def precedents_section(e, m, extra=()):
    try:
        import precedents as PR
        sim = PR.similar(m.get("question"), PR.category_of(e)[0], PR.DEFAULT_DIR, exclude=m.get("id"),
                         extra_tags=extra)
    except Exception:
        sim = []
    return [PR.short(x) for x in sim] if sim else []


def todo_section(m, e):
    out = []
    src = (m.get("resolutionSource") or e.get("resolutionSource") or "")
    if src:
        out.append(f"открыть источник и сверить значение: {src}")
    t = " ".join([(e.get("title") or ""), " ".join(t.get("slug", "") for t in e.get("tags") or [])]).lower()
    if any(x in t for x in ("counter-strike", "cs2", "dota", "valorant", "league-of-legends", "esports")):
        out.append("Liquipedia/HLTV: была ли карта сыграна, примечания о форфейте/техничке")
    if any(x in t for x in ("ncaa", "cbb", "college")):
        out.append("официальный протокол NCAA (live-страница, не серверный HTML): поправки счёта")
    out.append("Discord UMA: доводы сторон, если дело у голосования")
    return out


# ---------------------------------------------------------------- сборка

SECTIONS = [("правила", "rules"), ("статус UMA", "status"), ("Карты (PandaScore)", "maps"), ("событие", "siblings"), ("деньги за сутки", "money"),
            ("ончейн", "onchain"), ("обсуждение", "comments"), ("прецеденты", "precedents"), ("проверить руками", "todo")]


def maps_section(m, match):
    return [x for x in (PS.describe(match), PS.market_hint(m, match)) if x]


def build(e, m, onchain=True, extra_tags=()):
    parts = {}
    match = PS.fetch([e["gameId"]]).get(str(e["gameId"])) if e.get("gameId") and PS.is_esports(e) else None
    # матч не игрался, и правила закрывают его по последней цене: старые кейсы с 50-50 здесь сбивают
    # то же, если форфейтом отдана решающая карта: база собрана на форфейтах в середине матча
    old_rules = (PS.unplayed(match) and PS.unplayed_rule(m) == "fair") or PS.counted_by_rules(m, match)
    for name, fn in [("rules", lambda: rules_section(m, e)), ("status", lambda: status_section(m)),
                     ("maps", lambda: maps_section(m, match)),
                     ("siblings", lambda: siblings_section(e, m)), ("money", lambda: money_section(m, e)),
                     ("onchain", (lambda: onchain_section(m)) if onchain and disputes(m) else (lambda: [])),
                     ("comments", lambda: comments_section(e)),
                     ("precedents", lambda: [] if old_rules else precedents_section(e, m, extra_tags)), ("todo", lambda: todo_section(m, e))]:
        try:
            parts[name] = fn()
        except Exception as ex:  # раздел не собрался — остальные всё равно нужны
            parts[name] = [f"ошибка: {str(ex)[:80]}"]
    return parts


def render(e, m, parts, html=False, limit=3900):
    esc = (lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")) if html else str
    b = (lambda s: f"<b>{s}</b>") if html else (lambda s: s.upper())
    p = _jl(m.get("outcomePrices"), [])
    head = [b("ДОСЬЕ"), esc(m.get("question")), esc(f"{e.get('title')} · цена {p[0] if p else '?'}"),
            f"https://polymarket.com/event/{e.get('slug')}"]
    lines = head
    for title, key in SECTIONS:
        items = parts.get(key) or []
        if not items:
            continue
        lines.append("")
        lines.append(b(title))
        lines += [esc("— " + x) for x in items]
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit - 20] + "\n…(обрезано)"
    return text


def main():
    ap = argparse.ArgumentParser(description="Досье на спорный рынок Polymarket")
    ap.add_argument("slug")
    ap.add_argument("--market-id", help="какой рынок события (по умолч. — с наибольшим числом диспутов)")
    ap.add_argument("--no-onchain", action="store_true", help="без запросов к Polygon")
    a = ap.parse_args()
    P = _P()
    e = P.fetch_event_by_slug(a.slug)
    if not e:
        sys.exit("событие не найдено")
    ms = e.get("markets") or []
    if a.market_id:
        ms = [x for x in ms if str(x.get("id")) == str(a.market_id)]
    if not ms:
        sys.exit("рынок не найден")
    m = max(ms, key=lambda x: (P.dispute_count(x), _f(x.get("volume")) or 0))
    print(render(e, m, build(e, m, onchain=not a.no_onchain)))


if __name__ == "__main__":
    main()
