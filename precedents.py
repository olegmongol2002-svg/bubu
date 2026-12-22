#!/usr/bin/env python3
"""База прецедентов по спорным резолвам Polymarket.

Polymarket после закрытия рынка стирает историю предложений/диспутов (umaResolutionStatuses = []),
поэтому хронологию надо записывать, пока рынок открыт. Сканер (polymarket_disputes.py --precedents DIR)
на каждом проходе вызывает record(): заводит карточку на каждый рынок с диспутом (или с находкой
сканера), дописывает в неё смену статуса/диспутов/цены, снимки комментариев и итог после закрытия.

Карточки: DIR/cases/ГГГГ-ММ/<market id>.json, сводный индекс: DIR/index.json.
Ручные разборы (заметки, итог голосования UMA): precedents/seed/*.json — в репозитории.

CLI:
  python3 precedents.py search [текст] [--tag forfeit] [--open]   найти похожие кейсы
  python3 precedents.py show <market id>                          карточка целиком
  python3 precedents.py stats                                     как решаются споры по типам
  python3 precedents.py seed <slug> [--market-id ID] [--note ...]  завести ручной разбор
"""
import argparse
import datetime as dt
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SEED_DIR = os.path.join(HERE, "precedents", "seed")
DEFAULT_DIR = os.path.join(HERE, "data", "precedents")

# метки типа кейса: (метка, где искать, regex)
CASE_RULES = [
    ("forfeit", "all", r"forfeit|walkover|\bw/o\b|unable to field|disqualif|technical (?:loss|win|defeat)|tech(?:nical)? map"),
    ("score_correction", "all", r"stat(?:istical)? correction|score correction|corrected (?:the )?score|box ?score|official (?:score|stat)"),
    ("last_fair_price", "all", r"last fair (?:market )?price"),
    ("postponed", "all", r"postpon|reschedul|cancell?ed|suspended"),
    ("overtime", "all", r"overtime|extra time|\bOT\b|penalt(?:y|ies) shoot"),
    ("retirement", "all", r"\bretire[sd]?\b|retirement"),
    ("death", "q", r"\bdie\b|\bdies\b|\bdeath\b|\bdead\b|\bkilled\b"),
    ("appearance", "q", r"\bappear|\bcameo|^[A-Z][\w.' -]+ as [A-Z]"),
    ("mention", "q", r"\bsay\b|\bmention|\bsays\b|\bpost\b|\btweet"),
    ("player_prop", "q", r"\d+\+ (?:shots|assists|goals|points|rebounds)|rushing|receiving|passing yards|shots on target"),
    ("by_date", "q", r"\bby (?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d|\bby end of|\bby \.\.\.|in 20\d\d\?$"),
    ("timing", "all", r"before .{0,40}begins|already dead|before the (?:film|movie|match|event)|time ?zone"),
]
MARKET_TYPES = [
    ("map_winner", r"\bmap \d+ winner|\bgame \d+ winner"),
    ("games_total", r"games total|maps total|total maps"),
    ("spread", r"^spread|handicap"),
    ("total", r"\bo/u\b|over/under"),
    ("moneyline", r" vs\.? "),
]


def now_ts():
    return int(dt.datetime.now(dt.timezone.utc).timestamp())


def _jl(v, default=None):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return default
    return v if v is not None else default


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def count_runs(statuses, kind="disputed"):
    """Сколько раз был статус kind. Gamma часто пишет одно событие дважды подряд
    (proposed, proposed, disputed, disputed — это один диспут), поэтому повторы схлопываем."""
    st = _jl(statuses, []) or []
    return sum(1 for i, s in enumerate(st) if s == kind and (i == 0 or st[i - 1] != kind))


def disputes_of(m):
    return count_runs(m.get("umaResolutionStatuses"))


def market_type(q):
    q = (q or "").lower()
    for name, rx in MARKET_TYPES:
        if re.search(rx, q):
            return name
    return "other"


SPORT_ONLY = {"forfeit", "score_correction", "overtime", "retirement"}


