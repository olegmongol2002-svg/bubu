#!/usr/bin/env python3
"""Сканер спорных и ошибочно резолвящихся рынков Polymarket.

Что ищет (по всем рынкам, не только спорт):
  WRONG_PROPOSAL  рынок ещё не закрыт, исход предложен или в диспуте, а счёт матча говорит обратное
  CHEAP_WINNER    матч закончился, по счёту исход известен, а его можно купить дешевле $1
  DISPUTED        рынок с диспутами (umaResolutionStatuses, у новых рынков — события в Polygon, см. oracle.py)
  LADDER          лестница линий противоречит сама себе (O/U 2.5 = No, а O/U 3.5 = Yes)
  CONTESTED       событие давно кончилось, рынок не закрыт, цена в середине и книга живая
  WRONG_RESOLVED  рынок уже закрыт, но не так, как следует из счёта (денег тут нет, это статистика)
  WALLET          отслеживаемый кошелёк (--watch) купил исход в рынке, где матч уже кончился или идёт спор
  HUNTER          автопоиск (--discover): кошелёк стабильно зарабатывает на спорах и после конца матча
                  (считаем чистый итог вместе с проигрышами) — кандидат в --watch

Данные: публичный Gamma API Polymarket, счёт берётся из поля event.score.
Нужен только Python 3.8+, без зависимостей.

Примеры:
  python3 polymarket_disputes.py
  python3 polymarket_disputes.py --kinds WRONG_PROPOSAL,CHEAP_WINNER,DISPUTED
  python3 polymarket_disputes.py --telegram --state disputes-state.json
  python3 polymarket_disputes.py --slug atp-ono-lennonr-2026-11-22      # разобрать одно событие
"""
import argparse
import datetime as dt
import gzip
import html
import json
import math
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import disputers as DR
import oracle as OR
import pandascore as PS
import paper
from precedents import count_runs

API = "https://gamma-api.polymarket.com"
DATA_API = "https://data-api.polymarket.com"
UA = "polymarket-disputes-scanner/1.0"

KINDS = ["CLOSED", "WALLET", "HUNTER", "WRONG_PROPOSAL", "CHEAP_WINNER", "FORFEIT", "SCORE_MISMATCH", "LAST_OPEN", "DISPUTED",
         "LADDER", "CONTESTED", "WRONG_RESOLVED"]
PRIORITY = {k: i for i, k in enumerate(KINDS)}


# ---------------------------------------------------------------- API

def get(path, params=None, retries=4, base=API):
    url = base + path + ("?" + urllib.parse.urlencode(params) if params else "")
    err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": UA})
            with urllib.request.urlopen(req, timeout=90) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET {url}: {err}")


def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_events(closed, since, until, tag_id=None, max_events=50000, by="end_date"):
    """by: "end_date" или "start_time". endDate у матчей Polymarket ставит на 6 часов (киберспорт) или
    на 7 дней (остальной спорт) позже старта, поэтому только что сыгранные матчи ищем по старту."""
    params = {"closed": str(closed).lower(), "limit": 500,
              f"{by}_min": iso(since), f"{by}_max": iso(until)}
    if tag_id:
        params["tag_id"] = tag_id
    out, cursor = [], None
    while len(out) < max_events:
        p = dict(params)
        if cursor:
            p["after_cursor"] = cursor
        d = get("/events/keyset", p)
        evs = d.get("events") or []
        out += evs
        cursor = d.get("next_cursor")
        if not cursor or not evs:
            break
    return out


def fetch_event_by_slug(slug):
    d = get("/events", {"slug": slug})
    return d[0] if d else None


# ---------------------------------------------------------------- helpers

def jl(v, default=None):
    if v is None:
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        return json.loads(v)
    except Exception:  # noqa: BLE001
        return default


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_time(s):
    if not s:
        return None
    s = str(s).strip().replace(" ", "T")
    s = re.sub(r"\+00(:00)*$", "+00:00", s)
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        try:
            t = dt.datetime.fromisoformat(s[:19])
        except ValueError:
            return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def dispute_count(m):
    return count_runs(m.get("umaResolutionStatuses"))


def market_state(m):
    """Что сейчас 'думает' рынок: (цена первого исхода, решён ли окончательно)."""
    prices = jl(m.get("outcomePrices"), [])
    p0 = fnum(prices[0]) if prices else None
    return p0, bool(m.get("closed"))


CLOB = "https://clob.polymarket.com"


