"""Данные PandaScore о картах киберспортивных матчей: что сыграно, а что отдано форфейтом.

Polymarket берёт id матча оттуда же (event.gameId == id матча в PandaScore), искать по названиям не нужно.
Токен — в переменной PANDASCORE_TOKEN; без него модуль молча ничего не делает.
"""
import json
import os
import re
import sys
import urllib.request

API = "https://api.pandascore.co"
UA = "polymarket-disputes-scanner/1.0"
# пункт правил вида «Maps won by forfeit, ... are counted towards the total»
COUNTED = re.compile(r"won by forfeit[^.]*\bcount", re.I)
# «If the match begins but is not completed, and one team wins due to forfeiture, … all remaining maps needed
# to decide the match … will count as won by that team» — матч закончился форфейтом
REMAINING = re.compile(r"remaining (?:games|maps) needed to decide the match[^.]*\bcount as won", re.I)
# «If the match is canceled or forfeited before it begins (…), this market will resolve to …»
UNPLAYED = re.compile(r"forfeited before it begins[^.]*?(last fair market price|50-50)", re.I)


last_error = None  # текст последней ошибки; None — последний запрос прошёл


def fetch(ids):
    """{id: матч} одним запросом на каждые 100 id (лимит бесплатного тарифа — 1000 запросов в час)."""
    token = os.environ.get("PANDASCORE_TOKEN")
    ids = sorted({int(i) for i in ids if str(i or "").isdigit()})
    global last_error
    out = {}
    if ids and token:
        last_error = None
    if not token:
        return out
    for i in range(0, len(ids), 100):
        url = f"{API}/matches?per_page=100&filter[id]=" + ",".join(map(str, ids[i:i + 100]))
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out.update({str(m["id"]): m for m in json.load(r)})
        except Exception as ex:  # noqa: BLE001 — без этих данных сканер работает дальше
            last_error = str(ex)[:100]
            print(f"PandaScore: {last_error}", file=sys.stderr)
            break
    return out


def is_esports(e):
    return "|Bo" in (e.get("score") or "") or any(t.get("slug") == "esports" for t in e.get("tags") or [])


def forfeits(match):
    """Номера карт, отданных форфейтом."""
    return [g["position"] for g in (match or {}).get("games") or [] if g.get("forfeit")]


def played(match):
    return [g["position"] for g in (match or {}).get("games") or []
            if g.get("status") == "finished" and not g.get("forfeit")]


def awarded(match):
    """Сколько карт есть в счёте серии, но среди сыгранных их нет (фора из верхней сетки, regain–Marsborne)."""
    games = [g for g in (match or {}).get("games") or [] if g.get("status") == "finished"]
    if not games or (match or {}).get("status") != "finished":
        return 0
    return max(0, sum(x.get("score") or 0 for x in match.get("results") or []) - len(games))


def unplayed(match):
    """Весь матч отдан форфейтом или отменён до первой карты (правила закрывают их одинаково)."""
    return bool((match or {}).get("forfeit") or (match or {}).get("status") == "canceled") and not played(match) and not any(
        g.get("status") == "running" for g in match.get("games") or [])


def unplayed_rule(m):
    """Чем закроют рынок несыгранного матча по его правилам: 'fair' (последняя цена), '50-50' или None."""
    a = UNPLAYED.search(re.sub(r"\s+", " ", m.get("description") or ""))
    return None if not a else "50-50" if a[1] == "50-50" else "fair"


def unplayed_why(match):
    return "весь матч ушёл форфейтом до начала" if match.get("forfeit") else "матч отменён до начала"


# история сен-дек 2026: матчи, целиком ушедшие форфейтом или отменённые
UNPLAYED_TEXT = {"fair": "по правилам закроют по последней справедливой цене (с 15.12 так закрыли 15 матчей из 15)",
                 "50-50": "по правилам закроют 50-50 (до 15.12 так закрыли 251 матч из 258)"}


def _t(sec):
    return "" if sec is None else f", {sec} сек" if sec < 60 else f", {sec // 60} мин"