def classify(question, comments=(), category=None):
    """Метки по вопросу и обсуждению. Текст правил не берём: шаблон у всех рынков одинаковый
    (forfeit, postponed, last fair price есть в правилах каждого матча). По комментариям метка
    ставится, только если о ней пишут хотя бы в двух разных сообщениях; спортивные метки — только
    для спорта/киберспорта."""
    if isinstance(comments, str):
        comments = [comments]
    sport = category in (None, "sports", "esports")
    tags = []
    for tag, where, rx in CASE_RULES:
        if tag in SPORT_ONLY and not sport:
            continue
        if re.search(rx, question or "", re.I):
            tags.append(tag)
        elif where == "all" and sum(1 for c in comments if re.search(rx, c or "", re.I)) >= 2:
            tags.append(tag)
    return tags


def category_of(e):
    slugs = [t.get("slug") for t in (e.get("tags") or []) if t.get("slug")]
    for c in ("esports", "sports", "politics", "crypto", "culture", "movies", "tech", "economy"):
        if c in slugs:
            return c, slugs[:8]
    return (slugs[0] if slugs else "other"), slugs[:8]


# ---------------------------------------------------------------- хранилище

def _case_path(d, mid, first_seen):
    month = dt.datetime.fromtimestamp(first_seen, dt.timezone.utc).strftime("%Y-%m")
    return os.path.join(d, "cases", month, f"{mid}.json")


def _load(p, default):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def load_index(d):
    return _load(os.path.join(d, "index.json"), {})


def index_entry(c, path):
    fin = c.get("final") or {}
    return {"path": path, "q": c["question"], "event": c["event"], "slug": c["slug"],
            "category": c.get("category"), "mtype": c.get("market_type"), "tags": c.get("tags", []),
            "first_seen": c["first_seen"], "disputes": c.get("max_disputes", 0),
            "closed": bool(fin), "winner": fin.get("winner"),
            "price_at_first_dispute": c.get("price_at_first_dispute"), "outcomes": c.get("outcomes"),
            "uma_vote": c.get("uma_vote"), "seed": bool(c.get("seed"))}


# ---------------------------------------------------------------- комментарии

def fetch_comments(get, e, limit=40):
    """Последние комментарии события; у спорта они живут в серии — берём по названиям команд."""
    out = []
    try:
        rows = get("/comments", {"parent_entity_type": "Event", "parent_entity_id": e.get("id"),
                                 "limit": limit, "order": "createdAt", "ascending": "false"}) or []
    except Exception:
        rows = []
    if not rows and e.get("series"):
        sid = (e["series"][0] or {}).get("id")
        start = e.get("startTime") or e.get("endDate") or ""
        words = {w for w in re.findall(r"[a-z0-9]{4,}", (e.get("title") or "").lower())
                 if w not in {"counter", "strike", "games", "total", "league", "series", "match"}}
        try:
            ser = get("/comments", {"parent_entity_type": "Series", "parent_entity_id": sid,
                                    "limit": 100, "order": "createdAt", "ascending": "false"}) or []
        except Exception:
            ser = []
        rows = [c for c in ser if (c.get("createdAt") or "") >= start[:10]
                and any(w in (c.get("body") or "").lower() for w in words)][:limit]
    for c in rows:
        out.append({"at": (c.get("createdAt") or "")[:16], "name": ((c.get("profile") or {}).get("name") or "")[:30],
                    "body": (c.get("body") or "")[:500]})
    return out


# ---------------------------------------------------------------- запись

def disputed_events(get, known_ids, d, max_fetch=20):
    """Открытые рынки в споре, которых нет в выборке сканера (фильмы, политика с далёкой датой).

    Для нового кейса берём событие целиком (теги, серия для комментариев), для известного хватает
    вложенного в рынок события."""
    try:
        ms = get("/markets", {"closed": "false", "limit": 500, "uma_resolution_status": "disputed"}) or []
    except Exception:
        return []
    idx, out, fetched = load_index(d), {}, 0
    for m in ms:
        mid = str(m.get("id"))
        if mid in known_ids or not m.get("events"):
            continue
        emb = m["events"][0]
        slug = emb.get("slug")
        if slug in out:
            out[slug]["markets"].append(m)
            continue
        e = None
        if mid not in idx and fetched < max_fetch:
            fetched += 1
            try:
                evs = get("/events", {"slug": slug})
                e = evs[0] if evs else None
            except Exception:
                e = None
        e = dict(e or emb)
        e["markets"] = [m]
        out[slug] = e
    return list(out.values())


