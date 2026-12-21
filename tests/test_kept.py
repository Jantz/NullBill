"""What the page keeps between requests (web/kept.py): made again exactly
when what it was made from changes, and never shared with a caller."""

import os

import pytest

from nullbill.web import kept


def test_an_answer_is_made_once_and_handed_out_as_a_copy():
    memo, made = kept.Memo(), []

    def make():
        made.append(1)
        return {"guests": ["vpn"]}

    first = memo.get("plan", "a", make)
    first["guests"].append("changed by its reader")
    second = memo.get("plan", "a", make)
    second["guests"].clear()
    assert memo.get("plan", "a", make) == {"guests": ["vpn"]} and len(made) == 1
    memo.get("plan", "b", make)
    memo.get("other", "a", make)
    assert len(made) == 3


def test_only_the_last_answers_are_kept():
    memo, made = kept.Memo(), []
    for key in [*range(kept.KEEP), 0, kept.KEEP, 0, 1]:
        memo.get("plan", key, lambda key=key: made.append(key))
    # 0 was used again and stays; 1 was the oldest when the last one came.
    assert made == [*range(kept.KEEP), kept.KEEP, 1]


def test_what_fails_is_tried_again():
    memo = kept.Memo()
    with pytest.raises(ValueError):
        memo.get("model", "a", lambda: int("not a number"))
    assert memo.get("model", "a", lambda: 1) == 1


def test_a_file_is_read_by_its_text_and_a_missing_one_is_none(tmp_path):
    memo, path = kept.Memo(), tmp_path / "plan.yaml"
    assert memo.file(path) is None
    path.write_text("guests: {vpn: {vmid: 2001}}\n")
    before = path.stat()
    assert memo.file(path) == {"guests": {"vpn": {"vmid": 2001}}}
    # The same length and the same time: only the text says it changed.
    path.write_text("guests: {vpn: {vmid: 2002}}\n")
    kept_time = (before.st_atime_ns, before.st_mtime_ns)
    os.utime(path, ns=kept_time)
    assert memo.file(path) == {"guests": {"vpn": {"vmid": 2002}}}
    path.unlink()
    assert memo.file(path) is None


def test_sops_runs_once_per_change_of_the_secrets_file(tmp_path, monkeypatch):
    runs = []

    def run(self, argv, stdin=None):
        runs.append(argv[1])
        return stdin if argv[1] == "encrypt" else self.path.read_text()

    monkeypatch.setattr(kept.KeptSops, "_run", run)
    monkeypatch.setattr(kept.KeptSops, "recipient", lambda self: "age1notarealkey")
    memo = kept.Memo()
    assert kept.KeptSops(tmp_path, memo).load() == {} and runs == []
    kept.KeptSops(tmp_path, memo).save({"ntfy_topic": "one"})
    for _ in range(3):
        assert kept.KeptSops(tmp_path, memo).load() == {"ntfy_topic": "one"}
    assert runs == ["encrypt", "decrypt"]
    # Another program's write, as apply's, shows at the next look.
    (tmp_path / "secrets.sops.yaml").write_text('{"ntfy_topic": "two"}')
    assert kept.KeptSops(tmp_path, memo).load() == {"ntfy_topic": "two"}
    assert runs == ["encrypt", "decrypt", "decrypt"]
