"""How busy the server is: its processor, memory and storage, and what each
guest holds of its own, as Prometheus last read them (App.status).

The host's numbers come from job="host" alone, as every fact only the host
can say. A guest's own come from the exporter inside it, so they say
something about that guest and nothing else. A container's processor time
is left out: the kernel shows a container the whole host's.
"""

import math
from collections.abc import Callable

Query = Callable[[str], list[dict]]

BUSY = '1 - avg by (job) (rate(node_cpu_seconds_total{job="host",mode="idle"}[5m]))'
HELD = '1 - node_memory_MemAvailable_bytes{job="host"} / node_memory_MemTotal_bytes{job="host"}'
QUERIES = {
    "cpu": BUSY,
    "cpu_peak": f"max_over_time(({BUSY})[1d:5m])",
    "memory_peak": f"max_over_time(({HELD})[1d:5m])",
    "memory": '{__name__=~"node_memory_Mem(Available|Total)_bytes",job=~"host|node"}',
    "disk": '{__name__=~"node_filesystem_(avail|size)_bytes",job="node",mountpoint="/"}',
    "storage": 'nb_pve_storage_bytes{job="host"}',
}


def _number(row: dict) -> float | None:
    value = float(row["value"][1])
    return value if math.isfinite(value) and value >= 0 else None


def _share(rows: list[dict]) -> float | None:
    """The one share of 1 a query answers with, as a whole percentage."""
    value = _number(rows[0]) if rows else None
    return None if value is None else min(100, round(value * 100))


def _pairs(rows: list[dict], key: Callable[[dict], str], part: Callable[[dict], str]) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for row in rows:
        value = _number(row)
        if value is not None:
            out.setdefault(key(row["metric"]), {})[part(row["metric"])] = value
    return out


def read(query: Query) -> dict:
    """{"host": None or {cpu_pct, cpu_peak_pct, memory, memory_used,
    memory_peak_pct, storage: [{name, size, used}]}, "guests": {name: {memory,
    memory_used, disk, disk_used}}}, in bytes, each guest with what it
    answered. The peaks are of the last day."""
    found = {name: query(expr) for name, expr in QUERIES.items()}
    memory = _pairs(
        found["memory"],
        lambda m: "" if m.get("job") == "host" else m.get("instance", "?"),
        lambda m: "free" if "Available" in m.get("__name__", "") else "size",
    )
    disk = _pairs(found["disk"], lambda m: m.get("instance", "?"), lambda m: "free" if "avail" in m.get("__name__", "") else "size")
    guests: dict[str, dict] = {}
    for name, pairs in (("memory", memory), ("disk", disk)):
        for guest, pair in pairs.items():
            if guest and pair.get("size") and "free" in pair:
                guests.setdefault(guest, {}).update({name: int(pair["size"]), f"{name}_used": int(max(0, pair["size"] - pair["free"]))})
    stores = _pairs(found["storage"], lambda m: m.get("storage", "?"), lambda m: m.get("kind", ""))
    own, host = memory.get("", {}), None
    if own.get("size") and "free" in own:
        host = {
            "cpu_pct": _share(found["cpu"]),
            "cpu_peak_pct": _share(found["cpu_peak"]),
            "memory": int(own["size"]),
            "memory_used": int(max(0, own["size"] - own["free"])),
            "memory_peak_pct": _share(found["memory_peak"]),
            "storage": [
                {"name": name, "size": int(s["size"]), "used": int(s["used"])}
                for name, s in sorted(stores.items())
                if s.get("size") and "used" in s
            ],
        }
    return {"host": host, "guests": guests}
