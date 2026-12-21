"""What is on the server already, as the probe read it (probe.py's
`guests`): NullBill's own guests, which a plan must neither count twice nor
move to another storage, and the owner's, whose VMIDs, memory and disks are
not NullBill's to plan with.

A reading from before the probe read guests has none (None), and planning
goes by the storages alone, as it did then."""

import math

# The container install.sh makes, by its hostname.
INSTALLED = "nullbill"


def guests(facts: dict) -> list[dict]:
    return facts.get("guests") or []


def ours(facts: dict) -> list[dict]:
    return [g for g in guests(facts) if g["ours"]]


def theirs(facts: dict) -> list[dict]:
    return [g for g in guests(facts) if not g["ours"]]


def home_storage(facts: dict) -> str | None:
    """The storage NullBill's guests' disks are on, None before the first
    setup run. NullBill's own container says nothing: install.sh took the
    first storage it found."""
    count: dict[str, int] = {}
    for guest in ours(facts):
        for storage in {v["storage"] for v in guest["volumes"]} if guest["name"] != INSTALLED else ():
            count[storage] = count.get(storage, 0) + 1
    return max(sorted(count), key=count.__getitem__) if count else None


def taken_gib(facts: dict, storage: str) -> int:
    """What the disks of NullBill's guests take of a storage by now. The
    plan counts each of those disks in full, so what they take already is
    room the plan has. The copies of kept disks are not in what it counts."""
    copies = {c["volume"] for c in facts.get("copies") or []}
    volumes = [v for g in ours(facts) for v in g["volumes"] if v["storage"] == storage and v["volume"] not in copies]
    return math.floor(sum(v["used_gib"] or 0 for v in volumes))


def room_gib(facts: dict, storage: dict) -> int:
    """What a storage has for NullBill's guests: what is free on it and what
    they take already."""
    return storage["avail_gib"] + taken_gib(facts, storage["name"])


def disk_gib(facts: dict, vmid: int) -> float:
    """The size of the disk a guest of NullBill's starts from; 0 for one
    that is not there yet."""
    return next((g["disk_gib"] or 0 for g in ours(facts) if g["vmid"] == vmid), 0)


def datastore_gib(facts: dict, storage: str, serial: str) -> int:
    """The size of the backups' volume when it is on this storage, else 0."""
    volumes = [v for g in ours(facts) for v in g["volumes"] if v["serial"] == serial and v["storage"] == storage]
    return math.floor(max((v["size_gib"] or 0 for v in volumes), default=0))


def memory(facts: dict, container_pct: int) -> tuple[int, list[str]]:
    """The memory the owner's own guests take while NullBill's run, counted
    as the plan counts its own, and their names: those that run or start
    with the server."""
    found = [g for g in theirs(facts) if (g["running"] or g["starts"]) and not g["template"]]
    mib = sum(g["memory_mib"] * (100 if g["kind"] == "vm" else container_pct) // 100 for g in found)
    return mib, [g["name"] or str(g["vmid"]) for g in found]


def vmid_problems(facts: dict, wanted: dict[int, str]) -> list[str]:
    """The VMIDs a plan wants (by VMID, the guest's name) that a guest of
    the owner's has. A guest without NullBill's tag that has the planned
    name as well is NullBill's: tags are the owner's to edit."""
    out = []
    for guest in theirs(facts):
        name = wanted.get(guest["vmid"])
        if name is not None and guest["name"] != name:
            what = "VM" if guest["kind"] == "vm" else "container"
            out.append(
                f"network.vmid_base: {name} would be guest {guest['vmid']}, which is your {what} "
                f"{guest['name'] or guest['vmid']}; set network.vmid_base to a range that is free"
            )
    return out