def record(events, get, d, flagged=None, score_of=None, max_new=40, closed_out=None):
    """Обновить базу по открытым/недавно закрытым событиям сканера.

    flagged: {market_id: [kind, ...]} — находки сканера этого прохода (тоже заводим карточку).
    Возвращает число изменённых карточек.
    """
    flagged = flagged or {}
    idx = load_index(d)
    t = now_ts()
    changed, new_cases, seen = 0, 0, set()
    for e in events:
        for m in e.get("markets") or []:
            mid = str(m.get("id"))
            disp = disputes_of(m)
            if mid not in idx and not (disp >= 1 or mid in flagged):
                continue
            if mid not in idx and m.get("closed") and mid not in flagged:
                continue  # уже закрыт до нас: хронологии нет, не засоряем
            if mid not in idx and new_cases >= max_new:
                continue
            seen.add(mid)
            path = idx.get(mid, {}).get("path") or _case_path(d, mid, t)
            c = _load(path, None)
            if c is None:
                new_cases += 1
                cat, tags = category_of(e)
                c = {"id": mid, "condition_id": m.get("conditionId"), "question": m.get("question"),
                     "event": e.get("title"), "slug": e.get("slug"),
                     "url": f"https://polymarket.com/event/{e.get('slug')}",
                     "category": cat, "event_tags": tags, "market_type": market_type(m.get("question")),
                     "outcomes": _jl(m.get("outcomes"), []), "rules": m.get("description") or e.get("description"),
                     "resolution_source": m.get("resolutionSource") or e.get("resolutionSource"),
                     "event_start": e.get("startTime"), "event_end": e.get("finishedTimestamp") or e.get("endDate"),
                     "first_seen": t, "timeline": [], "comments": [], "scanner_flags": [],
                     "max_disputes": 0, "price_at_first_dispute": None, "final": None, "tags": []}
            prices = [_f(x) for x in _jl(m.get("outcomePrices"), [])]
            status = m.get("umaResolutionStatus")
            score = e.get("score")
            last = c["timeline"][-1] if c["timeline"] else None
            moved = last and prices and last.get("prices") and abs((prices[0] or 0) - (last["prices"][0] or 0)) >= 0.1
            if not last or last["status"] != status or last["disputes"] != disp or moved or last.get("score") != score:
                c["timeline"].append({"ts": t, "status": status, "disputes": disp, "prices": prices, "score": score})
                changed_now = True
            else:
                changed_now = False
            for k in flagged.get(mid, []):
                if k not in c["scanner_flags"]:
                    c["scanner_flags"].append(k)
                    changed_now = True
            if disp >= 1 and c["price_at_first_dispute"] is None:
                c["price_at_first_dispute"] = prices
            if c.get("count_v") != 2:  # до v2 диспуты считались с дублями — берём текущее число
                if disp:
                    c["max_disputes"] = disp
                c["count_v"] = 2
            new_disp = disp > c["max_disputes"]
            c["max_disputes"] = max(c["max_disputes"], disp)
            closing = m.get("closed") and not c["final"]
            # комментариев может не быть вовсе: пустой ответ перепроверяем раз в 6 часов, а не каждый проход
            if new_disp or closing or (not c["comments"] and t - c.get("comments_tried", 0) >= 6 * 3600):
                snap = fetch_comments(get, e)
                if not snap:
                    c["comments_tried"] = t
                    changed_now = True
                if snap:
                    c["comments"].append({"ts": t, "reason": "close" if closing else f"disputes={disp}", "items": snap})
                    c["comments"] = c["comments"][-6:]
                    changed_now = True
            if closing:
                c["final"] = final_of(m, c)
                changed_now = True
                if closed_out is not None and c["first_seen"] != t:  # был открыт при нас
                    closed_out.append(c)
            if changed_now or new_disp:
                bodies = list({i["body"] for s in c["comments"] for i in s["items"]})
                c["tags"] = sorted(set(classify(c["question"], bodies, c.get("category")) + c.get("manual_tags", [])
                                       + (["series_score_mismatch"] if "SCORE_MISMATCH" in c["scanner_flags"] else [])
                                       + (["last_open_market"] if "LAST_OPEN" in c["scanner_flags"] else [])))
                _save(path, c)
                idx[mid] = index_entry(c, path)
                changed += 1
    # открытые кейсы, которых нет в этом проходе: проверяем, не закрылись ли (раз в час на кейс)
    for mid, ent in list(idx.items()):
        if ent.get("closed") or ent.get("seed") or mid in seen:
            continue
        c = _load(ent["path"], None)
        if not c:
            continue
        if t - c.get("checked", 0) < 3600:
            continue
        c["checked"] = t
        try:
            m = get(f"/markets/{mid}")
        except Exception:
            _save(ent["path"], c)
            continue
        if m.get("closed"):
            ev = {"id": None, "title": c["event"], "series": None}
            try:
                evs = get("/events", {"slug": c["slug"]})
                ev = evs[0] if evs else ev
            except Exception:
                pass
            snap = fetch_comments(get, ev) if ev.get("id") else []
            if snap:
                c["comments"] = (c["comments"] + [{"ts": t, "reason": "close", "items": snap}])[-6:]
            c["final"] = final_of(m, c)
            idx[mid] = index_entry(c, ent["path"])
            changed += 1
            if closed_out is not None:
                closed_out.append(c)
        elif t - c["first_seen"] > 45 * 86400:
            c["final"] = {"winner": None, "note": "не закрылся за 45 дней, бросили следить"}
            idx[mid] = index_entry(c, ent["path"])
        _save(ent["path"], c)
    if changed or not os.path.exists(os.path.join(d, "index.json")):
        _save(os.path.join(d, "index.json"), idx)
    return changed