def describe(match):
    """'карта 1 yngods (55 мин), карта 2 ФОРФЕЙТ → 1wing Lab (6 сек), …'"""
    if not match:
        return ""
    names = {(o.get("opponent") or {}).get("id"): (o.get("opponent") or {}).get("name")
             for o in match.get("opponents") or []}
    if match.get("status") == "canceled" and not match.get("forfeit"):
        return "матч отменён" + ("" if played(match) else ", карты не играли")
    if match.get("forfeit"):
        return "весь матч — форфейт, карты не играли" if not played(match) else "матч завершён форфейтом"
    bits = []
    for g in match.get("games") or []:
        if g.get("status") != "finished":
            continue
        win = names.get((g.get("winner") or {}).get("id")) or "?"
        bits.append(f"карта {g['position']} " + ("ФОРФЕЙТ → " if g.get("forfeit") else "") + win
                    + _t(g.get("length")))
    if awarded(match):
        bits.append(f"ещё {awarded(match)} в счёте серии без игры")
    return "; ".join(bits)


def rules_count_forfeits(text):
    """Есть ли в правилах пункт, что карты за форфейт засчитываются."""
    return bool(COUNTED.search(text or ""))


def ended_by_forfeit(match):
    """Сколько последних карт подряд отдано форфейтом, если на этом матч закончился (иначе 0)."""
    games = sorted((g for g in (match or {}).get("games") or [] if g.get("status") == "finished"),
                   key=lambda g: g["position"])
    if (match or {}).get("status") != "finished" or match.get("forfeit"):
        return 0
    n = 0
    while n < len(games) and games[-1 - n].get("forfeit"):
        n += 1
    return n


def counted_by_rules(m, match):
    """Матч закончился форфейтом решающей карты, и правила прямо засчитывают её победителю."""
    q = m.get("question") or ""
    if not ended_by_forfeit(match) or not REMAINING.search(re.sub(r"\s+", " ", m.get("description") or "")):
        return False
    line = re.search(r"^(?:Games|Maps) Total.*?(\d+\.5)", q)
    if not line:
        return bool(re.match(r"(?:Map|Game) Handicap", q)) and len(forfeits(match)) == ended_by_forfeit(match)
    x, sure = float(line[1]), len(played(match)) + ended_by_forfeit(match)
    return sure > x >= len(played(match))


def market_hint(m, match):
    """Что форфейт значит для рынка (None — рынка не касается). Опирается на историю сен-дек 2026."""
    if unplayed(match) and unplayed_rule(m):
        return UNPLAYED_TEXT[unplayed_rule(m)]
    ff, extra, q = forfeits(match), awarded(match), m.get("question") or ""
    if not ff and not extra:
        return None
    a = re.search(r"(?:Map|Game) (\d+) Winner", q)
    if a:
        if int(a[1]) not in ff:
            return None
        if unplayed_rule(m) == "fair":
            return (f"карту {a[1]} отдали форфейтом: если она не началась, по правилам рынок закроют по последней "
                    "справедливой цене (в декабре так закрыли 3 из 3), если началась — победой того, кому её отдали")
        return f"победитель карты {a[1]}, отданной форфейтом: в CS2 такие почти всегда закрывали 50-50 (51 из 53)"
    line = re.search(r"^(?:Games|Maps) Total.*?(\d+\.5)", q)
    handicap = re.match(r"(?:Map|Game) Handicap", q)
    if line:
        # карта, которая идёт прямо сейчас, войдёт в счёт при любом прочтении
        live = any(g.get("status") == "running" for g in match.get("games") or [])
        n_play, x = len(played(match)) + live, float(line[1])
        n_all = n_play + len(ff) + extra
        if (n_play > x) == (n_all > x):
            return None  # итог одинаковый в обоих прочтениях
        how = f"в счёте карт {n_all} (Over), сыграно {n_play} (Under)" + (", матч ещё идёт" if live else "")
    elif handicap:
        how = "в счёте серии есть несыгранные карты"
    else:
        return None
    if counted_by_rules(m, match):
        return ("матч закончился форфейтом решающей карты, и правила засчитывают её победителю матча"
                + (f" ({how}): с декабря такие тоталы закрывали Over, 3 из 3 "
                   "(Bebop–Tulpar, Inner Circle–EAC, Without–Marsborne)" if line else ""))
    if rules_count_forfeits(m.get("description")):
        return how + "; в правилах ЕСТЬ пункт «карты за форфейт засчитываются»" + (
            " — с ним закрывали Over" if line else "")
    return how + "; пункта о зачёте форфейтов в правилах НЕТ" + (
        " — после голосования UMA по regain (17.12) тоталы с форфейтом в середине матча закрыли Under "
        "(yngods, ENCELADE), до него бывал и Over (BoysBand); Kalshi такие закрывал Over" if line else "")