def book_asks(m, idx, max_price):
    """Реальные заявки на продажу исхода idx из книги CLOB: [(цена, кол-во)] с ценой <= max_price."""
    tokens = jl(m.get("clobTokenIds"), [])
    if len(tokens) <= idx:
        return None
    try:
        req = urllib.request.Request(f"{CLOB}/book?token_id={tokens[idx]}", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            book = json.loads(r.read())
    except urllib.error.HTTPError as ex:
        return [] if ex.code == 404 else None  # 404 — торги уже остановлены, купить нечего
    except Exception:  # noqa: BLE001
        return None
    asks = [(fnum(x.get("price")), fnum(x.get("size"))) for x in book.get("asks") or []]
    return sorted((p, q) for p, q in asks if p is not None and q and p <= max_price)


def ask_for(m, idx):
    """Лучшая цена покупки исхода idx (0 или 1)."""
    if idx == 0:
        return fnum(m.get("bestAsk"))
    bid = fnum(m.get("bestBid"))
    return None if bid is None or bid <= 0 else round(1 - bid, 4)


# ---------------------------------------------------------------- score parsing

TENNIS = {"atp", "wta", "itf", "atp-doubles", "wta-doubles", "daviscup", "bjk", "utr", "challenger"}


def series_consistent(maps_part, a, b, bo):
    """Проверка счёта серии по картам: '13-9,10-13,7-13,6-13,NA' против '2-3'.

    Несостыковка, если по картам кто-то набрал победы раньше, чем серия закончилась,
    или побед по картам больше, чем в счёте серии.
    """
    maps = [x.strip() for x in maps_part.split(",") if x.strip()]
    while len(maps) > a + b and maps[-1].upper() == "NA":
        maps.pop()  # «13-2,13-11,NA» при 2-0: до третьей карты просто не дошло
    if not maps or all(re.fullmatch(r"0+-0+", x) for x in maps):
        return True  # по картам данных нет (бывает '000-000')
    if "missing" in maps:
        return False  # счёт карты ещё не пришёл (или его не было)
    need = bo // 2 + 1 if bo else max(a, b)
    wa = wb = 0
    for i, x in enumerate(maps):
        mm = re.fullmatch(r"(\d+)-(\d+)", x)
        if mm:
            x1, y1 = int(mm.group(1)), int(mm.group(2))
            wa += x1 > y1
            wb += y1 > x1
        if max(wa, wb) >= need and i < len(maps) - 1:
            return False  # серия уже закончилась, а карты ещё есть
    if wa > a or wb > b:
        return False
    if len(maps) > a + b:
        return False
    return True


def unplayed_maps(e):
    """Номера карт, чьи рынки 'Map N Winner' закрыты 50-50 (= карта не сыграна: техническая, форфейт, фора)."""
    out = []
    for m in e.get("markets") or []:
        if m.get("sportsMarketType") != "child_moneyline" or not m.get("closed"):
            continue
        p = jl(m.get("outcomePrices"), [])
        mm = re.search(r"(?:Map|Game)\s*(\d+)", m.get("question") or "")
        if mm and p and 0.4 < (fnum(p[0]) or 0) < 0.6:
            out.append(int(mm.group(1)))
    return sorted(out)


def suspicious_maps(e, hanging=True):
    """Карты, которые могли быть не сыграны, хотя их рынок ещё не закрыт 50-50:
    счёт всухую 13-0/16-0 (так пишут техническое поражение) или рынок 'Map N Winner' всё ещё открыт,
    хотя рынок на серию уже закрыт (сыгранную карту закрывают автоматически сразу; hanging=False — не учитывать)."""
    s = (e.get("score") or "").strip()
    if "|" not in s:
        return []
    out = set()
    for i, x in enumerate(s.split("|")[0].split(","), 1):
        mm = re.fullmatch(r"\s*(\d+)-(\d+)\s*", x)
        if mm and min(int(mm.group(1)), int(mm.group(2))) == 0 and max(int(mm.group(1)), int(mm.group(2))) >= 10:
            out.add(i)
    ms = e.get("markets") or []
    series_closed = any(m.get("sportsMarketType") == "moneyline" and m.get("closed") for m in ms)
    if series_closed and hanging:
        for m in ms:
            mm = re.search(r"(?:Map|Game)\s*(\d+)\s+Winner", m.get("question") or "")
            if mm and m.get("sportsMarketType") == "child_moneyline" and not m.get("closed"):
                out.add(int(mm.group(1)))
    return sorted(out)


def score_mismatch(e, now=None):
    """Текст причины, если счёт события противоречит сам себе (киберспорт: карты vs серия, несыгранные карты).

    Сразу после матча рынки карт закрываются не одновременно с серией, а счёт обновляется с задержкой,
    поэтому эти два признака учитываем с паузой (сен-дек 2026: через час висит карта в 75 матчах из 4847)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    s = (e.get("score") or "").strip()
    if not e.get("ended") or "|" not in s:
        return None
    ms = re.search(r"\|(\d+)-(\d+)\|", s)
    skipped = unplayed_maps(e) if ms and ms.group(1) + ms.group(2) != "00" else []  # 0-0 = матч отменён
    if skipped:
        return (f"рынок(и) на карту {', '.join(map(str, skipped))} закрыты 50-50 (карта не сыграна: техническое, "
                f"форфейт или фора), а счёт {s} её учитывает — спор «сыграно» vs «засчитано» для тоталов/фор")
    closed = [t for m in e.get("markets") or [] if m.get("sportsMarketType") == "moneyline"
              and (t := parse_time(m.get("closedTime")))]
    settled = not closed or now - max(closed) >= dt.timedelta(hours=1)
    sus = suspicious_maps(e, hanging=settled) if ms and ms.group(1) + ms.group(2) != "00" else []
    if sus:
        return (f"карта {', '.join(map(str, sus))}: счёт всухую или её рынок не закрыт вместе с серией — похоже на "
                f"техническое поражение/форфейт (счёт {s}); спор «сыграно» vs «засчитано» для тоталов/фор")
    parts = s.split("|")
    m = re.match(r"^(\d+)-(\d+)$", parts[1].strip()) if len(parts) > 1 else None
    if not m or m.group(1) == m.group(2) == "0":
        return None
    bo = re.search(r"(\d+)", parts[2]) if len(parts) > 2 else None
    a, b = int(m.group(1)), int(m.group(2))
    if series_consistent(parts[0], a, b, int(bo.group(1)) if bo else None):
        return None
    finished = parse_time(e.get("finishedTimestamp"))
    over = finished or (max(closed) if closed else None)
    if not finished and "missing" in parts[0] and e.get("_ended_seen"):
        # время конца неизвестно: ждём счёт карты с момента, когда сами увидели конец, даже если серия ещё открыта
        seen = dt.datetime.fromtimestamp(e["_ended_seen"], dt.timezone.utc)
        over = min(over, seen) if over else seen
    if over and now - over < dt.timedelta(minutes=30):
        return None  # счёт ещё может обновиться
    return (f"счёт по картам ({parts[0]}) не сходится со счётом серии {a}-{b}"
            " — бывает при технической карте (фора из верхней сетки), переигровке или ошибке в данных")


def mark_ended(events, state, now):
    """Запомнить, когда впервые увидели конец матча со счётом карты «missing»: Polymarket это время даёт не всегда."""
    ts, seen = int(now.timestamp()), state.setdefault("ended_seen", {})
    for e in events:
        if e.get("ended") and "missing" in (e.get("score") or ""):
            e["_ended_seen"] = seen.setdefault(str(e.get("id")), ts)
    state["ended_seen"] = {k: t for k, t in seen.items() if ts - t < 14 * 86400}


def parse_score(e):
    """Возвращает dict со счётом завершённого события или None.

    kind='points': {'a','b'}          (баскетбол, хоккей, футбол, амер. футбол, крикет...)
    kind='series': {'a','b','bo'}     (киберспорт, BO3/BO5)
    kind='tennis': {'sets': [(x,y),...], 'complete': bool, 'a','b'}
    Первое число всегда относится к outcomes[0] рынка moneyline (проверено на закрытых рынках).
    """
    s = (e.get("score") or "").strip()
    if not s or not e.get("ended"):
        return None
    if (e.get("period") or "").upper() == "CAN":
        return None  # помечен отменённым: счёт застыл, а матч мог и не кончиться (Thunder – Renegades 27.12.2026)
    sport = ((e.get("sport") or {}).get("sport") or "").lower()
    if "|" in s:
        parts = s.split("|")
        m = re.match(r"^(\d+)-(\d+)$", parts[1].strip()) if len(parts) > 1 else None
        if not m:
            return None
        bo = re.search(r"(\d+)", parts[2]) if len(parts) > 2 else None
        if m.group(1) == m.group(2) == "0":
            return None  # матч не сыгран / отменён
        bo_n = int(bo.group(1)) if bo else None
        if not series_consistent(parts[0], int(m.group(1)), int(m.group(2)), bo_n):
            return None  # счёт по картам не сходится со счётом серии — не доверяем
        if unplayed_maps(e) or suspicious_maps(e):
            return None  # есть несыгранная (засчитанная) или подозрительная карта — тоталы/форы спорные
        return {"kind": "series", "a": int(m.group(1)), "b": int(m.group(2)),
                "bo": int(bo.group(1)) if bo else None}
    is_tennis = sport in TENNIS or "," in s or "(" in s
    if is_tennis:
        sets = []
        for chunk in s.split(","):
            m = re.match(r"^\s*(\d+)-(\d+)", chunk)
            if not m:
                return None
            sets.append((int(m.group(1)), int(m.group(2))))
        if not sets or sets == [(0, 0)]:
            return None

        def done(x, y):
            hi, lo = max(x, y), min(x, y)
            return (hi >= 6 and hi - lo >= 2) or (hi == 7 and lo == 6) or (hi >= 10 and hi - lo >= 2)

        complete_flags = [done(x, y) for x, y in sets]
        a = sum(1 for (x, y), c in zip(sets, complete_flags) if c and x > y)
        b = sum(1 for (x, y), c in zip(sets, complete_flags) if c and y > x)
        need = 3 if max(a, b) >= 3 or len(sets) > 3 else 2
        complete = all(complete_flags) and max(a, b) >= need
        return {"kind": "tennis", "sets": sets, "set_done": complete_flags,
                "complete": complete, "a": a, "b": b}
    m = re.match(r"^(\d+)\s*-\s*(\d+)$", s)
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    if (sport.startswith("cric") or (e.get("slug") or "").startswith("cric")) and not cricket_score_ok(e, a, b):
        return None
    return {"kind": "points", "a": a, "b": b}


def cricket_score_ok(e, a, b):
    """Верить ли счёту в крикете: больше ранов — не всегда победа.

    В дождь цель пересчитывают по DLS (Renegades – Hurricanes 24.12.2026: 134-153, выиграли Renegades), при
    равенстве играют супер-овер, а несыгранный матч закрывают 50-50. За сен-дек 2026 счёт разошёлся с итогом
    в 9 матчах из 114. Поэтому верим счёту, только если рынок победителя за ту же команду."""
    m = next((m for m in e.get("markets") or [] if m.get("sportsMarketType") == "moneyline"), None)
    p0 = market_state(m)[0] if m else None
    if a == b or p0 is None:
        return False
    return (p0 if a > b else 1 - p0) > 0.5


def team_names(e):
    """[team_a, team_b] в порядке счёта."""
    for m in e.get("markets") or []:
        if m.get("sportsMarketType") == "moneyline":
            o = jl(m.get("outcomes"), [])
            if len(o) == 2 and o != ["Yes", "No"]:
                return o
            q = m.get("question") or ""
            mm = re.match(r"Will (.+?) vs\.? (.+?) end in a draw", q)
            if mm:
                return [mm.group(1), mm.group(2)]
    title = re.sub(r"^[^:]*:\s*", "", e.get("title") or "")
    title = re.sub(r"\s+-\s+[^-]*$", "", title)  # "... - More Markets", "... - Exact Score"
    title = re.sub(r"\s*\(.*?\)\s*$", "", title)
    parts = re.split(r"\s+vs\.?\s+", title)
    return parts if len(parts) == 2 else None


def side_of(name, teams):
    """Индекс команды (0/1) по имени или аббревиатуре; None, если не однозначно.

    Сравнение по целым словам: короткое имя вроде 'AZ' не должно совпадать с 'Graz'.
    """
    if not teams or not name:
        return None
    n = norm(name)
    if not n:
        return None
    exact = [i for i, t in enumerate(teams) if norm(t) == n]
    if len(exact) == 1:
        return exact[0]
    nw = set(n.split())

    def unique(cands):
        return cands[0] if len(cands) == 1 else None

    # все слова одного имени входят в другое (целыми словами)
    by_words = [i for i, t in enumerate(teams)
                if nw <= set(norm(t).split()) or set(norm(t).split()) <= nw]
    if by_words:
        return unique(by_words)
    # аббревиатура (LLH, PRE): начало склеенного имени
    compact = n.replace(" ", "")
    by_prefix = [i for i, t in enumerate(teams) if norm(t).replace(" ", "").startswith(compact)]
    return unique(by_prefix)


LINE_RE = re.compile(r"\(([+-]?\d+(?:\.\d+)?)\)")
OU_RE = re.compile(r"O/U\s*([\d.]+)|Over/Under\s*([\d.]+)", re.I)


def ou_line(text):
    m = OU_RE.search(text or "")
    if not m:
        return None
    return float(m.group(1) or m.group(2))


def over_under(total, line, outcomes):
    """Индекс победившего исхода для O/U рынка."""
    if total == line:
        return 0.5
    over = total > line
    o = [x.lower().split()[0] if x.strip() else "" for x in outcomes]  # "Over 2.5" -> "over"
    if "over" in o and "under" in o:
        return o.index("over") if over else o.index("under")
    if o[:2] == ["yes", "no"]:
        return 0 if over else 1
    return None


def expected_outcome(m, e, sc, teams):
    """Ожидаемый исход по счёту: 0, 1, 0.5 (50-50) или None (не умеем/нет данных)."""
    if not sc:
        return None
    t = m.get("sportsMarketType") or ""
    q = m.get("question") or ""
    g = m.get("groupItemTitle") or ""
    outcomes = jl(m.get("outcomes"), [])
    if len(outcomes) != 2:
        return None
    yn = [x.lower() for x in outcomes] == ["yes", "no"]

    # ---- теннис
    if sc["kind"] == "tennis":
        sets = sc["sets"]
        if t == "moneyline":
            if not sc["complete"]:
                return None  # отказ: победитель тот, кто прошёл дальше, по счёту не видно
            return 0 if sc["a"] > sc["b"] else 1
        if t in ("tennis_first_set_winner", "tennis_set_winner"):
            mm = re.search(r"Set\s*(\d)", q) if t == "tennis_set_winner" else None
            n = int(mm.group(1)) if mm else 1
            if n > len(sets) or not sc["set_done"][n - 1]:
                return 0.5 if sc["complete"] else None
            x, y = sets[n - 1]
            return 0 if x > y else 1
        if not sc["complete"]:
            return None
        if t == "tennis_set_totals":
            line = ou_line(q)
            return None if line is None else over_under(len(sets), line, outcomes)
        if t == "tennis_match_totals":
            line = ou_line(q)
            games = sum(x + y for x, y in sets)
            return None if line is None else over_under(games, line, outcomes)
        if t == "tennis_set_handicap":
            mm = re.search(r"Set Handicap:\s*(.+?)\s*\(([+-]?[\d.]+)\)", q)
            if not mm:
                return None
            fav = side_of(mm.group(1), teams)
            if fav is None:
                return None
            line = float(mm.group(2))
            diff = (sc["a"] - sc["b"]) * (1 if fav == 0 else -1)
            o0 = side_of(outcomes[0], teams)
            fav_covers = diff + line > 0
            return 0 if (o0 == fav) == fav_covers else 1
        return None

    a, b = sc["a"], sc["b"]

    # футбол: рынки на 90 минут, а счёт может быть после доп. времени/пенальти
    period = (e.get("period") or "").upper()
    if "90 MINUTES" in (m.get("description") or "").upper() and re.search(r"AET|ET|PEN|AP|OT", period):
        return None

    # ---- киберспорт (серия)
    if sc["kind"] == "series":
        if t == "moneyline":
            return None if a == b else (0 if a > b else 1)
        if t == "totals" and "game" in (q + g).lower():
            line = ou_line(q) or ou_line(g)
            return None if line is None else over_under(a + b, line, outcomes)
        if t == "map_handicap":
            mm = re.search(r"Handicap:\s*(.+?)\s*\(([+-]?[\d.]+)\)", q)
            o0 = side_of(outcomes[0], teams)
            if not mm or o0 is None:
                return None
            line = float(mm.group(2))
            diff = (a - b) * (1 if o0 == 0 else -1)
            return 0 if diff + line > 0 else 1
        return None

    # ---- очки/голы
    if t == "moneyline":
        if not yn:
            return None if a == b else (0 if a > b else 1)
        if "draw" in q.lower():
            return 0 if a == b else 1
        mm = re.match(r"Will (.+?) win", q)
        i = side_of(mm.group(1), teams) if mm else None
        if i is None:
            return None
        won = (a > b) if i == 0 else (b > a)
        return 0 if won else 1
    if t in ("totals",) and not re.search(r"half|quarter|q\d|period|inning|map|set", q, re.I):
        line = ou_line(q) or ou_line(g)
        return None if line is None else over_under(a + b, line, outcomes)
    if t == "spreads" and not re.search(r"half|quarter|q\d", q + g, re.I):
        mm = re.search(r"Spread:\s*(.+?)\s*\(([+-]?[\d.]+)\)", q)
        if not mm:
            return None
        i = side_of(mm.group(1), teams)
        o0 = side_of(outcomes[0], teams)
        if i is None or o0 is None:
            return None
        line = float(mm.group(2))
        diff = (a - b) * (1 if i == 0 else -1)
        if diff + line == 0:
            return 0.5
        covers = diff + line > 0
        return 0 if (o0 == i) == covers else 1
    if t in ("team_totals", "soccer_team_totals") and not re.search(r"half|quarter|q\d", q, re.I):
        line = ou_line(q) or ou_line(g)
        name = re.sub(r"\s*O/U.*$", "", g).strip() or None
        i = side_of(name, teams)
        if line is None or i is None:
            return None
        return over_under(a if i == 0 else b, line, outcomes)
    if t == "both_teams_to_score":
        return 0 if (a > 0 and b > 0) else 1
    if t == "soccer_exact_score":
        mm = re.search(r"Exact Score:\s*(.+?)\s+(\d+)\s*-\s*(\d+)\s+(.+?)\?", q)
        if not mm:
            return None
        i = side_of(mm.group(1), teams)
        if i is None:
            return None
        x, y = int(mm.group(2)), int(mm.group(3))
        if i == 1:
            x, y = y, x
        return 0 if (a, b) == (x, y) else 1
    return None


# ---------------------------------------------------------------- ladders

THRESH_RE = re.compile(
    r"(?:O/U|Over/Under|above|over|more than|greater than|at least|≥|>)\s*\$?([\d][\d,]*(?:\.\d+)?)\s*([kKmMbB])?",
    re.I)
MULT = {"k": 1e3, "m": 1e6, "b": 1e9}


def ladder_key(m):
    """(группа, линия) для рынков вида 'X: Stat O/U 3.5' / 'Bitcoin above $100k'."""
    q = m.get("question") or ""
    g = m.get("groupItemTitle") or ""
    text = g if THRESH_RE.search(g) else q
    mm = THRESH_RE.search(text)
    if not mm:
        return None
    line = float(mm.group(1).replace(",", "")) * MULT.get((mm.group(2) or "").lower(), 1)
    group = norm(THRESH_RE.sub("#", q))
    outcomes = [x.lower() for x in jl(m.get("outcomes"), [])]
    if outcomes not in (["yes", "no"], ["over", "under"]):
        return None
    return group, line


def decided(m):
    """1 = 'больше' (Yes/Over), 0 = 'меньше', None = не решено."""
    p0, closed = market_state(m)
    if p0 is None:
        return None
    hi, lo = (0.99, 0.01) if closed else (0.97, 0.03)
    if p0 >= hi:
        return 1
    if p0 <= lo:
        return 0
    return None


def ladder_violations(e):
    groups = {}
    for m in e.get("markets") or []:
        k = ladder_key(m)
        if k:
            groups.setdefault(k[0], []).append((k[1], m))
    out = []
    for _, items in groups.items():
        items.sort(key=lambda x: x[0])
        dec = [(line, m, decided(m)) for line, m in items]
        dec = [x for x in dec if x[2] is not None]
        # 'больше X' должно быть невозрастающим по X: Yes на большей линии при No на меньшей = противоречие
        for i in range(len(dec)):
            for j in range(i + 1, len(dec)):
                lo_line, lo_m, lo_v = dec[i]
                hi_line, hi_m, hi_v = dec[j]
                if lo_v == 0 and hi_v == 1:
                    out.append((lo_m, hi_m, lo_line, hi_line))
    return out


# ---------------------------------------------------------------- analysis

def event_url(e):
    return f"https://polymarket.com/event/{e.get('slug')}"


def finding(kind, e, m, msg, edge=None, **extra):
    p0, _ = market_state(m)
    d = {"kind": kind, "event": e.get("title"), "market": m.get("question"), "market_id": m.get("id"),
         "url": event_url(e), "price": p0, "liquidity": fnum(m.get("liquidity")),
         "event_id": e.get("id"), "disputes": dispute_count(m), "status": m.get("umaResolutionStatus"),
         "score": e.get("score"), "msg": msg, "edge": edge}
    d.update(extra)
    return d


def score_contradicted(e, sc, teams, limit=2):
    """True, если >= limit рынков события уверенно решены против счёта.

    Пример: футбол, рынки считаются по 90 минутам (0-0), а в score лежит счёт после доп. времени (1-1):
    тогда 'Exact 0-0' = Yes, 'O/U 0.5' = Under, 'обе забьют' = No — всё против счёта.
    Резолв 50-50 противоречием не считается (это как раз ошибки, которые мы ищем).
    """
    bad = 0
    for m in e.get("markets") or []:
        exp = expected_outcome(m, e, sc, teams)
        if exp not in (0, 1):
            continue
        p0, closed = market_state(m)
        if p0 is None:
            continue
        hi, lo = (0.99, 0.01) if closed else (0.97, 0.03)
        got = 0 if p0 >= hi else 1 if p0 <= lo else None
        if got is not None and got != exp:
            bad += 1
            if bad >= limit:
                return True
    return False


def result_name(m):
    p0, outs = market_state(m)[0], jl(m.get("outcomes"), [])
    if p0 is None or len(outs) != 2:
        return "?"
    return outs[0] if p0 >= 0.99 else outs[1] if p0 <= 0.01 else "50-50" if 0.49 < p0 < 0.51 else f"{p0:g}/{1 - p0:g}"


NOT_STARTED = re.compile(r"(?:does not|doesn't|did not) (?:start|play|appear)\b[^.]*last fair market price", re.I)


def absent_player(e, m):
    """Проп на игрока, который не вышел: по правилам последняя справедливая цена, соседний рынок на него
    уже закрыт дробью. Спорить не о чем, рынок просто ещё не дошёл до закрытия (Rudoni, 27.12.2026)."""
    who, colon, _ = (m.get("question") or "").partition(":")
    if not colon or not NOT_STARTED.search(re.sub(r"\s+", " ", m.get("description") or "")):
        return False
    return any(x.get("closed") and (x.get("question") or "").startswith(who + ":")
               and 0.01 <= (market_state(x)[0] or 0) <= 0.99 for x in e.get("markets") or [])


GOAL_PROP = re.compile(r": (?:Anytime Goalscorer|(\d+)\+ goals)$")
FAIR_GAP = 0.10  # итог отличался от последней сделки до матча максимум на 0.13, обычно меньше


def dull_goal_prop(e, m, state):
    """Рынок на гол игрока, который не начинал матч: оракулу предложена последняя справедливая цена, никто не спорит,
    и купить заметно дешевле неё нельзя. Такой алерт приходил почти после каждого матча АПЛ и ничего не давал.

    Цену берём из сделок до матча. Если их не было, известен только потолок: по 15–30.12.2026 Yes на «Anytime»
    закрывали не дороже 0.36 (43 рынка), на «2+ goals» не дороже 0.07 (20), поэтому судим лишь о дешёвом No."""
    kind = GOAL_PROP.search((m.get("question") or "").strip())
    if not kind or not NOT_STARTED.search(re.sub(r"\s+", " ", m.get("description") or "")):
        return False
    OR.apply(m, state)
    o = m.get("_oracle") or {}
    cur = o.get("current") or {}
    if o.get("disputes") or cur.get("price") is None or cur.get("disputer") \
            or OR.outcome(cur["price"], cur.get("names") or {}) != OR.FAIR:
        return False
    books = [book_asks(m, i, 1) for i in (0, 1)]
    if None in books:
        return False  # стакан не ответил: лучше лишний алерт
    try:
        ref = price_before(m, parse_time(e.get("startTime")).timestamp())[0]
    except Exception:  # noqa: BLE001
        return False
    yes, no = (b[0][0] if b else 1 for b in books)
    if ref is None:
        return no > 1 - (0.08 if kind.group(1) else 0.36) - 0.04
    return yes > ref - FAIR_GAP and no > 1 - ref - FAIR_GAP


def still_playing(e, now):
    """Матч прервали (доиграют позже) или он ещё идёт, хотя сеты и тоталы уже закрыты (Mikulskyte–Arango, 02.01.2027).

    Флаг live иногда остаётся после конца матча, поэтому через LIVE_HOURS после старта ему не верим."""
    start = parse_time(e.get("startTime"))
    if e.get("ended") or e.get("finishedTimestamp") or not start:
        return False
    if (e.get("period") or "").upper() in ("SUS", "INT"):
        return now - start < dt.timedelta(days=14)  # не доиграли за две недели — рынок уже можно решать
    return bool(e.get("live")) and now - start < dt.timedelta(hours=LIVE_HOURS)


LIVE_HOURS = 8


def last_open(e, now, min_hours=1.0, min_vol=500, share=0.7, state=None):
    """Матч кончился, почти все его рынки закрыты, а 1-3 висят с живой ценой.

    По истории сен-дек 2026 так выглядели все крупные спорные случаи в киберспорте (regain, yngods,
    KaBuM, EXODIA, LDP, Mena, potn9ki). Возвращает (рынки, часов с закрытия соседей, итоги соседей)."""
    start = parse_time(e.get("startTime"))
    ms = e.get("markets") or []
    if not start or start > now or len(ms) < 2 or e.get("negRisk") or "-winner-" in (e.get("slug") or "") \
            or still_playing(e, now):
        return None  # negRisk и «победитель турнира» — не матч, там исходы закрываются по одному
    done = sorted(((parse_time(m.get("closedTime")), m) for m in ms if m.get("closed") and m.get("closedTime")),
                  key=lambda x: x[0])
    hang = []
    for m in ms:
        p0 = market_state(m)[0]
        if m.get("closed") or p0 is None or len(jl(m.get("outcomes"), [])) != 2:
            continue
        if m.get("acceptingOrders") is False:
            continue  # торги остановлены, купить уже нельзя
        if absent_player(e, m):
            continue
        if 0.03 < p0 < 0.97 and abs(p0 - 0.5) > 0.015 and (fnum(m.get("volumeNum") or m.get("volume")) or 0) >= min_vol:
            hang.append(m)
    if not done or not hang or len(hang) > 3 or len(done) < share * len(ms) and len(ms) - len(done) > 2:
        return None
    since = max(done[min(int(len(done) * share), len(done) - 1)][0], start)
    hours = (now - since).total_seconds() / 3600
    over = e.get("ended") or e.get("finishedTimestamp") or any(m.get("sportsMarketType") == "moneyline" for _, m in done)
    if hours < (min_hours if over else 3):  # конец матча неизвестен (ITF) — ждём дольше, вдруг ещё играют
        return None
    hang = [m for m in hang if not dull_goal_prop(e, m, state)]
    if not hang:
        return None
    # сначала главное: победитель, тоталы, форы, карты; пропсы без торгов не интересны
    order = {"moneyline": 0, "totals": 1, "map_handicap": 1, "child_moneyline": 2}
    top = sorted((m for _, m in done if (fnum(m.get("volumeNum") or m.get("volume")) or 0) > 0),
                 key=lambda m: (order.get(m.get("sportsMarketType"), 3), -(fnum(m.get("volumeNum")) or 0)))
    return hang, hours, top


def last_open_msg(e, m, hang, hours, top):
    outs = jl(m.get("outcomes"), [])
    seen, brief = {}, []
    for m2 in top:  # не больше двух рынков одного типа, иначе баскетбол — сплошные тоталы
        t = m2.get("sportsMarketType")
        seen[t] = seen.get(t, 0) + 1
        if seen[t] <= (3 if t == "child_moneyline" else 2):
            brief.append(m2)
    buy = [f"{outs[i]} {x:.3f}" for i in (0, 1) if (x := ask_for(m, i)) is not None and 0 < x < 1]
    sib = "; ".join(f"{re.sub(r'^.* - (?=(Map|Game) )', '', m2.get('question') or '')[:60]} → {result_name(m2)}"
                    for m2 in brief[:7])
    halves = sum(result_name(m2) == "50-50" for m2 in top)
    return (f"соседние рынки закрыты {hours:.0f}ч назад, этот висит, цена {outs[0]} {market_state(m)[0]:.3f}"
            + (f"; купить: {', '.join(buy)}" if buy else "")
            + (f"; счёт {e.get('score')}" if e.get("score") else "")
            + (f"; ещё висят: {len(hang) - 1}" if len(hang) > 1 else "")
            + (f". Соседи: {sib}" if sib else "") + (f" (50-50: {halves} из {len(top)})" if halves else ""))


def live_dispute(m, p0):
    """Спорт — любой спор. Остальное (политика, погода, «до 31 декабря») — только пока исход не ясен по цене:
    в ночь на 01.01.2027 пришло 14 споров разом, и почти все стоили меньше 5¢."""
    return bool(m.get("gameStartTime")) or 0.05 <= p0 <= 0.95


def early_disputes(known, get_=None):
    """Споры на рынках без матча, у которых дедлайн ещё впереди: обычная выборка берёт только то, что кончилось.

    Четвёртый роман Дженсена Хуанга оспорили 31.12 утром по 0.68, а сигнал пришёл после дедлайна по 0.997.
    Возвращает события с одним спорным рынком в каждом."""
    get_ = get_ or get
    out = []
    for m in get_("/markets", {"closed": "false", "limit": 500, "uma_resolution_status": "disputed"}) or []:
        p0 = market_state(m)[0]
        if str(m.get("id")) in known or m.get("gameStartTime") or p0 is None or not live_dispute(m, p0) \
                or m.get("acceptingOrders") is False or not m.get("events"):
            continue
        full = get_("/events", {"slug": m["events"][0].get("slug")}) or m["events"]  # в рынке событие без тегов
        out.append(dict(full[0], markets=[m]))
    return out


def analyze_event(e, a, now, state=None):
    out = []
    markets = e.get("markets") or []
    sc = parse_score(e)
    teams = team_names(e) if sc else None
    if sc and score_contradicted(e, sc, teams):
        sc = teams = None  # счёт не совпадает с рынками (напр. включает доп. время) — не доверяем
    finished = parse_time(e.get("finishedTimestamp"))
    end = parse_time(e.get("endDate"))
    ended_at = finished or (end if (end and end < now) else None)
    hours_since = (now - ended_at).total_seconds() / 3600 if ended_at else None
    if e.get("ended") and hours_since is None:
        hours_since = 0
    contested_seen = {}

    for m in markets:
        outcomes = jl(m.get("outcomes"), [])
        p0, closed = market_state(m)
        if p0 is None or len(outcomes) != 2:
            continue
        liq = fnum(m.get("liquidity")) or 0
        exp = expected_outcome(m, e, sc, teams)
        exp_name = (outcomes[exp] if exp in (0, 1) else "50-50") if exp is not None else None

        if closed:
            if exp is not None and a.closed:
                got = 0.5 if 0.4 < p0 < 0.6 else (0 if p0 >= 0.99 else 1 if p0 <= 0.01 else None)
                if got is not None and got != exp:
                    got_name = "50-50" if got == 0.5 else outcomes[got]
                    out.append(finding("WRONG_RESOLVED", e, m,
                                       f"закрыт как {got_name}, по счёту {e.get('score')} должно быть {exp_name}"))
            continue

        # ---- открытые рынки
        # цена против счёта: у новых рынков предложенный исход виден только в блокчейне
        if exp in (0, 1) and (p0 if exp == 0 else 1 - p0) < 0.5 and m.get("_oracle") is None:
            OR.apply(m, state)
        status = m.get("umaResolutionStatus")
        disputes = dispute_count(m)
        if exp in (0, 1):
            want = p0 if exp == 0 else 1 - p0
            vol24 = fnum(m.get("volume24hr")) or 0
            # Рынок уже в споре, и деньги уверенно стоят против нашего счёта: скорее всего, официальный
            # счёт исправили, а event.score у Polymarket устарел (Southern–Oregon: 85-100 → 84-100).
            # Такие сигналы всё равно шлём (их полезно разбирать), но с предупреждением.
            correction = (status in ("proposed", "disputed") or disputes >= 1) \
                and want <= a.correction_price and vol24 >= a.correction_vol24
            warn = (f"⚠️ возможна поправка счёта: рынок в споре и уверенно против "
                    f"(объём ${vol24:,.0f} за 24ч) — сверь официальный протокол. ") if correction else ""
            # У новых рынков из блокчейна известно, что именно предложили. Если это верный исход, то цена
            # просто не успела обновиться после матча (Pistons–Blazers: 5 ложных сигналов через 15 с после конца).
            cur = (m.get("_oracle") or {}).get("current") or {}
            right = cur.get("price") is not None and OR.outcome(cur["price"], cur.get("names") or {}) == exp_name
            if status in ("proposed", "disputed") and want < 0.5 and not right:
                out.append(finding("WRONG_PROPOSAL", e, m,
                                   f"{warn}статус {status}, цена против счёта: по {e.get('score')} должно быть "
                                   f"{exp_name}, рынок даёт {exp_name} {want:.3f}", edge=round(1 - want, 3),
                                   suspect_correction=correction))
            ask = ask_for(m, exp)
            if ask is not None and ask <= a.max_ask and m.get("acceptingOrders") is not False \
                    and (hours_since or 0) >= a.min_hours_cheap:
                # снимок Gamma может отставать: проверяем живую книгу и сколько реально можно купить
                levels = book_asks(m, exp, a.max_ask)
                if levels:
                    shares = sum(q for _, q in levels)
                    cost = sum(p * q for p, q in levels)
                    profit = shares - cost
                    if profit >= a.min_profit:
                        lo, hi = levels[0][0], levels[-1][0]
                        rng = f"{lo:.3f}" if lo == hi else f"{lo:.3f}–{hi:.3f}"
                        out.append(finding(
                            "CHEAP_WINNER", e, m,
                            f"{warn}по счёту {e.get('score')} выигрывает {exp_name}; в книге {shares:,.0f} шт по {rng} "
                            f"(${cost:,.0f} → прибыль ~${profit:,.0f})",
                            edge=round(1 - lo, 3), ask=lo, profit=round(profit, 2), pick=exp,
                            suspect_correction=correction))
        if disputes >= 1 and status != "resolved":
            if live_dispute(m, p0):
                out.append(finding("DISPUTED", e, m,
                                   f"{disputes} диспут(ов), статус {status}, цена {outcomes[0]} {p0:.3f}"
                                   + (f"; по счёту {exp_name}" if exp_name else "")))
        elif (hours_since is not None and hours_since >= a.stale_hours and 0.1 <= p0 <= 0.9
              and abs(p0 - 0.5) > 0.02  # ровно ~0.50 = обычно ждёт 50-50 (перенос/отмена)
              and liq >= a.min_liq and (fnum(m.get("spread")) or 1) <= 0.1 and exp is None
              and (fnum(m.get("volume24hr")) or 0) >= a.min_vol24
              and not contested_seen.get(e.get("id"))):
            contested_seen[e.get("id")] = True  # одна находка на событие, иначе 30 линий одного матча
            out.append(finding("CONTESTED", e, m,
                               f"кончилось {hours_since:.0f}ч назад, не закрыт, цена {outcomes[0]} {p0:.3f}, "
                               f"статус {status or '-'}"))

    mismatch = score_mismatch(e, now)
    if mismatch:
        open_ms = [m for m in markets if not m.get("closed") and fnum((jl(m.get("outcomePrices"), []) or [None])[0])
                   is not None]
        # интересно, только пока есть открытые рынки с неуверенной ценой
        unsure = [m for m in open_ms if 0.03 < fnum(jl(m.get("outcomePrices"))[0]) < 0.97]
        if unsure:
            m0 = max(unsure, key=lambda m: fnum(m.get("liquidity")) or 0)
            out.append(finding("SCORE_MISMATCH", e, m0,
                               f"{mismatch}; открытых рынков с ценой 3–97¢: {len(unsure)} "
                               f"(напр. «{m0.get('question')}» {fnum(jl(m0.get('outcomePrices'))[0]):.2f}) — "
                               f"проверь матч и правила, возможен спорный резолв"))

    hanging = last_open(e, now, state=state)
    if hanging:
        hang, hours, top = hanging
        m0 = max(hang, key=lambda m: fnum(m.get("volumeNum") or m.get("volume")) or 0)
        out.append(finding("LAST_OPEN", e, m0, last_open_msg(e, m0, hang, hours, top)))

    for lo_m, hi_m, lo_line, hi_line in ladder_violations(e):
        is_open = not (lo_m.get("closed") and hi_m.get("closed"))
        if not is_open and not a.closed:
            continue
        out.append(finding("LADDER", e, hi_m,
                           f"линия {lo_line:g} = меньше, а линия {hi_line:g} = больше: "
                           f"«{lo_m.get('question')}» vs «{hi_m.get('question')}»"
                           + ("" if is_open else " (оба закрыты)"),
                           pair=[lo_m.get("id"), hi_m.get("id")], open=is_open))
    return out


PRE_START_HOURS = 3  # за сколько часов до старта начинаем смотреть киберспортивные матчи
FORFEIT_GAP = 0.05  # итог отличался от цены до старта обычно на 0-4¢, поэтому меньший сдвиг ничего не значит


def price_before(m, cut):
    """(цена первого исхода, в скольких минутах за последний час до cut были сделки).

    Цена — средняя по сделкам за этот час; если их не было — последняя сделка за сутки. Нет сделок — (None, 0)."""
    o = jl(m.get("outcomes"), [])[0]
    ts = [(int(t["timestamp"]), float(t["price"]) if t.get("outcome") == o else 1 - float(t["price"]), float(t["size"]))
          for t in market_trades(m["conditionId"], cut - 86400, pages=20)]
    ts = sorted(t for t in ts if t[0] <= cut)
    if not ts:
        return None, 0
    hour = [t for t in ts if t[0] > cut - 3600]
    minutes, hour = len({t[0] // 60 for t in hour}), hour or ts[-1:]
    size = sum(q for *_, q in hour)
    return (sum(p * q for _, p, q in hour) / size if size else hour[-1][1]), minutes


def map_chance(series):
    """Шанс выиграть одну карту, при котором Bo3 выигрывают с вероятностью series."""
    lo, hi = 0.0, 1.0
    for _ in range(30):
        p = (lo + hi) / 2
        lo, hi = (p, hi) if p * p * (3 - 2 * p) < series else (lo, p)
    return p


def implied_prices(e, own):
    """{id рынка: цена первого исхода, какой она следует из соседних рынков}, только для Bo3.

    own: {id: (цена, минут со сделками)}. На 21 несыгранном матче 15-23.12.2026 карты, тоталы и форы закрывали ближе
    к этой оценке (медиана 1-2¢), чем к их собственным редким сделкам (2-8¢); победителя матча — наоборот."""
    if not re.search(r"\|Bo3$", e.get("score") or "") and "(BO3)" not in (e.get("title") or ""):
        return {}
    ms = [m for m in e.get("markets") or [] if len(jl(m.get("outcomes"), [])) == 2]
    ml = next((m for m in ms if m.get("sportsMarketType") == "moneyline"), None)
    if not ml:
        return {}
    a = jl(ml.get("outcomes"))[0]
    price = lambda m: own.get(str(m.get("id")), (None, 0))[0]
    first = lambda m, p: p if jl(m.get("outcomes"))[0] == a else 1 - p
    maps = [first(m, price(m)) for m in ms if m.get("sportsMarketType") == "child_moneyline" and price(m) is not None]
    by_maps = sum(maps) / len(maps) if maps else None
    by_match = map_chance(price(ml)) if price(ml) is not None else None
    p = by_maps if by_maps is not None else by_match
    out = {}
    for m in ms:
        t, q = m.get("sportsMarketType"), m.get("question") or ""
        x = None
        if t == "moneyline" and by_maps is not None:
            x = by_maps ** 2 * (3 - 2 * by_maps)
        elif t == "child_moneyline" and by_match is not None:
            x = first(m, by_match)
        elif t == "totals" and p is not None and "2.5" in q and jl(m.get("outcomes"))[0].lower() == "over":
            x = 2 * p * (1 - p)
        elif t == "map_handicap" and p is not None and "(-1.5)" in q.split(" vs ")[0]:
            x = first(m, p) ** 2
        if x is not None:
            out[str(m.get("id"))] = x
    return out


def add_unplayed(e, match, findings, min_profit=100):
    """Матч целиком ушёл форфейтом. Итог известен из правил (последняя цена или 50-50), поэтому сигнал нужен,
    только если на исходах дешевле него хотя бы на FORFEIT_GAP можно взять от min_profit $ по всем рынкам матча.
    LAST_OPEN по таким рынкам убираем."""
    cuts = [t for t in (parse_time(e.get("startTime")), parse_time(match.get("modified_at"))) if t]
    seen, hits, own = set(), [], {}
    todo = [m for m in e.get("markets") or [] if PS.unplayed_rule(m) and len(jl(m.get("outcomes"), [])) == 2]
    for m in todo:
        p0 = market_state(m)[0]
        if m.get("closed"):  # уже закрыт: его итог — лучшая подсказка для соседей
            if p0 is not None and 0.01 < p0 < 0.99:
                own[str(m.get("id"))] = (p0, 60)
            continue
        try:
            own[str(m.get("id"))] = price_before(m, min(cuts).timestamp())
        except Exception as ex:  # noqa: BLE001 — без цены не судим, LAST_OPEN остаётся
            print(f"цена до старта: {str(ex)[:100]}", file=sys.stderr)
    implied = implied_prices(e, own)
    for m in todo:
        mid, rule = str(m.get("id")), PS.unplayed_rule(m)
        if m.get("closed") or mid not in own:
            continue
        price, minutes = own[mid]
        # своим сделкам верим, если их подтверждают соседи или они шли хотя бы в трёх разных минутах
        refs = [x for x in (price, implied.get(mid)) if x is not None]
        if rule == "50-50":
            refs = [0.5]
        elif not refs:
            continue
        books = [book_asks(m, i, 1) for i in (0, 1)]
        if None in books:
            continue
        seen.add(mid)
        if rule == "fair" and implied.get(mid) is None and minutes < 3:
            continue
        for i, fair in ((0, min(refs)), (1, 1 - max(refs))):  # из двух оценок берём худшую для покупателя
            asks = [(p, q) for p, q in books[i] if p <= fair - FORFEIT_GAP + 1e-9]
            if asks:
                hits.append((sum((fair - p) * q for p, q in asks), m, rule, i, fair, asks, price, implied.get(mid)))
    findings[:] = [f for f in findings if not (f["kind"] == "LAST_OPEN" and str(f.get("market_id")) in seen)]
    total = sum(h[0] for h in hits)
    if not hits or total < min_profit:
        return
    hits.sort(key=lambda h: -h[0])
    lines = []
    for gain, m, rule, i, fair, asks, price, near in hits:
        outs = jl(m.get("outcomes"))
        both = lambda x: f"{outs[0]} {x:.2f} / {outs[1]} {1 - x:.2f}"
        base = "итог 50-50" if rule == "50-50" else "до старта " + ", ".join(
            f"{src} {both(x)}" for src, x in (("по сделкам", price), ("по соседним рынкам", near)) if x is not None)
        name = re.sub(r"^.* - (?=(Map|Game) )", "", m.get("question") or "")[:60]
        lines.append(f"{name}: {base}; {outs[i]} продают от {asks[0][0]:.3f}, до {fair - FORFEIT_GAP:.2f} в стакане "
                     f"{sum(q for _, q in asks):.0f} шт на ${sum(p * q for p, q in asks):.0f}, прибыль ~${gain:.0f}")
    _, m, rule, *_ = hits[0]
    # повторяем сигнал при каждом удвоении прибыли: первый слив часто не самый глубокий
    level = int(math.log2(total / min_profit)) if min_profit > 0 else 0
    findings.append(finding("FORFEIT", e, m, f"{PS.unplayed_why(match)}; {PS.UNPLAYED_TEXT[rule]}. "
                            f"Если так и закроют, прибыль ~${total:.0f}. " + ". ".join(lines),
                            event_id=e.get("id"), level=level))


def add_pandascore(events, findings, now, min_profit=100):
    """FORFEIT: PandaScore отметил форфейт карты, а рынки, которые от него зависят, ещё открыты.
    К остальным находкам по матчу дописываем, какие карты сыграны."""
    def started(e):
        s = parse_time(e.get("startTime"))
        return s and now - dt.timedelta(days=14) < s < now + dt.timedelta(hours=PRE_START_HOURS)
    evs = {str(e["gameId"]): e for e in events if e.get("gameId") and not e.get("closed") and PS.is_esports(e)
           and started(e) and any(not m.get("closed") for m in e.get("markets") or [])}
    data = PS.fetch(evs) if evs else {}
    by_title = {}
    for gid, match in data.items():
        e = evs[gid]
        if PS.unplayed(match) and any(PS.unplayed_rule(m) for m in e.get("markets") or [] if not m.get("closed")):
            guard("FORFEIT", add_unplayed, e, match, findings, min_profit)
            for f in findings:
                if f["event"] == e.get("title") and f["kind"] in PRECEDENT_KINDS:
                    m = next((m for m in e["markets"] if str(m.get("id")) == str(f.get("market_id"))), {})
                    if f["kind"] != "FORFEIT" and PS.market_hint(m, match):
                        f["msg"] = f["msg"].rstrip(" .") + f". PandaScore: {PS.unplayed_why(match)}; " + PS.market_hint(m, match)
                    # старые кейсы закрывались 50-50 по прежним правилам и здесь сбивают
                    f["skip_precedents"] = PS.unplayed_rule(m) == "fair"
            continue
        text = PS.describe(match)
        if text:
            by_title[e.get("title")] = text
        hits = []
        for m in e.get("markets") or []:
            p0 = market_state(m)[0]
            # цену не фильтруем: сразу после матча Under по yngods стоил 0.01, по ENCELADE 0.10, оба выиграли
            hint = None if m.get("closed") or p0 is None else PS.market_hint(m, match)
            # форфейт решающей карты правила засчитывают прямо: итог ясен, интересно, только если рынок с ним не согласен
            if hint and PS.counted_by_rules(m, match):
                over = [x.lower() for x in jl(m.get("outcomes"), [])] == ["over", "under"]
                if p0 >= 0.95 or (not over and p0 <= 0.05):
                    continue
            if hint:
                hits.append((m, p0, hint))
        # карта, которая уже стоит около 50-50, ничего не даёт
        hits = [h for h in hits if not (re.search(r"(Map|Game) \d+ Winner", h[0].get("question") or "")
                                        and abs(h[1] - 0.5) <= 0.03)]
        if not hits:
            continue
        m, p0, hint = max(hits, key=lambda h: fnum(h[0].get("volumeNum") or h[0].get("volume")) or 0)
        outs = jl(m.get("outcomes"), [])
        buy = [f"{outs[i]} {x:.3f}" for i in (0, 1) if (x := ask_for(m, i)) is not None and 0 < x < 1]
        findings[:] = [f for f in findings if not (f["kind"] == "SCORE_MISMATCH" and f["event"] == e.get("title"))]
        findings.append(finding("FORFEIT", e, m, f"{hint}. Цена {outs[0]} {p0:.3f}"
                                + (f"; купить: {', '.join(buy)}" if buy else "")
                                + (f"; ещё рынков под вопросом: {len(hits) - 1}" if len(hits) > 1 else ""),
                                # прецеденты 50-50 на карты — по старым правилам, новым они противоречат
                                skip_precedents=PS.counted_by_rules(m, match) or bool(
                                    re.search(r"(Map|Game) \d+ Winner", m.get("question") or "")
                                    and PS.unplayed_rule(m) == "fair")))
    for f in findings:
        if f["event"] in by_title and f["kind"] in ("FORFEIT", "SCORE_MISMATCH", "LAST_OPEN", "DISPUTED"):
            f["msg"] = f["msg"].rstrip(" .") + f". Карты (PandaScore): {by_title[f['event']]}"


# ---------------------------------------------------------------- wallet watch

def parse_watch(spec):
    """'0xabc' или 'имя=0xabc' -> (имя, адрес)."""
    name, _, addr = spec.rpartition("=")
    addr = addr.strip().lower()
    if not re.fullmatch(r"0x[0-9a-f]{40}", addr):
        raise argparse.ArgumentTypeError(f"--watch: нужен адрес 0x… (или имя=0x…), получено {spec!r}")
    return (name.strip() or addr[:8]), addr


def wallet_buys(addr, since_ts, pages=3):
    """Покупки кошелька новее since_ts (unix), новые первыми."""
    out, cursor = [], None
    for _ in range(pages):
        params = {"user": addr, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        d = get("/v2/activity", params, base=DATA_API)
        rows = d.get("data") if isinstance(d, dict) else d
        rows = rows or []
        done = False
        for r in rows:
            ts = int(r.get("timestamp") or 0)
            if ts < since_ts:
                done = True
                break
            if r.get("type") == "TRADE" and r.get("side") == "BUY":
                out.append(r)
        pg = d.get("pagination") if isinstance(d, dict) else None
        if done or not pg or not pg.get("has_more"):
            break
        cursor = pg.get("next_cursor")
    return out


def watch_wallets(a, now, state=None):
    """WALLET: отслеживаемый кошелёк покупает в рынке, где матч уже кончился или идёт резолв/спор.

    Обычные ставки до матча и докупку почти решённых исходов (цена > --watch-max-price) пропускаем,
    если не задан --watch-all.
    """
    out, events = [], {}
    since = int(now.timestamp() - a.watch_hours * 3600)
    for name, addr in a.watch or []:
        try:
            buys = wallet_buys(addr, since)
        except RuntimeError as ex:
            print(f"кошелёк {name}: {ex}", file=sys.stderr)
            continue
        groups = {}
        for r in buys:
            price = fnum(r.get("price"))
            if price is None or price > a.watch_max_price:
                continue
            g = groups.setdefault((r.get("condition_id"), r.get("outcome")), {
                "rows": [], "slug": r.get("event_slug"), "title": r.get("title")})
            g["rows"].append(r)
        for (cid, outcome), g in groups.items():
            slug = g["slug"]
            if slug not in events:
                try:
                    events[slug] = fetch_event_by_slug(slug) if slug else None
                except RuntimeError:
                    events[slug] = None
            e = events[slug]
            m = next((x for x in (e or {}).get("markets") or [] if x.get("conditionId") == cid), None)
            if not e or not m:
                continue
            OR.fill([{"markets": [m]}], state)
            status = m.get("umaResolutionStatus")
            finished = parse_time(e.get("finishedTimestamp"))
            ended = bool(e.get("ended")) or (finished is not None and finished <= now)
            hot = ended or status in ("proposed", "disputed") or dispute_count(m) >= 1
            if not hot and not a.watch_all:
                continue
            shares = sum(fnum(r.get("size")) or 0 for r in g["rows"])
            cost = sum(fnum(r.get("usdc_size")) or 0 for r in g["rows"])
            first = min(int(r["timestamp"]) for r in g["rows"])
            last = max(int(r["timestamp"]) for r in g["rows"])
            outcomes = jl(m.get("outcomes"), [])
            prices = jl(m.get("outcomePrices"), [])
            cur = fnum(prices[outcomes.index(outcome)]) if outcome in outcomes and len(prices) == len(outcomes) else None
            avg = cost / shares if shares else 0
            hhmm = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%d.%m %H:%M")
            when = hhmm(first) if first == last else f"{hhmm(first)}–{hhmm(last)[-5:]}"
            ctx = []
            if ended:
                ctx.append("матч закончился")
            if status:
                ctx.append(f"статус {status}")
            if dispute_count(m):
                ctx.append(f"диспутов {dispute_count(m)}")
            if e.get("score"):
                ctx.append(f"счёт {e.get('score')}")
            msg = (f"{name} купил {outcome}: {shares:,.0f} шт по ср. {avg:.3f} (${cost:,.0f}), {when} UTC; "
                   f"сейчас {cur:.3f}" if cur is not None else
                   f"{name} купил {outcome}: {shares:,.0f} шт по ср. {avg:.3f} (${cost:,.0f}), {when} UTC")
            if ctx:
                msg += "; " + ", ".join(ctx)
            out.append(finding("WALLET", e, m, msg, pair=[name, outcome], wallet=addr,
                               shares=round(shares, 2), cost=round(cost, 2)))
    return out


# ---------------------------------------------------------------- discovery

def market_trades(cid, since_ts, pages=3):
    """Сделки рынка новее since_ts, новые первыми."""
    out, cursor = [], None
    for _ in range(pages):
        params = {"conditionId": cid, "limit": 100}
        if cursor:
            params["cursor"] = cursor
        d = get("/v2/trades", params, base=DATA_API)
        rows = (d.get("data") if isinstance(d, dict) else d) or []
        stop = False
        for r in rows:
            if int(r.get("timestamp") or 0) <= since_ts:
                stop = True
                break
            out.append(r)
        pg = d.get("pagination") if isinstance(d, dict) else None
        if stop or not pg or not pg.get("has_more"):
            break
        cursor = pg.get("next_cursor")
    return out


DISCOVER_V = 2  # формат накопленных данных; старые попадания включали ставки по ходу матча и не видели проигрышей


def event_over(e, m):
    """Когда событие кончилось. У матчей endDate часто равен старту, поэтому без finishedTimestamp ждём 6 часов."""
    fin = parse_time(e.get("finishedTimestamp"))
    if fin:
        return fin
    end = parse_time(m.get("endDate")) or parse_time(e.get("endDate"))
    if end and (e.get("sport") or m.get("sportsMarketType")):
        end = max(end, (parse_time(e.get("startTime")) or end) + dt.timedelta(hours=6))
    return end


def add_trade(buys, t, max_price, min_profit):
    """Учесть сделку кошелька: покупки не дороже max_price, продажи — в пределах купленного."""
    price, size = fnum(t.get("price")), fnum(t.get("size")) or 0
    w = (t.get("proxy_wallet") or t.get("proxyWallet") or "").lower()
    if not w or price is None or size <= 0:
        return
    key = f"{w}|{t.get('outcome')}"
    b = buys.get(key)
    if t.get("side") == "SELL":
        if b:
            sold = min(size, b["shares"])
            b["shares"] -= sold
            b["net"] -= sold * price
        return
    if price > max_price or size * (1 - price) < min_profit:
        return
    if not b:
        b = buys[key] = {"name": t.get("name") or t.get("pseudonym") or w[:8], "shares": 0, "net": 0, "cost": 0}
    b["shares"] += size
    b["net"] += size * price  # потрачено минус выручено с продаж
    b["cost"] += size * price


def settle(buys, payout):
    """{кошелёк: {name, cost, profit}} — чистый итог по всем исходам рынка."""
    res = {}
    for key, b in buys.items():
        w, outcome = key.split("|", 1)
        r = res.setdefault(w, {"name": b["name"], "cost": 0, "profit": 0, "main": (0, "")})
        r["cost"] += b["cost"]
        r["profit"] += b["shares"] * payout.get(outcome, 0) - b["net"]
        r["main"] = max(r["main"], (b["cost"], outcome))
    return res


def hunter_stats(hits, big):
    """Итог кошелька по событиям (десять линий одного матча — одно событие)."""
    ev = {}
    for h in hits:
        ev[h["slug"]] = ev.get(h["slug"], 0) + h["profit"]
    return {"big": sum(v >= big for v in ev.values()), "won": sum(v > 0 for v in ev.values()),
            "total": len(ev), "profit": sum(ev.values())}


def discover(a, state, events, now):
    """HUNTER: ищем кошельки, которые зарабатывают на резолвах.

    1. Для «горячих» открытых рынков (резолв предложен/в споре, был диспут, либо событие кончилось
       больше --discover-after-hours назад, а рынок не закрыт) записываем сделки после конца события:
       покупки по цене <= --discover-max-price и продажи купленного.
    2. Когда рынок закрывается, считаем чистый итог каждого кошелька, и выигрыши, и проигрыши.
    3. Находка — от --discover-min-hits событий с прибылью от --discover-min-hit-profit ($), при этом в плюсе
       не меньше --discover-min-winrate событий и общий итог положительный.
    """
    disc = state.setdefault("discover", {})
    if disc.get("v") != DISCOVER_V:
        disc.clear()
        disc["v"] = DISCOVER_V
    obs, wallets = disc.setdefault("obs", {}), disc.setdefault("wallets", {})
    now_ts = int(now.timestamp())
    watched = {addr.lower() for _, addr in (a.watch or [])}
    if now_ts - disc.get("ran", 0) < a.discover_every * 60:
        return []
    disc["ran"] = now_ts

    # 1. наблюдаем горячие рынки
    todo = []
    for e in events:
        for m in e.get("markets") or []:
            if m.get("closed") or len(jl(m.get("outcomes"), [])) != 2:
                continue
            status = m.get("umaResolutionStatus")
            end = event_over(e, m)
            if not end or end > now:
                continue
            hot = status in ("proposed", "disputed") or dispute_count(m) >= 1 \
                or (now - end).total_seconds() >= a.discover_after_hours * 3600
            if not hot or (fnum(m.get("volume")) or 0) < a.discover_min_volume:
                continue
            o = obs.setdefault(m.get("conditionId"), {
                "id": m.get("id"), "q": m.get("question"), "slug": e.get("slug"),
                "last": int(end.timestamp()), "seen": now_ts, "buys": {}})
            o["seen"] = now_ts
            todo.append(dict(o, cid=m.get("conditionId")))

    def fetch(o):
        try:
            return o["cid"], market_trades(o["cid"], o["last"], pages=10)
        except RuntimeError:
            return o["cid"], []

    def fetch_market(o):
        try:
            return get(f"/markets/{o['id']}")
        except RuntimeError:
            return None

    with ThreadPoolExecutor(8) as ex:
        for cid, trades in ex.map(fetch, todo):
            o = obs[cid]
            for t in sorted(trades, key=lambda t: int(t.get("timestamp") or 0)):
                o["last"] = max(o["last"], int(t.get("timestamp") or 0))
                add_trade(o["buys"], t, a.discover_max_price, a.discover_min_profit)

    # 2. пропали из открытых (не видели 10+ минут) — проверяем, не закрылись ли
    gone = [cid for cid, o in obs.items() if now_ts - o["seen"] >= 600]
    with ThreadPoolExecutor(8) as ex:
        markets = list(ex.map(fetch_market, [obs[cid] for cid in gone]))
        ready = [(cid, m) for cid, m in zip(gone, markets) if m and m.get("closed")]
        # сделки между последним проходом и закрытием
        tails = list(ex.map(fetch, [dict(obs[cid], cid=cid) for cid, _ in ready]))
    for (cid, m), (_, tail) in zip(ready, tails):
        o = obs.pop(cid)
        for t in sorted(tail, key=lambda t: int(t.get("timestamp") or 0)):
            add_trade(o["buys"], t, a.discover_max_price, a.discover_min_profit)
        prices = [fnum(x) for x in jl(m.get("outcomePrices"), [])]
        outcomes = jl(m.get("outcomes"), [])
        if len(prices) != 2 or len(outcomes) != 2 or None in prices or abs(sum(prices) - 1) > 0.02:
            continue
        for w, r in settle(o["buys"], dict(zip(outcomes, prices))).items():
            if abs(r["profit"]) < a.discover_min_profit:
                continue
            rec = wallets.setdefault(w, {"name": r["name"], "hits": []})
            rec["name"] = r["name"]
            rec["hits"].append({"cid": cid, "q": o["q"], "slug": o["slug"], "outcome": r["main"][1],
                                "cost": round(r["cost"], 2), "profit": round(r["profit"], 2), "ts": now_ts})
    for cid in gone:
        if cid in obs and now_ts - obs[cid]["seen"] > 14 * 86400:
            del obs[cid]

    # 3. находки
    out = []
    for w, rec in wallets.items():
        rec["hits"] = [h for h in rec["hits"] if now_ts - h["ts"] < 60 * 86400]
        st = hunter_stats(rec["hits"], a.discover_min_hit_profit)
        if w in watched or st["big"] < a.discover_min_hits or st["profit"] <= 0 \
                or st["won"] < a.discover_min_winrate * st["total"]:
            continue
        top = sorted(rec["hits"], key=lambda h: -abs(h["profit"]))[:3]
        lines = "; ".join(f"{h['q']} → {h['outcome']} ({h['profit']:+,.0f}$)" for h in top)
        out.append({"kind": "HUNTER", "event": f"{rec['name']} · {w}",
                    "market": f"новый охотник за резолвами: {rec['name']}",
                    "market_id": w, "url": f"https://polymarket.com/profile/{w}", "price": None,
                    "liquidity": None, "disputes": 0, "status": None, "score": None, "edge": None,
                    "pair": ["v2", st["big"]], "wallet": w, "stats": st,
                    "msg": f"в плюсе {st['won']} из {st['total']} событий, чистый итог ${st['profit']:,.0f}, "
                           f"от ${a.discover_min_hit_profit:,.0f}: {st['big']}. Крупнейшие: {lines}. "
                           f"В слежку: --watch {rec['name']}={w}"})
    disc["wallets"] = {w: r for w, r in wallets.items() if r["hits"]}
    return out


def dedupe(findings):
    seen, out = set(), []
    for f in findings:
        k = (f["kind"], f["market_id"], tuple(f.get("pair") or ()))
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out


ORACLE_KINDS = ("DISPUTED", "WRONG_PROPOSAL", "FORFEIT", "SCORE_MISMATCH", "LAST_OPEN", "CHEAP_WINNER")


def add_oracle(events, findings, state, limit=40, disputers=None):
    """Дописать в сигналы, какой исход предложен и что уже оспорили."""
    by_id = {str(m.get("id")): m for e in events for m in e.get("markets") or []}
    todo = [(f, by_id[str(f["market_id"])]) for f in findings
            if f["kind"] in ORACLE_KINDS and str(f.get("market_id")) in by_id][:limit]
    ms = list({str(m["id"]): m for _, m in todo}.values())
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(lambda m: OR.apply(m, state), ms))
    for f, m in todo:
        lines = OR.history(m)
        if disputers and lines:
            lines += DR.lines(m["_oracle"], disputers)
        if lines:
            f["msg"] = f["msg"].rstrip(" .") + ". Оракул: " + "; ".join(lines)


def update_disputers(a, chain):
    """Дописать базу спорщиков и вернуть статистику по кошелькам. Сбой здесь не должен мешать сигналам."""
    if not a.disputers:
        return None
    try:
        base = DR.load(a.disputers)
    except Exception as ex:  # noqa: BLE001 — битый файл не перезаписываем
        print(f"база спорщиков не читается: {str(ex)[:120]}", file=sys.stderr)
        return None
    try:
        if DR.sync(base, (chain.get("oracle") or {}).get("disputes") or {}, get,
                   chain.setdefault("disputers_checked", {})) and not a.dry_run:
            DR.save(a.disputers, base)
    except Exception as ex:  # noqa: BLE001
        print(f"база спорщиков: {str(ex)[:120]}", file=sys.stderr)
    return DR.stats(base)


step_errors = {}  # шаг → последняя ошибка этого прохода


def guard(name, fn, *args, default=None, **kw):
    """Выполнить шаг так, чтобы один неудачный рынок не оставил без сигналов весь проход.
    Об ошибке напишет health_check, подробности — в журнале."""
    try:
        return fn(*args, **kw)
    except Exception as ex:  # noqa: BLE001
        traceback.print_exc()
        step_errors[name] = f"{type(ex).__name__}: {re.sub(r'https?://[^ ]+', '(адрес)', str(ex))[:150]}"
        return default


def scan(a, state=None):
    now = dt.datetime.now(dt.timezone.utc)
    events = []
    if a.slug:
        for s in a.slug:
            e = fetch_event_by_slug(s)
            if e:
                events.append(e)
            else:
                print(f"событие {s} не найдено", file=sys.stderr)
    else:
        since = now - dt.timedelta(days=a.days)
        jobs = [(False, since, now, None, "end_date"), (False, since, now, None, "start_time"),
                # форфейт иногда объявляют до старта
                (False, now, now + dt.timedelta(hours=PRE_START_HOURS), 64, "start_time")]
        if a.closed:
            jobs += [(True, now - dt.timedelta(hours=a.closed_hours), now, 1, "end_date"),
                     (True, now - dt.timedelta(hours=24), now, 1, "start_time")]
        with ThreadPoolExecutor(len(jobs)) as ex:
            for part in ex.map(lambda j: fetch_events(j[0], j[1], j[2], tag_id=j[3], by=j[4]), jobs):
                events += part
        events = list({str(e.get("id")): e for e in events}.values())
        known = {str(m.get("id")) for e in events for m in e.get("markets") or []}
        events += guard("ранние споры", early_disputes, known, default=[])
    if state is not None:
        mark_ended(events, state, now)
    chain = state if state is not None else {}  # разовый запуск: диспуты за неделю, без сохранения
    if any(OR.supported(m) for e in events for m in e.get("markets") or []):
        OR.update(chain)
        OR.fill(events, chain)
    findings = []
    for e in events:
        findings += guard("разбор рынков", analyze_event, e, a, now, chain, default=[])
    guard("PandaScore", add_pandascore, events, findings, now, a.forfeit_min_profit)
    if a.watch:
        findings += guard("кошельки", watch_wallets, a, now, chain, default=[])
    findings = dedupe(findings)
    guard("оракул", add_oracle, events, findings, chain, disputers=update_disputers(a, chain))
    if a.kinds:
        findings = [f for f in findings if f["kind"] in a.kinds]
    findings.sort(key=lambda f: (PRIORITY[f["kind"]], -(f.get("edge") or 0), -(f.get("liquidity") or 0)))
    return events, findings


# ---------------------------------------------------------------- output

def print_findings(findings, n_events):
    print(f"проверено событий: {n_events}, находок: {len(findings)}\n")
    cur = None
    for f in findings:
        if f["kind"] != cur:
            cur = f["kind"]
            print(f"== {cur} ==")
        liq = f"liq ${f['liquidity']:,.0f}" if f.get("liquidity") else ""
        print(f"- {f['market']}  [{f['event']}]  {liq}")
        print(f"    {f['msg']}")
        print(f"    {f['url']}")
    if not findings:
        print("ничего не найдено")


def html_escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_alert(f):
    edge = f" · эдж {f['edge'] * 100:.1f}¢" if f.get("edge") else ""
    return (f"<b>{f['kind']}</b>{edge}\n{html_escape(f['market'])}\n<i>{html_escape(f['event'])}</i>\n"
            f"{html_escape(f['msg'])}\n{f['url']}")


def telegram_send(text, tries=3):
    """Отправить сообщение; True, если ушло. Ошибку не поднимаем: одно сообщение не должно ронять проход."""
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    data = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if len(text) > 4000:  # предел Telegram — 4096; обрезанная разметка невалидна, шлём без неё
        data["text"] = html.unescape(re.sub(r"</?(?:b|i|a|code|pre)\b[^>]*>", "", text))[:4000] + "…"
        del data["parse_mode"]
    err = None
    for i in range(tries):
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=urllib.parse.urlencode(data).encode())
        wait = 2 * (i + 1)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
            return True
        except urllib.error.HTTPError as ex:
            err = f"HTTP {ex.code}"
            try:
                ans = json.loads(ex.read())
            except Exception:  # noqa: BLE001
                ans = {}
            err += f" {ans.get('description', '')}"
            if ex.code == 400 and "parse_mode" in data:
                data["text"] = html.unescape(re.sub(r"</?(?:b|i|a|code|pre)\b[^>]*>", "", text))[:4000]
                del data["parse_mode"]
                continue
            if ex.code == 429:
                wait = min(60, (ans.get("parameters") or {}).get("retry_after", wait) + 1)
            elif ex.code < 500:
                break
        except Exception as ex:  # noqa: BLE001
            err = type(ex).__name__  # без текста: в нём может быть адрес с токеном
        if i < tries - 1:
            time.sleep(wait)
    print(f"Telegram: сообщение не ушло: {err}", file=sys.stderr)
    return False


def load_state(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"alerted": {}}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, path)


def alert_key(f):
    # DISPUTED: новое уведомление при каждом новом диспуте
    if f.get("level") is not None:  # форфейт всего матча: один сигнал на событие и на каждое удвоение прибыли
        return f"{f['kind']}:e{f['event_id']}:L{f['level']}"
    extra = f"#{f['disputes']}" if f["kind"] == "DISPUTED" else ""
    return f"{f['kind']}:{f['market_id']}:{','.join(map(str, f.get('pair') or []))}{extra}"


KIND_TAGS = {"SCORE_MISMATCH": ["series_score_mismatch"], "FORFEIT": ["forfeit"],
             "LAST_OPEN": ["last_open_market"]}


def send_dossier(f, a, ctx):
    """Досье на рынок находки — отдельным сообщением; копия в карточку прецедента."""
    e_m = ctx.get(str(f.get("market_id")))
    if not e_m:
        return
    try:
        import dossier as DS
        e, m = e_m
        parts = DS.build(e, m, extra_tags=KIND_TAGS.get(f["kind"], ()))
        text = DS.render(e, m, parts, html=True)
    except Exception as ex:
        print(f"досье не собралось: {ex}", file=sys.stderr)
        return
    if a.dry_run or not a.telegram:
        print(text + "\n")
    else:
        telegram_send(text)
        time.sleep(0.5)
    if a.precedents and not a.dry_run:
        try:
            import precedents as PR
            PR.add_dossier(a.precedents, str(m.get("id")), DS.render(e, m, parts))
        except Exception as ex:
            print(f"досье не записалось в базу: {ex}", file=sys.stderr)


def mark_alerted(alerted, f, now):
    alerted[alert_key(f)] = now
    for lv in range(f.get("level") or 0):  # прибыль упала обратно — о меньшей уже не пишем
        alerted.setdefault(alert_key(dict(f, level=lv)), now)


def health_check(state, limit=10):
    """Предупредить, если источник не отвечает limit проходов подряд: без него часть сигналов молчит."""
    h = state.setdefault("health", {})
    for key, name, err, what in (("ps", "PandaScore", PS.last_error, "FORFEIT"),
                                 ("chain", "узел Polygon", OR.last_error, "диспуты новых рынков")):
        if err is None:
            if h.get(key + "_told") and telegram_send(f"сканер: {name} снова отвечает, снова вижу: {what}"):
                h[key + "_told"] = False
            h[key] = 0
            continue
        h[key] = h.get(key, 0) + 1
        if h[key] >= limit and not h.get(key + "_told"):
            h[key + "_told"] = telegram_send(f"сканер: {name} не отвечает {h[key]} проходов подряд, "
                                             f"пока не вижу: {what}. {html_escape(err)}")
    told = h.setdefault("steps", {})  # об одной и той же ошибке пишем раз в сутки
    for step, err in step_errors.items():
        k = f"{step}: {err}"
        if time.time() - told.get(k, 0) > 86400 and telegram_send(
                html_escape(f"сканер: ошибка в шаге «{step}», остальное работает. {err}")):
            told[k] = int(time.time())


def group_disputed(new):
    """Споры по многим линиям одного события (погода, тоталы НБА) — одним сообщением, а не десятью."""
    out, first = [], {}
    for f in new:
        if f["kind"] != "DISPUTED" or not f.get("event_id"):
            out.append(f)
            continue
        k = (f["event_id"], f["disputes"])
        if k in first:
            first[k].setdefault("also", []).append(f)
        else:
            first[k] = f
            out.append(f)
    for f in first.values():
        if f.get("also"):
            names = "; ".join((g["market"] or "")[:60] for g in f["also"][:5])
            f["msg"] += f". Ещё в споре рынков этого события: {len(f['also'])} ({names}{'…' if len(f['also']) > 5 else ''})"
    return out


def run_alerts(findings, a, state=None, ctx=None):
    state = state if state is not None else load_state(a.state)
    alerted = state.setdefault("alerted", {})
    now = int(time.time())
    if state.get("count_v") != 2:
        # раньше диспуты считались с дублями: номера сдвинулись, о рынках, про которые уже писали, не повторяем
        old = {k.split(":")[1] for k in alerted if k.startswith("DISPUTED:")}
        for f in findings:
            if f["kind"] == "DISPUTED" and str(f["market_id"]) in old:
                for k in [k for k in alerted if k.startswith(f"DISPUTED:{f['market_id']}:")]:
                    del alerted[k]  # иначе старый #2 заглушит настоящий второй диспут
                alerted[alert_key(f)] = now
        state["count_v"] = 2
    new = [f for f in findings if f["kind"] in a.alert_kinds and alert_key(f) not in alerted]
    new = group_disputed(new)
    # типы из --log-kinds не шлём, а молча дописываем в --log-file (JSONL) для разбора
    logged = [f for f in findings if f["kind"] in (a.log_kinds or []) and f["kind"] not in a.alert_kinds
              and alert_key(f) not in alerted]
    if logged and a.log_file and not a.dry_run:
        os.makedirs(os.path.dirname(a.log_file) or ".", exist_ok=True)
        with open(a.log_file, "a") as fh:
            for f in logged:
                fh.write(json.dumps(dict(f, logged_at=now), ensure_ascii=False) + "\n")
    for f in logged:
        alerted[alert_key(f)] = now
    dossiers = 0
    # не дошедшие в прошлый раз: CLOSED сканер находит только один раз, поэтому текст храним
    unsent = state.setdefault("unsent", {})
    if a.telegram and not a.dry_run:
        for k, (ts, msg) in list(unsent.items()):
            if now - ts > 86400 or telegram_send(msg):
                del unsent[k]
                alerted[k] = now
        new = [f for f in new if alert_key(f) not in unsent and alert_key(f) not in alerted]
        health_check(state)
    for f in new:
        msg = format_alert(f)
        if a.dry_run or not a.telegram:
            print(msg + "\n")
        elif telegram_send(msg):
            time.sleep(0.5)
        else:
            unsent[alert_key(f)] = [now, msg]
            for g in f.pop("also", []):
                mark_alerted(alerted, g, now)
            continue
        for g in [f] + f.pop("also", []):
            mark_alerted(alerted, g, now)
        if not a.dry_run:
            save_state(a.state, state)  # если проход оборвётся, отправленное не повторится
        # досье по этому рынку уже присылали (SCORE_MISMATCH → LAST_OPEN) — второй раз не надо
        dup = f["kind"] in ("LAST_OPEN", "SCORE_MISMATCH", "FORFEIT") and any(
            k.startswith(f"{kd}:{f['market_id']}:") for k in alerted for kd in a.dossier_kinds if kd != f["kind"])
        dup = dup or (f.get("level") is not None and any(
            k.startswith(f"FORFEIT:e{f['event_id']}:") and t < now for k, t in alerted.items()))
        if a.dossier and ctx and not dup and f["kind"] in a.dossier_kinds and dossiers < a.dossier_max:
            dossiers += 1
            send_dossier(f, a, ctx)
    # чистим старое (30 дней)
    state["alerted"] = {k: v for k, v in alerted.items() if now - v < 30 * 86400}
    if not a.dry_run:
        save_state(a.state, state)
    print(f"новых уведомлений: {len(new)}, в лог: {len(logged)}", file=sys.stderr)


PRECEDENT_KINDS = ("DISPUTED", "FORFEIT", "SCORE_MISMATCH", "LAST_OPEN", "WRONG_PROPOSAL", "CHEAP_WINNER", "CONTESTED", "WRONG_RESOLVED")


def attach_precedents(a, events, findings, state=None):
    """Записать проход в базу прецедентов и дописать в находки похожие прошлые кейсы."""
    try:
        import precedents as PR
    except ImportError:
        return
    flagged = {}
    for f in findings:
        if f["kind"] in PRECEDENT_KINDS and f.get("market_id"):
            flagged.setdefault(str(f["market_id"]), []).append(f["kind"])
    try:
        known = {str(m.get("id")) for e in events for m in e.get("markets") or []}
        closed = []
        n = PR.record(events + PR.disputed_events(get, known, a.precedents)
                      + OR.extra_events(get, state, known), get, a.precedents, flagged,
                      closed_out=closed)
        print(f"прецеденты: обновлено карточек {n}, закрылось {len(closed)}", file=sys.stderr)
        ours = PR.seed_ids()
        for c in closed:  # CLOSED: только рынки, о которых писали в Telegram, или ручной разбор
            # CONTESTED и WRONG_RESOLVED только копим в базе: иначе каждую ночь десятки «закрылась погода»
            if not set(c.get("scanner_flags") or []) & set(a.alert_kinds) and str(c["id"]) not in ours:
                continue
            findings.append({"kind": "CLOSED", "event": c.get("event") or "", "market": c.get("question") or "",
                             "market_id": c["id"], "url": c.get("url"), "price": None, "liquidity": None,
                             "disputes": c.get("max_disputes", 0), "status": "resolved", "score": None,
                             "edge": None, "msg": PR.closure_text(c)})
    except Exception as ex:  # база — не повод ронять алерты
        print(f"прецеденты: ошибка записи: {ex}", file=sys.stderr)
    by_id = {str(m.get("id")): (e, m) for e in events for m in e.get("markets") or []}
    for f in findings:
        if f["kind"] not in PRECEDENT_KINDS or str(f.get("market_id")) not in by_id or f.get("skip_precedents"):
            continue
        e, m = by_id[str(f["market_id"])]
        extra = KIND_TAGS.get(f["kind"], [])
        try:
            sim = PR.similar(m.get("question"), PR.category_of(e)[0], a.precedents,
                             exclude=m.get("id"), extra_tags=extra)
        except Exception:
            sim = []
        if sim:
            f["msg"] = f["msg"].rstrip(" .") + ". Прецеденты: " + "; ".join(PR.short(x) for x in sim) + "."


def main():
    ap = argparse.ArgumentParser(description="Сканер спорных рынков Polymarket")
    ap.add_argument("--days", type=float, default=7, help="открытые события с датой окончания за N дней (7)")
    ap.add_argument("--closed-hours", type=float, default=48,
                    help="закрытые спортивные события за N часов, для WRONG_RESOLVED/LADDER (48)")
    ap.add_argument("--no-closed", dest="closed", action="store_false", help="не проверять закрытые рынки")
    ap.add_argument("--kinds", type=lambda s: [x.strip().upper() for x in s.split(",") if x.strip()],
                    help="какие типы показывать, через запятую: " + ",".join(KINDS))
    ap.add_argument("--correction-price", type=float, default=0.05,
                    help="рынок в споре и цена нашего исхода <= этой — пометить сигнал «возможна поправка счёта» (0.05)")
    ap.add_argument("--correction-vol24", type=float, default=1000,
                    help="...и объём за 24ч не меньше этого, $ (1000)")
    ap.add_argument("--max-ask", type=float, default=0.97, help="CHEAP_WINNER: максимальная цена покупки (0.97)")
    ap.add_argument("--min-hours-cheap", type=float, default=0.25,
                    help="CHEAP_WINNER: сколько часов должно пройти после конца матча (0.25)")
    ap.add_argument("--min-profit", type=float, default=5,
                    help="CHEAP_WINNER: минимальная прибыль $, если выкупить всю книгу до --max-ask (5)")
    ap.add_argument("--forfeit-min-profit", type=float, default=100,
                    help="FORFEIT, когда весь матч ушёл форфейтом: минимальная прибыль $ по всем рынкам матча, если "
                         "закроют по цене до старта (100)")
    ap.add_argument("--stale-hours", type=float, default=6, help="CONTESTED: часов после окончания (6)")
    ap.add_argument("--min-liq", type=float, default=500, help="CONTESTED: минимальная ликвидность $ (500)")
    ap.add_argument("--min-vol24", type=float, default=100,
                    help="CONTESTED: минимальный объём торгов за 24ч $ (100); отсекает мёртвые рынки по 0.50")
    ap.add_argument("--watch", action="append", type=parse_watch, metavar="[ИМЯ=]0xАДРЕС",
                    help="следить за кошельком (proxy wallet профиля), можно несколько раз")
    ap.add_argument("--watch-hours", type=float, default=6, help="WALLET: покупки за последние N часов (6)")
    ap.add_argument("--watch-max-price", type=float, default=0.9,
                    help="WALLET: игнорировать покупки дороже (0.9): докупку почти решённых исходов")
    ap.add_argument("--watch-all", action="store_true",
                    help="WALLET: слать все покупки, а не только по закончившимся/спорным рынкам")
    ap.add_argument("--discover", action="store_true",
                    help="HUNTER: автопоиск охотников за резолвами (копит данные в --state)")
    ap.add_argument("--discover-max-price", type=float, default=0.85,
                    help="HUNTER: учитывать покупки не дороже (0.85)")
    ap.add_argument("--discover-min-profit", type=float, default=20,
                    help="HUNTER: и с возможной прибылью не меньше, $ (20)")
    ap.add_argument("--discover-min-hit-profit", type=float, default=1000,
                    help="HUNTER: удачным считается событие с чистой прибылью от $N (1000)")
    ap.add_argument("--discover-min-winrate", type=float, default=0.6,
                    help="HUNTER: в плюсе должна быть хотя бы такая доля событий (0.6)")
    ap.add_argument("--discover-min-hits", type=int, default=2,
                    help="HUNTER: сколько удачных событий нужно для сигнала (2)")
    ap.add_argument("--discover-every", type=float, default=30,
                    help="HUNTER: запускать автопоиск не чаще раза в N минут (30)")
    ap.add_argument("--discover-min-volume", type=float, default=200,
                    help="HUNTER: пропускать рынки с объёмом меньше, $ (200)")
    ap.add_argument("--discover-after-hours", type=float, default=1,
                    help="HUNTER: следить за рынком, если он не закрыт через N часов после конца события (1)")
    ap.add_argument("--slug", action="append", help="проверить только это событие (можно несколько раз)")
    ap.add_argument("--json", action="store_true", help="вывод в JSON")
    ap.add_argument("--telegram", action="store_true", help="слать новые находки в Telegram")
    ap.add_argument("--dry-run", action="store_true", help="показать, что ушло бы в Telegram, не отправляя")
    ap.add_argument("--alert-kinds", type=lambda s: [x.strip().upper() for x in s.split(",") if x.strip()],
                    default=["CLOSED", "WALLET", "HUNTER", "WRONG_PROPOSAL", "CHEAP_WINNER", "FORFEIT",
                             "SCORE_MISMATCH", "LAST_OPEN", "DISPUTED", "LADDER"],
                    help="типы для уведомлений (по умолч. все, кроме CONTESTED и WRONG_RESOLVED)")
    ap.add_argument("--paper", metavar="FILE", help="бумажный журнал покупок по CHEAP_WINNER (см. paper.py)")
    ap.add_argument("--disputers", metavar="FILE",
                    help="база спорщиков (см. disputers.py): пополнять и дописывать в сигналы, кто спорит")
    ap.add_argument("--precedents", metavar="DIR",
                    help="вести базу прецедентов спорных резолвов в DIR (см. precedents.py) и "
                         "дописывать в алерты похожие прошлые кейсы")
    ap.add_argument("--dossier", action="store_true",
                    help="к новым алертам --dossier-kinds слать досье (dossier.py): правила, соседние рынки, "
                         "крупные покупатели и их позиции, диспуты UMA и кто финансирует спорщика, прецеденты")
    ap.add_argument("--dossier-kinds", type=lambda s: [x.strip().upper() for x in s.split(",") if x.strip()],
                    default=["DISPUTED", "WRONG_PROPOSAL", "FORFEIT", "SCORE_MISMATCH", "LAST_OPEN"],
                    help="для каких типов собирать досье (DISPUTED,WRONG_PROPOSAL,FORFEIT,SCORE_MISMATCH,LAST_OPEN)")
    ap.add_argument("--dossier-max", type=int, default=5, help="не больше N досье за проход (5)")
    ap.add_argument("--log-kinds", type=lambda s: [x.strip().upper() for x in s.split(",") if x.strip()],
                    default=[], help="типы, которые не слать, а писать в --log-file, напр. WALLET,HUNTER")
    ap.add_argument("--log-file", help="JSONL-файл для --log-kinds")
    ap.add_argument("--state", default="disputes-state.json", help="файл с уже отправленными уведомлениями")
    a = ap.parse_args()
    for k in (a.kinds or []) + a.alert_kinds + a.log_kinds:
        if k not in KINDS:
            ap.error(f"неизвестный тип {k}; доступны: {', '.join(KINDS)}")
    if a.telegram and not a.dry_run and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        ap.error("для --telegram задай TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")

    # при разовом запуске без состояния ждать нечего: показываем всё сразу
    state = load_state(a.state) if a.discover or a.telegram or a.dry_run else None
    events, findings = scan(a, state if a.telegram or a.dry_run else None)
    if a.precedents:
        guard("прецеденты", attach_precedents, a, events, findings, state)
    if a.discover:
        hunters = guard("поиск кошельков", discover, a, state, events, dt.datetime.now(dt.timezone.utc), default=[])
        findings += [f for f in hunters if not a.kinds or f["kind"] in a.kinds]
        if not (a.telegram or a.dry_run):
            save_state(a.state, state)
    if a.telegram or a.dry_run:
        ctx = {str(m.get("id")): (e, m) for e in events for m in e.get("markets") or []}
        if a.paper:
            guard("бумажный журнал", paper.update, a.paper, findings, ctx, get, book_asks, a.max_ask, state, a.dry_run)
        run_alerts(findings, a, state, ctx)
        return
    if a.json:
        json.dump(findings, sys.stdout, ensure_ascii=False, indent=1)
        print()
    else:
        print_findings(findings, len(events))


if __name__ == "__main__":
    main()
