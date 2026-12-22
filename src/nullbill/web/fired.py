"""What fired in the last week, for the Alerts page: an alert that came and
went at night is on the phone, and the page should know of it too.

Prometheus keeps a series `ALERTS` per alert and set of labels, with a
sample at each evaluation while it fires. Read back a week in steps, each
run of samples is one time it fired; an alert that comes back again and
again is one row with how often.
"""

from collections.abc import Callable

DAYS = 7
# Coarse enough for one quick query over a week; an alert that fired for less may be missed.
STEP_S = 300
MOST = 50
QUERY = 'ALERTS{alertstate="firing", alertname!="Watchdog"}'


def read(query_range: Callable[[str, float, float, int], list[dict]], now: float) -> list[dict]:
    """Newest first: {name, instance, severity, event, times, began,
    ended, total_s}, where began and ended are the last time's; ended is
    None while it still fires, event says that it is news alone. query_range(query, start, end, step) is
    Prometheus's matrix."""
    spans: dict[tuple[str, str], list[list[float]]] = {}
    severity: dict[tuple[str, str], str] = {}
    news: set[tuple[str, str]] = set()
    for series in query_range(QUERY, now - DAYS * 86400, now, STEP_S):
        labels = series["metric"]
        key = (labels.get("alertname", "?"), labels.get("instance", ""))
        severity[key] = "page" if "page" in (labels.get("severity"), severity.get(key)) else labels.get("severity", "")
        if labels.get("event") == "yes":
            news.add(key)
        for at, _ in series["values"]:
            spans.setdefault(key, []).append([float(at), float(at)])
    rows = []
    for (name, instance), found in spans.items():
        runs: list[list[float]] = []
        for start, end in sorted(found):
            # One missed sample (monitoring restarted) does not end it.
            if runs and start - runs[-1][1] <= 2 * STEP_S:
                runs[-1][1] = max(runs[-1][1], end)
            else:
                runs.append([start, end])
        began, last = runs[-1]
        rows.append(
            {
                "name": name,
                "instance": instance,
                "severity": severity[(name, instance)],
                "event": (name, instance) in news,
                "times": len(runs),
                "began": began,
                "ended": None if now - last < STEP_S else last,
                "total_s": round(sum(end - start + STEP_S for start, end in runs)),
            }
        )
    return sorted(rows, key=lambda r: -r["began"])[:MOST]