def final_of(m, c):
    prices = [_f(x) for x in _jl(m.get("outcomePrices"), [])]
    outs = _jl(m.get("outcomes"), []) or c.get("outcomes") or []
    winner = None
    if prices and outs:
        if prices[0] is not None and prices[0] >= 0.99:
            winner = outs[0]
        elif prices[0] is not None and prices[0] <= 0.01 and len(outs) > 1:
            winner = outs[1]
        elif prices[0] is not None and abs(prices[0] - 0.5) < 0.01:
            winner = "50-50"
        elif m.get("closed") and len(prices) == 2 and None not in prices and abs(sum(prices) - 1) < 0.01:
            winner = f"{prices[0]:g}/{prices[1]:g}"  # с 15.12.2026 несыгранные матчи закрывают по последней цене
    end = _parse(c.get("event_end"))
    closed = _parse((m.get("closedTime") or "").replace(" ", "T").split("+")[0] + "Z") if m.get("closedTime") else None
    return {"winner": winner, "prices": prices, "closed_time": m.get("closedTime"),
            "resolved_by": m.get("resolvedBy"), "auto": m.get("automaticallyResolved"),
            "disputes": c.get("max_disputes", 0), "dvm": c.get("max_disputes", 0) >= 2,
            "hours_end_to_close": round((closed - end).total_seconds() / 3600, 1) if (closed and end) else None,
            "last_open_prices": (c["timeline"][-1]["prices"] if c.get("timeline") else None)}


