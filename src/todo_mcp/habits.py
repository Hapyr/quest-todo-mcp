"""Gewohnheiten: was man täglich tut oder lässt – abends abgehakt, nicht eingeplant.

Zwei Arten: „check“ (ja/nein: um 6 aufgestanden, kein Alkohol) und „amount“ (Menge mit Tagesziel: 60 min
meditieren, 20 Seiten lesen). Je Tag und Gewohnheit gibt es höchstens einen Eintrag: einen Wert oder „ausgesetzt“
(krank, auf Reisen – bricht die Serie nicht). Ohne Eintrag ist der Tag offen.

Eine Mengen-Gewohnheit in Minuten kann an einer Quest hängen: Dann zählt die Fokuszeit, die an dem Tag auf Aufgaben
dieser Quest gelaufen ist, von selbst mit; der eingetragene Wert kommt obendrauf.
"""

from datetime import date, timedelta

KINDS = ("check", "amount")
MAX_HABITS = 60
MINUTE_UNITS = ("min", "minuten")


def active(habit: dict, day: str) -> bool:
    return (not habit["archived"] and (not habit["start_date"] or habit["start_date"] <= day)
            and (not habit["end_date"] or day <= habit["end_date"]))


def timed(habit: dict) -> bool:
    return habit["kind"] == "amount" and bool(habit["quest_id"]) and habit["unit"].strip().casefold() in MINUTE_UNITS


def timer_minutes(store, habit: dict, since: str, until: str) -> dict[str, float]:
    """Fokusminuten je Tag auf Aufgaben der Quest dieser Gewohnheit (nur beendete Sitzungen)."""
    if not timed(habit):
        return {}
    return store.quest_minutes(habit["quest_id"], since, until)


def state(habit: dict, row: dict | None, timer: float = 0) -> dict:
    """Zustand eines Tages: open, skipped, missed, partial oder done – dazu Wert und Erfüllungsgrad (0..1)."""
    if row and row["skipped"]:
        return {"state": "skipped", "value": None, "ratio": 0}
    value = row["value"] if row else None
    if habit["kind"] == "check":
        if value is None:
            return {"state": "open", "value": None, "ratio": 0}
        return {"state": "done" if value >= 1 else "missed", "value": value, "ratio": 1 if value >= 1 else 0}
    if value is None and not timer:
        return {"state": "open", "value": None, "ratio": 0}
    total, target = (value or 0) + timer, habit["target"] or 1
    ratio = min(1, total / target)
    return {"state": "done" if total >= target else "partial" if total > 0 else "missed", "value": round(total, 1), "ratio": round(ratio, 3)}


def overview(store, today: date, day: str | None = None) -> list[dict]:
    """Alle laufenden Gewohnheiten mit dem Stand des Tages, Serie, Quote und Summe."""
    day = day or today.isoformat()
    log: dict[int, dict[str, dict]] = {}
    for r in store.habit_log():
        log.setdefault(r["habit_id"], {})[r["day"]] = r
    out = []
    for h in store.habits():
        if h["archived"]:
            continue
        rows = log.get(h["id"], {})
        first = h["start_date"] or min(rows, default=today.isoformat())
        last = min(h["end_date"] or today.isoformat(), today.isoformat())
        timer = timer_minutes(store, h, first, last)
        done = total = streak = 0
        amount, running, d = 0.0, True, date.fromisoformat(last)
        while d.isoformat() >= first:
            key = d.isoformat()
            s = state(h, rows.get(key), timer.get(key, 0))
            if s["state"] != "skipped" and not (s["state"] in ("open", "partial") and key == today.isoformat()):  # heute läuft noch
                total += 1
                done += s["state"] == "done"
                if running and s["state"] == "done":
                    streak += 1
                else:
                    running = False
            amount += s["value"] or 0 if h["kind"] == "amount" else 0
            d -= timedelta(days=1)
        item = {k: h[k] for k in ("id", "name", "kind", "target", "unit", "group", "start_date", "end_date", "quest_id") if h[k] not in (None, "")}
        item.update(active=active(h, day), day=day, **state(h, rows.get(day), timer_minutes(store, h, day, day).get(day, 0)),
                    streak=streak, done_days=done, counted_days=total)
        if h["kind"] == "amount":
            item["sum"] = round(amount, 1)
        out.append(item)
    return out
