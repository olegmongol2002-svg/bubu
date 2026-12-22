#!/usr/bin/env python3
"""Сканер залогов UMA: какие предложения исхода на Polymarket выгодно оспорить.

Когда рынок закрывают, кто-то вносит залог и предлагает исход. Пока идёт окно (15 минут – 2 часа), любой
может внести такой же залог и оспорить. Если голосование UMA решит, что предложение неверное ИЛИ
преждевременное, спорщик получает свой залог назад плюс половину чужого. Если предложение верное — теряет всё.

  залог $250 → вносишь $500 (с комиссией UMA $250), выигрыш +$125, безубыточность 80%
  залог $500 → вносишь $750, выигрыш +$250, безубыточность 75%
  залог $2500 → вносишь $2750, выигрыш +$1250, безубыточность 69%

Поэтому в Telegram идут только правила, которые на истории выигрывали заметно чаще (см. RULES).
Предложения читаются прямо из блокчейна Polygon: Gamma API их показывает не все и с задержкой.
Скрипт ничего не оспаривает и не подписывает, только присылает сигнал.

  python3 bond_scanner.py                       # один проход: что можно оспорить сейчас
  python3 bond_scanner.py --loop 340 --telegram # крутиться 340 минут и слать в Telegram
  python3 bond_scanner.py stats bonds.jsonl     # чем закончились прошлые сигналы

Нужен только Python 3.9+. Ключ POLYGON_RPC_KEY (Alchemy) не обязателен: без него работает публичный узел.
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

import polymarket_disputes as P

ORACLE = "0x2c0367a9db231ddebd88a94b4f6461a6e47c58b1"  # managed OptimisticOracleV2 на Polygon
PROPOSE = "0x6e51dd00371aabffa82cd401592f76ed51e98a9ea4b58751c70463a2c78b5ca1"
DISPUTE = "0x5165909c3d1c01c5d1e121ac6f6d01dda1ba24bc9e1f975b5a375339c15be7f3"
GET_REQUEST = "a9904f9b"  # getRequest(address,bytes32,uint256,bytes)
PUBLIC_RPC = os.environ.get("POLYGON_RPC", "https://polygon-bor-rpc.publicnode.com")
ALCHEMY = "https://polygon-mainnet.g.alchemy.com/v2"
MAX_RANGE = 10       # больше блоков за запрос узлы по этому контракту не отдают
DEFAULT_WINDOW = 7200

# Правило: (название, слать ли в Telegram, выиграно, всего) — решённые диспуты 20.10–22.12.2026, которые попали бы
# под правило. Это доля побед среди тех, что кто-то счёл нужным оспорить, а не среди всех сигналов.
# WEATHER не шлём: столько же похожих предложений никто не оспаривал, первая точка нового дня там уже была.
# DEADLINE не шлём: 78% побед не окупают залог $250. PRICE — выборка, цена по последней сделке до предложения.
RULES = {
    "PREGAME": ("предложили до начала матча", True, 102, 102),
    "LIVE": ("предложили, пока матч ещё идёт", True, 159, 164),
    "WRONG_SCORE": ("исход против финального счёта", True, 15, 15),
    "PRICE": ("рынок не верит в предложенный исход", True, 22, 25),
    "WEATHER": ("погода: сутки только что кончились, данные ещё не финальные", False, 81, 81),
    "CLOCK": ("предложили раньше момента, на который смотрят правила", True, 4, 4),
    "DEADLINE": ("«No» предложили до срока", False, 36, 46),
}


# ---------------------------------------------------------------- блокчейн

def rpc_batch(calls, tries=5):
    """[(method, params)] → [result]. Недоступный результат после всех попыток — RuntimeError."""
    key = os.environ.get("POLYGON_RPC_KEY")
    nodes = [(PUBLIC_RPC, {})] + ([(ALCHEMY, {"Authorization": f"Bearer {key}"})] if key else [])
    out, err = [None] * len(calls), None
    for i in range(tries):
        todo = [k for k, r in enumerate(out) if r is None]
        if not todo:
            break
        url, extra = nodes[i % len(nodes)]
        body = [{"jsonrpc": "2.0", "id": k, "method": calls[k][0], "params": calls[k][1]} for k in todo]
        req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "User-Agent": P.UA, **extra})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                ans = json.load(r)
            for x in ans if isinstance(ans, list) else []:
                if x.get("result") is not None:
                    out[x["id"]] = x["result"]
                else:
                    err = x.get("error")
        except Exception as ex:  # noqa: BLE001
            err = ex
        if any(r is None for r in out):
            time.sleep(0.5 * (i + 1))
    if any(r is None for r in out):
        raise RuntimeError(f"узел Polygon не ответил: {str(err)[:120]}")
    return out


def words(data):
    d = data[2:]
    return [d[i:i + 64] for i in range(0, len(d), 64)]


def signed(w):
    v = int(w, 16)
    return v - 2 ** 256 if v >= 2 ** 255 else v


def dyn_bytes(data, w, idx):
    off = int(w[idx], 16) // 32
    n = int(w[off], 16)
    start = 2 + (off + 1) * 64
    return data[start:start + 2 * n]


def decode(lg):
    """Лог ProposePrice/DisputePrice → словарь. Ключ запроса одинаков для обоих событий."""
    w, t = words(lg["data"]), lg["topics"]
    anc = dyn_bytes(lg["data"], w, 2)
    out = {"requester": "0x" + t[1][-40:], "proposer": "0x" + t[2][-40:], "identifier": w[0], "ts": int(w[1], 16),
           "anc": anc, "tx": lg["transactionHash"], "block": int(lg["blockNumber"], 16)}
    if t[0] == PROPOSE:
        out.update(price=signed(w[3]) / 1e18, expires=int(w[4], 16))
    else:
        out["disputer"] = "0x" + t[3][-40:]
    out["key"] = f"{out['requester']}:{out['ts']}:{hash_text(anc)}"
    return out


def hash_text(s):
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:20]


def market_id(anc_hex):
    a = bytes.fromhex(anc_hex).decode("utf-8", "replace")
    m = re.search(r'"integration_id"\s*:\s*"(\d+)"', a) or re.search(r"market_id: (\d+)", a)
    return m.group(1) if m else None


def fetch_logs(first, last):
    spans = [(b, min(b + MAX_RANGE - 1, last)) for b in range(first, last + 1, MAX_RANGE)]
    logs = []
    for i in range(0, len(spans), 20):
        for part in rpc_batch([("eth_getLogs", [{"address": ORACLE, "topics": [[PROPOSE, DISPUTE]],
                                                 "fromBlock": hex(a), "toBlock": hex(b)}]) for a, b in spans[i:i + 20]]):
            logs += part
    return logs


def request_state(p):
    """Состояние запроса в контракте: залог, комиссия, кто оспорил, чем закончилось."""
    n = len(p["anc"]) // 2
    pad = lambda h: h.rjust(64, "0")  # noqa: E731
    data = ("0x" + GET_REQUEST + pad(p["requester"][2:]) + p["identifier"] + pad(hex(p["ts"])[2:])
            + pad(hex(128)[2:]) + pad(hex(n)[2:]) + p["anc"] + "0" * (-len(p["anc"]) % 64))
    w = words(rpc_batch([("eth_call", [{"to": ORACLE, "data": data}, "latest"])])[0])
    return {"disputed": int(w[1], 16) != 0, "settled": int(w[3], 16) == 1, "bond": int(w[9], 16) / 1e6,
            "proposed": signed(w[11]) / 1e18, "resolved": signed(w[12]) / 1e18, "expires": int(w[13], 16),
            "fee": int(w[15], 16) / 1e6}


def economics(bond, fee):
    """(сколько внести, выигрыш, доля побед для нуля). Половина залога проигравшего сгорает."""
    stake, win = bond + fee, bond / 2
    return stake, win, stake / (stake + win) if win else 1.0


# ---------------------------------------------------------------- правила

FULL_GAME = {"moneyline", "spreads", "totals", "team_totals", "soccer_team_totals", "soccer_exact_score", "exact_margin",
             "both_teams_to_score", "total_corners", "soccer_team_total_corners", "tennis_match_totals", "second_half_spreads",
             "second_half_totals", "second_half_team_totals", "second_half_moneyline", "q4_spreads", "q4_totals", "q4_moneyline"}
# «No»/«Under» по игроку не может быть решено, пока матч идёт; «Yes» может, поэтому проверяем только «No»
COUNTING = {"soccer_player_goals", "soccer_anytime_goalscorer", "soccer_player_assists", "soccer_player_shots",
            "soccer_player_shots_on_target", "soccer_player_goals_plus_assists", "points", "rebounds", "assists", "threes",
            "steals", "blocks", "receiving_yards", "rushing_yards", "passing_yards", "receptions", "passing_touchdowns",
            "anytime_touchdowns", "two_plus_touchdowns"}
GROWING = {"totals", "team_totals", "soccer_team_totals", "both_teams_to_score", "total_corners", "soccer_team_total_corners",
           "tennis_match_totals", "second_half_totals", "second_half_team_totals", "q4_totals"} | COUNTING

CITY_TZ = {
    "new york city": "America/New_York", "nyc": "America/New_York", "miami": "America/New_York",
    "atlanta": "America/New_York", "toronto": "America/Toronto", "chicago": "America/Chicago",
    "dallas": "America/Chicago", "houston": "America/Chicago", "austin": "America/Chicago",
    "denver": "America/Denver", "los angeles": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles", "mexico city": "America/Mexico_City", "sao paulo": "America/Sao_Paulo",
    "buenos aires": "America/Argentina/Buenos_Aires", "london": "Europe/London", "paris": "Europe/Paris",
    "madrid": "Europe/Madrid", "milan": "Europe/Rome", "munich": "Europe/Berlin", "amsterdam": "Europe/Amsterdam",
    "warsaw": "Europe/Warsaw", "helsinki": "Europe/Helsinki", "istanbul": "Europe/Istanbul", "ankara": "Europe/Istanbul",
    "moscow": "Europe/Moscow", "tel aviv": "Asia/Jerusalem", "cape town": "Africa/Johannesburg",
    "karachi": "Asia/Karachi", "lucknow": "Asia/Kolkata", "singapore": "Asia/Singapore", "hong kong": "Asia/Hong_Kong",
    "taipei": "Asia/Taipei", "beijing": "Asia/Shanghai", "shanghai": "Asia/Shanghai", "chengdu": "Asia/Shanghai",
    "chongqing": "Asia/Shanghai", "guangzhou": "Asia/Shanghai", "shenzhen": "Asia/Shanghai", "wuhan": "Asia/Shanghai",
    "seoul": "Asia/Seoul", "busan": "Asia/Seoul", "tokyo": "Asia/Tokyo", "wellington": "Pacific/Auckland",
}


def unix(s):
    t = P.parse_time(s)
    return t.timestamp() if t else None


def section_running(kind, period):
    """Рынок на половину/четверть: True — эта часть матча ещё не кончилась, None — не знаем."""
    per = (period or "").upper()
    m = re.match(r"q([1-3])_|first_half|soccer_first_half|soccer_halftime|both_teams_to_score_first_half", kind)
    if not m or not re.fullmatch(r"Q[1-4]|[12]H|HT", per):
        return None
    if m.group(1):
        n = int(m.group(1))
        if per.startswith("Q"):
            return int(per[1]) <= n
        return None
    return per in ("1H", "Q1", "Q2")


def already_decided(m, e, idx):
    """Матч идёт, но предложенный исход уже не изменится (Over набран, такой точный счёт невозможен, серия выиграна)."""
    kind = m.get("sportsMarketType") or ""
    s = (e.get("score") or "").strip()
    sc = P.parse_score(dict(e, ended=True)) if s else None
    if kind in GROWING:
        o = [x.lower() for x in P.jl(m.get("outcomes"), [])]
        # «Over»/«Yes» мог быть уже набран: без живого счёта по этому показателю не спорим
        up = o[idx].startswith(("over", "yes")) if len(o) > idx else True
        if not up:
            return False
        if kind in COUNTING or kind.startswith(("second_half", "q4")) or "corner" in kind or not sc:
            return True
        exp = P.expected_outcome(m, e, sc, P.team_names(e) or P.jl(m.get("outcomes"), []))
        return exp is None or exp == idx
    if kind == "soccer_exact_score":
        mm = re.search(r"(\d+)\s*-\s*(\d+)", m.get("question") or "")
        # счёт в матче не известен или уже больше нужного — «No» решено; команды могли стоять наоборот, берём сумму и максимум
        if not sc or not mm:
            return True
        x, y = int(mm.group(1)), int(mm.group(2))
        return sc["a"] + sc["b"] > x + y or max(sc["a"], sc["b"]) > max(x, y)
    if sc and sc["kind"] == "series":
        need = (sc.get("bo") or 0) // 2 + 1
        return not sc.get("bo") or max(sc["a"], sc["b"]) >= need
    if sc and sc["kind"] == "tennis":
        return bool(sc["complete"])
    if "|" in s and not sc:
        return True  # киберспорт со странным счётом — не судим
    return False


def assess(p, m, e, now, live_wait=180):
    """Почему предложение p можно оспорить: [(код правила, пояснение)]. m, e — рынок и событие Gamma."""
    out = []
    at, price = p["proposed_at"], p["price"]
    if price not in (0.0, 0.5, 1.0):
        return [] if price > -1 else out  # «слишком рано» предлагают редко, это не наш случай
    # во всех проверенных рынках цена 1 в UMA — это первый исход Polymarket, 0 — второй
    idx = {1.0: 0, 0.0: 1}.get(price)
    outcomes = P.jl(m.get("outcomes"), []) or ["Yes", "No"]
    kind = m.get("sportsMarketType") or ""
    q = m.get("question") or ""
    start, end = unix(m.get("gameStartTime")), unix(m.get("endDate"))
    live, ended = e.get("live"), e.get("ended")

    if start:
        if at < start - 300 and idx is not None and not live and not ended and now < start:
            out.append(("PREGAME", f"матч начнётся {when(start)}, а исход предложили {when(at)}"))
        elif live and not ended and idx is not None and now - at >= live_wait:
            running = kind in FULL_GAME or kind in COUNTING or section_running(kind, e.get("period"))
            if running and not already_decided(m, e, idx):
                out.append(("LIVE", f"прошло уже {(now - at) / 60:.0f} мин, счёт "
                                    f"{e.get('score') or '?'}, период {e.get('period') or '?'} {e.get('elapsed') or ''}".rstrip()))
        elif ended:
            sc = P.parse_score(e)
            exp = P.expected_outcome(m, e, sc, P.team_names(e)) if sc else None
            if exp is not None and exp != (0.5 if idx is None else idx):
                right = "50-50" if exp == 0.5 else outcomes[exp]
                out.append(("WRONG_SCORE", f"счёт {e.get('score')} даёт {right}"))
    elif "temperature" in q.lower():
        w = weather_early(q, end, at)
        if w is not None:
            out.append(("WEATHER", f"предложили через {w:.0f} мин после местной полуночи. По правилам нужна первая точка "
                                   "за следующий день: проверь, была ли она на источнике в момент предложения"))
    elif end and at < end and idx is not None:
        if re.search(r"\b(?:above|below|between|up or down)\b.*\b\d{1,2}(?::\d\d)?\s*[AP]M ET", q, re.I):
            out.append(("CLOCK", f"правила смотрят на {when(end)}, а предложили {when(at)}, на {span(end - at)} раньше"))
        elif idx == 1 and [x.lower() for x in outcomes] == ["yes", "no"]:
            out.append(("DEADLINE", f"срок {when(end)}, «No» предложили на {span(end - at)} раньше"))

    prices = P.jl(m.get("outcomePrices"), [])
    if idx is not None and len(prices) == 2 and not m.get("closed"):
        px = P.fnum(prices[idx])
        if px is not None and px >= 0.95:  # рынок согласен: досрочное «No» по выбывшим кандидатам обычно верное
            out = [r for r in out if r[0] != "DEADLINE"]
        if px is not None and px <= 0.2 and (P.fnum(m.get("volume24hr")) or 0) >= 50:
            out.append(("PRICE", f"«{outcomes[idx]}» торгуется по {px:.3f}"))
    return out


def weather_early(question, end, at, limit=20):
    """Минут после местной полуночи, если предложили раньше limit минут (или до полуночи). endDate = 12:00 UTC дня."""
    mm = re.search(r"temperature in (.+?) be ", question)
    tz = CITY_TZ.get(mm.group(1).strip().lower()) if mm else None
    if not tz or not end:
        return None
    day = dt.datetime.fromtimestamp(end, dt.timezone.utc).date() + dt.timedelta(days=1)
    midnight = dt.datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(tz)).timestamp()
    mins = (at - midnight) / 60
    return mins if mins <= limit else None


def when(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%d.%m %H:%M:%S UTC")


def span(sec):
    if sec < 120:
        return f"{sec:.0f} сек"
    return f"{sec / 60:.0f} мин" if sec < 7200 else f"{sec / 3600:.0f} ч" if sec < 172800 else f"{sec / 86400:.0f} дн"


# ---------------------------------------------------------------- проход

CHECK_AGES = [0, 180, 420, 900, 1800, 3600, 5400]  # когда перепроверять предложение, секунд после него


def fetch_markets(ids):
    out = {}
    for i in range(0, len(ids), 50):
        for m in P.get("/markets", [("id", x) for x in ids[i:i + 50]] + [("limit", 100), ("closed", "false")]):
            out[str(m["id"])] = m
    return out


def collect(state, a):
    """Новые предложения с блокчейна → state['pending']; оспоренные и истёкшие убираем."""
    head = int(rpc_batch([("eth_blockNumber", [])])[0], 16) - 2
    last = state.get("block") or 0
    first = max(last + 1, head - int(a.lookback * 60 / 1.5))
    logs = fetch_logs(first, head) if first <= head else []
    pend = state["pending"]
    blocks = sorted({int(x["blockNumber"], 16) for x in logs if x["topics"][0] == PROPOSE})
    times = {}
    for i in range(0, len(blocks), 40):
        part = blocks[i:i + 40]
        for b, r in zip(part, rpc_batch([("eth_getBlockByNumber", [hex(b), False]) for b in part])):
            times[b] = int(r["timestamp"], 16)
    new = 0
    for lg in sorted(logs, key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16))):
        d = decode(lg)
        if lg["topics"][0] == DISPUTE:
            pend.pop(d["key"], None)
            continue
        d["proposed_at"], d["market_id"], d["checked"] = times[d["block"]], market_id(d["anc"]), 0
        if d["market_id"]:
            pend[d["key"]] = d
            new += 1
    now = time.time()
    for k in [k for k, d in pend.items() if d["expires"] <= now + a.min_left * 60]:
        del pend[k]
    state["block"] = head
    return new


def scan(state, a):
    new = collect(state, a)
    now = time.time()
    due = []
    for d in state["pending"].values():
        n = sum(now - d["proposed_at"] >= age for age in CHECK_AGES)
        if n > d["checked"]:
            due.append((d, n))
    markets = fetch_markets(sorted({d["market_id"] for d, _ in due}))
    found = []
    for d, n in due:
        m = markets.get(d["market_id"])
        if not m:
            d["checked"] = n
            continue
        e = (m.get("events") or [{}])[0]
        why = [r for r in assess(d, m, e, now) if r[0] not in d.get("sent", [])]
        if not why:
            d["checked"] = n
            continue
        try:
            st = request_state(d)
        except RuntimeError as ex:  # узел моргнул — проверим это предложение на следующем проходе
            print(ex, file=sys.stderr)
            continue
        d["checked"] = n
        if st["disputed"] or st["settled"]:
            state["pending"].pop(d["key"], None)
            continue
        d["sent"] = d.get("sent", []) + [r[0] for r in why]
        stake, win, need = economics(st["bond"], st["fee"])
        o = P.jl(m.get("outcomes"), []) or ["Yes", "No"]
        found.append({"rule": why[0][0], "why": why, "market": m.get("question"), "event": e.get("title"),
                      "slug": e.get("slug"), "market_id": d["market_id"],
                      "proposed": {1.0: o[0], 0.0: o[1], 0.5: "50-50"}.get(d["price"], str(d["price"])),
                      "proposed_at": d["proposed_at"], "expires": d["expires"], "tx": d["tx"], "stake": stake, "win": win,
                      "need": need, "found_at": int(now),
                      "req": {k: d[k] for k in ("requester", "identifier", "ts", "anc")}})
    print(f"{dt.datetime.now(dt.timezone.utc):%H:%M:%S} новых предложений {new}, в окне {len(state['pending'])}, "
          f"проверено {len(due)}, находок {len(found)}", file=sys.stderr)
    return found


def rate(rule):
    _, _, won, total = RULES[rule]
    return f"на истории такие диспуты выиграли {won} из {total}" if total else "на истории правило не проверено"


def group(found):
    """Один матч часто предлагают сразу пачкой: собираем в одно сообщение."""
    g = {}
    for f in found:
        g.setdefault((f["slug"], f["rule"]), []).append(f)
    return list(g.values())


def message(fs, now=None, show=6):
    now = now or time.time()
    esc, f = P.html_escape, fs[0]
    left = min(x["expires"] for x in fs) - now
    lines = [f"<b>ДИСПУТ · {f['rule']}</b> · осталось {span(max(left, 0))}", esc(f["event"] or f["market"]),
             f"{RULES[f['rule']][0]}: {esc(f['why'][0][1])}"]
    lines += [f"ещё: {esc(t)}" for _, t in f["why"][1:]]
    lines.append("")
    for x in fs[:show]:
        lines.append(f"— {esc(x['market'])}: предложили <b>{esc(x['proposed'])}</b> "
                     f"(<a href=\"https://polygonscan.com/tx/{x['tx']}\">tx</a>)")
    if len(fs) > show:
        lines.append(f"— и ещё {len(fs) - show}")
    lines.append("")
    lines.append(f"внести ${f['stake']:,.0f}, при победе +${f['win']:,.0f}, при проигрыше −${f['stake']:,.0f}; "
                 f"нужно выигрывать чаще {f['need']:.0%}")
    lines.append(rate(f["rule"]))
    lines.append(f"https://polymarket.com/event/{f['slug']}")
    return "\n".join(lines)


def journal(path, found):
    if not path or not found:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a") as fh:
        for f in found:
            fh.write(json.dumps(f, ensure_ascii=False) + "\n")


def stats(path):
    """Чем закончились сигналы из журнала (спрашивает контракт UMA)."""
    rows = [json.loads(x) for x in open(path) if x.strip()]
    tab = {}
    for f in rows:
        st = request_state(f["req"])
        t = tab.setdefault(f["rule"], {"сигналов": 0, "диспут выиграл": 0, "диспут проиграл": 0, "ждёт голосования": 0,
                                       "никто не оспорил": 0, "итог $": 0.0})
        t["сигналов"] += 1
        if not st["disputed"]:
            t["никто не оспорил"] += 1
        elif not st["settled"]:
            t["ждёт голосования"] += 1
        else:
            ok = abs(st["resolved"] - st["proposed"]) > 1e-9
            t["диспут выиграл" if ok else "диспут проиграл"] += 1
            t["итог $"] += f["win"] if ok else -f["stake"]
    for r, t in tab.items():
        print(f"{r}: " + ", ".join(f"{k} {v:,.0f}" for k, v in t.items()))


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "stats":
        return stats(sys.argv[2])
    ap = argparse.ArgumentParser(description="Какие предложения исхода на Polymarket выгодно оспорить")
    ap.add_argument("--loop", type=float, default=0, help="работать N минут (0 — один проход)")
    ap.add_argument("--interval", type=float, default=30, help="пауза между проходами, секунд (30)")
    ap.add_argument("--lookback", type=float, default=120, help="при первом запуске смотреть предложения за N минут (120)")
    ap.add_argument("--min-left", type=float, default=2, help="не слать, если до конца окна меньше N минут (2)")
    ap.add_argument("--rules", type=lambda s: s.upper().split(","),
                    default=[k for k, v in RULES.items() if v[1]], help="какие правила слать; остальные только в журнал")
    ap.add_argument("--telegram", action="store_true", help="слать в Telegram (TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID)")
    ap.add_argument("--state", default="bonds-state.json", help="файл состояния")
    ap.add_argument("--journal", help="JSONL-журнал всех сигналов")
    a = ap.parse_args()
    for r in a.rules:
        if r not in RULES:
            ap.error(f"неизвестное правило {r}; доступны: {', '.join(RULES)}")
    if a.telegram and not (os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID")):
        ap.error("для --telegram задай TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
    state = P.load_state(a.state)
    state.setdefault("pending", {})
    stop = time.time() + a.loop * 60
    while True:
        t0 = time.time()
        try:
            found = scan(state, a)
        except Exception as ex:  # noqa: BLE001
            if not a.loop:
                raise
            print(f"проход упал: {ex}", file=sys.stderr)
            found = []
        journal(a.journal, found)
        for fs in group([f for f in found if f["rule"] in a.rules]):
            text = message(fs)
            if a.telegram:
                for i in range(3):
                    try:
                        P.telegram_send(text)
                        time.sleep(0.5)
                        break
                    except Exception as ex:  # noqa: BLE001
                        print(f"Telegram: {ex}", file=sys.stderr)
                        time.sleep(2 * (i + 1))
            else:
                print(text + "\n")
        P.save_state(a.state, state)
        if time.time() + a.interval >= stop:
            break
        time.sleep(max(1, a.interval - (time.time() - t0)))


if __name__ == "__main__":
    main()