def _parse(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def seed_ids():
    ids = set()
    if os.path.isdir(SEED_DIR):
        for fn in os.listdir(SEED_DIR):
            m = re.search(r"__(\d+)\.json$", fn)
            if m:
                ids.add(m.group(1))
    return ids


def closure_text(c):
    """Короткий итог закрытого кейса для уведомления."""
    fin = c.get("final") or {}
    bits = [f"закрыт: {fin.get('winner') or '?'}"]
    h = fin.get("hours_end_to_close")
    if h is not None:
        bits.append(f"через {h / 24:.1f} дн. после конца события" if h >= 48 else f"через {h:.0f} ч после конца события")
    n = c.get("max_disputes") or 0
    bits.append(f"диспутов {n}" + (" — решало голосование UMA" if n >= 2 else "") if n else "без диспутов")
    p, outs = c.get("price_at_first_dispute"), c.get("outcomes") or []
    if p and outs and fin.get("winner") in outs and p[outs.index(fin["winner"])] is not None:
        pw = p[outs.index(fin["winner"])]
        bits.append(f"при первом диспуте победитель стоил {pw:.2f}" + (" — решили против рынка" if pw < 0.5 else ""))
    lp = fin.get("last_open_prices")
    if lp and outs and fin.get("winner") in outs and lp[outs.index(fin["winner"])] is not None:
        bits.append(f"последняя цена победителя до закрытия {lp[outs.index(fin['winner'])]:.3f}")
    if c.get("scanner_flags"):
        bits.append("сигналы сканера: " + ", ".join(c["scanner_flags"]))
    if c.get("tags"):
        bits.append("метки: " + ", ".join(c["tags"]))
    return "; ".join(bits)


def add_dossier(d, mid, text, keep=5):
    """Сохранить текст досье в карточку кейса (если карточка есть)."""
    ent = load_index(d).get(str(mid))
    if not ent:
        return False
    c = _load(ent["path"], None)
    if not c:
        return False
    c.setdefault("dossiers", []).append({"ts": now_ts(), "text": text})
    c["dossiers"] = c["dossiers"][-keep:]
    _save(ent["path"], c)
    return True


# ---------------------------------------------------------------- поиск

def all_entries(d=DEFAULT_DIR):
    ents = dict(load_index(d))
    if os.path.isdir(SEED_DIR):
        for fn in sorted(os.listdir(SEED_DIR)):
            if fn.endswith(".json"):
                c = _load(os.path.join(SEED_DIR, fn), None)
                if c:
                    ent = index_entry(c, os.path.join(SEED_DIR, fn))
                    live = ents.get(ent_id := str(c["id"]))
                    if live and live.get("closed") and not ent["closed"]:  # ручной разбор, итог — из живой базы
                        ent.update(closed=True, winner=live["winner"])
                    ents[ent_id] = ent
    return ents


def short(ent):
    w = ent.get("winner") or "?"
    bits = [f"{(ent.get('event') or '')[:50]} · {(ent.get('q') or '')[:45]} → {w}"]
    if ent.get("uma_vote"):
        bits.append(f"UMA {ent['uma_vote']}")
    elif ent.get("disputes"):
        bits.append(f"диспутов {ent['disputes']}")
    elif ent.get("closed"):
        bits.append("без диспутов")
    return " (".join(bits) + (")" if len(bits) > 1 else "")


def similar(question, category, d=DEFAULT_DIR, exclude=None, n=3, extra_tags=()):
    """Закрытые кейсы, похожие на рынок: общий тип кейса (+3), тот же тип рынка (+1), категория (+1).
    Метки берём из карточки рынка (там учтены комментарии), иначе — по вопросу."""
    ents = all_entries(d)
    own = ents.get(str(exclude)) or {}
    tags = set(own.get("tags") or classify(question, category=category)) | set(extra_tags)
    mtype = market_type(question)
    scored = []
    for mid, ent in ents.items():
        if mid == str(exclude) or not ent.get("closed") or not ent.get("winner"):
            continue
        common = tags & set(ent.get("tags") or [])
        if not common:
            continue
        s = 3 * len(common) + (ent.get("mtype") == mtype) + (ent.get("category") == category) + 2 * ent.get("seed", False)
        scored.append((s, ent.get("first_seen", 0), ent))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [e for _, _, e in scored[:n]]


# ---------------------------------------------------------------- CLI

def cmd_search(a):
    ents = all_entries(a.dir)
    rx = re.compile(a.text, re.I) if a.text else None
    rows = []
    for mid, e in ents.items():
        if a.tag and a.tag not in (e.get("tags") or []):
            continue
        if not a.open and not e.get("closed"):
            continue
        if rx and not rx.search(f"{e.get('event')} {e.get('q')} {e.get('slug')}"):
            continue
        rows.append((e.get("first_seen", 0), mid, e))
    for _, mid, e in sorted(rows, reverse=True)[:a.limit]:
        print(f"{mid:>8}  [{','.join(e.get('tags') or []) or '-'}]  {short(e)}")
    print(f"найдено: {len(rows)}", file=sys.stderr)


def cmd_show(a):
    e = all_entries(a.dir).get(str(a.id))
    if not e:
        sys.exit("нет такого кейса")
    c = _load(e["path"], {})
    print(json.dumps(c, ensure_ascii=False, indent=1))


def cmd_stats(a):
    ents = [e for e in all_entries(a.dir).values() if e.get("closed") and e.get("winner")]
    print(f"закрытых кейсов: {len(ents)}")
    groups = {}
    for e in ents:
        for t in (e.get("tags") or ["(без метки)"]):
            groups.setdefault(t, []).append(e)
    for t, es in sorted(groups.items(), key=lambda x: -len(x[1])):
        upset = 0
        known = 0
        for e in es:
            p, outs = e.get("price_at_first_dispute"), e.get("outcomes") or []
            if p and outs and e["winner"] in outs:
                pw = p[outs.index(e["winner"])]
                if pw is not None:
                    known += 1
                    upset += pw < 0.5
        dvm = sum(1 for e in es if (e.get("disputes") or 0) >= 2)
        line = f"{t:22} кейсов {len(es):4}  до голосования UMA {dvm:3}"
        if known:
            line += f"  решено против цены на момент 1-го диспута: {upset}/{known} ({upset / known:.0%})"
        print(line)


def cmd_seed(a):
    sys.path.insert(0, HERE)
    import polymarket_disputes as P
    evs = P.get("/events", {"slug": a.slug})
    if not evs:
        sys.exit("событие не найдено")
    e = evs[0]
    ms = [m for m in e["markets"] if not a.market_id or str(m["id"]) == str(a.market_id)]
    for m in ms:
        if not a.market_id and disputes_of(m) == 0:
            continue
        cat, tags = category_of(e)
        com = fetch_comments(P.get, e)
        c = {"id": str(m["id"]), "condition_id": m.get("conditionId"), "question": m.get("question"),
             "event": e.get("title"), "slug": e.get("slug"), "url": f"https://polymarket.com/event/{e.get('slug')}",
             "category": cat, "event_tags": tags, "market_type": market_type(m.get("question")),
             "outcomes": _jl(m.get("outcomes"), []), "rules": m.get("description"),
             "resolution_source": m.get("resolutionSource"), "event_start": e.get("startTime"),
             "event_end": e.get("finishedTimestamp") or e.get("endDate"), "score": e.get("score"),
             "first_seen": now_ts(), "timeline": [], "comments": [{"ts": now_ts(), "reason": "seed", "items": com}],
             "scanner_flags": [], "max_disputes": a.disputes if a.disputes is not None else disputes_of(m),
             "price_at_first_dispute": json.loads(a.price) if a.price else None,
             "final": None, "seed": True, "notes": a.note or "", "uma_vote": a.uma_vote}
        if m.get("closed"):
            c["final"] = final_of(m, c)
        if a.winner:
            c["final"] = dict(c["final"] or {}, winner=a.winner)
        c["manual_tags"] = a.tag or []
        c["tags"] = sorted(set(classify(c["question"], [i["body"] for i in com], cat) + c["manual_tags"]))
        p = os.path.join(SEED_DIR, f"{e['slug']}__{m['id']}.json")
        _save(p, c)
        print("записал", p, c["tags"], (c["final"] or {}).get("winner"))


def main():
    ap = argparse.ArgumentParser(description="База прецедентов спорных резолвов Polymarket")
    ap.add_argument("--dir", default=DEFAULT_DIR, help="папка базы (по умолч. data/precedents)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search", help="найти кейсы")
    s.add_argument("text", nargs="?", help="regex по событию/вопросу/slug")
    s.add_argument("--tag", help="метка: forfeit, score_correction, death, appearance, ...")
    s.add_argument("--open", action="store_true", help="включая ещё не закрытые")
    s.add_argument("--limit", type=int, default=50)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("show", help="карточка кейса")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("stats", help="статистика по типам кейсов")
    s.set_defaults(fn=cmd_stats)
    s = sub.add_parser("seed", help="ручной разбор в precedents/seed")
    s.add_argument("slug")
    s.add_argument("--market-id")
    s.add_argument("--note")
    s.add_argument("--uma-vote", help='напр. "Under 89.37%%"')
    s.add_argument("--winner", help="если рынок ещё не закрыт, но итог известен")
    s.add_argument("--disputes", type=int, help="сколько было диспутов (после закрытия API их не отдаёт)")
    s.add_argument("--price", help='цены исходов на момент 1-го диспута, JSON, напр. "[0.4, 0.6]"')
    s.add_argument("--tag", action="append", help="добавить метку вручную")
    s.set_defaults(fn=cmd_seed)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
