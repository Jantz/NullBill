"""How busy the server is (web/usage.py), from what Prometheus answers."""

from nullbill.web import usage

GIB = 2**30


def row(value, **labels):
    return {"metric": labels, "value": [0, str(value)]}


def memory(kind, value, job, instance):
    return row(value, __name__=f"node_memory_Mem{kind}_bytes", job=job, instance=instance)


def disk(kind, value, instance):
    return row(value, __name__=f"node_filesystem_{kind}_bytes", instance=instance)


def answers(**more):
    found = {
        "cpu": [row(0.123, job="host")],
        "cpu_peak": [row(1.02, job="host")],
        "memory_peak": [row(0.7449, instance="pve")],
        "memory": [
            memory("Total", 32 * GIB, "host", "pve"),
            memory("Available", 8 * GIB, "host", "pve"),
            memory("Total", 2 * GIB, "node", "jellyfin"),
            memory("Available", GIB, "node", "jellyfin"),
        ],
        "disk": [disk("size", 16 * GIB, "jellyfin"), disk("avail", 12 * GIB, "jellyfin")],
        "storage": [row(400 * GIB, storage="local-lvm", kind="size"), row(100 * GIB, storage="local-lvm", kind="used")],
    } | more
    return lambda expr: found[next(name for name, q in usage.QUERIES.items() if q == expr)]


def test_the_servers_numbers_come_from_the_host_and_a_guests_from_itself():
    found = usage.read(answers())
    assert found["host"] == {
        "cpu_pct": 12,
        "cpu_peak_pct": 100,
        "memory": 32 * GIB,
        "memory_used": 24 * GIB,
        "memory_peak_pct": 74,
        "storage": [{"name": "local-lvm", "size": 400 * GIB, "used": 100 * GIB}],
    }
    assert found["guests"] == {"jellyfin": {"memory": 2 * GIB, "memory_used": GIB, "disk": 16 * GIB, "disk_used": 4 * GIB}}
    # A guest writes what its own exporter says; it cannot say it is the host.
    assert all('job="host"' in usage.QUERIES[name] for name in ("cpu", "cpu_peak", "memory_peak", "storage"))


def test_what_nobody_measured_is_left_out():
    nothing = usage.read(lambda expr: [])
    assert nothing == {"host": None, "guests": {}}
    # A host whose storage nobody exports yet, and a processor without a rate yet.
    found = usage.read(answers(storage=[], cpu=[], cpu_peak=[row("NaN")]))
    assert found["host"]["storage"] == [] and found["host"]["cpu_pct"] is None and found["host"]["cpu_peak_pct"] is None
    # One half of a pair says nothing.
    halves = usage.read(
        answers(memory=[memory("Total", GIB, "node", "vpn")], disk=[disk("size", GIB, "vpn"), disk("avail", "+Inf", "vpn")])
    )
    assert halves == {"host": None, "guests": {}}
