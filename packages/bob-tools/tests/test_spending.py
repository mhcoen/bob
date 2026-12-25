import json
import sys

import pytest

from bob_tools import spending


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    log = tmp_path / "log"

    def answer(reply):
        code = f"import sys; open({str(log)!r},'a').write(sys.stdin.read()+chr(10));print({reply!r})"
        monkeypatch.setenv(spending.VARIABLE, json.dumps([sys.executable, "-Ic", code]))

    answer.log = lambda: [json.loads(x) for x in log.read_text().splitlines()]
    return answer


def test_nothing_changes_without_an_application(monkeypatch):
    monkeypatch.delenv(spending.VARIABLE, raising=False)
    held = spending.reserve("moonshot", "kimi", 5, "review")
    assert held == {}
    spending.settle(held, "uncertain")


def test_reservation_and_outcome(ledger):
    ledger('{"id":"a1","limit":{"max_tokens":9}}')
    held = spending.reserve("deepseek", "flash", 5, "review", "job")
    assert held == dict(id="a1", limit=dict(max_tokens=9))
    spending.settle(held, "finish", provider="deepseek", status=500)
    first, second = ledger.log()
    assert (first["op"], first["bytes"], first["job"]) == ("reserve", 5, "job")
    assert (second["id"], second["status"]) == ("a1", 500)


@pytest.mark.parametrize("reply", ["", "[]", "{}", '{"id":"a"}', "oops"])
def test_unusable_answer_stops_the_request(ledger, reply):
    ledger(reply)
    with pytest.raises(spending.SpendingRefused, match="Cannot record"):
        spending.reserve("deepseek", "flash", 5, "review")


def test_refusal_keeps_its_reason(ledger, monkeypatch):
    ledger('{"refused":"Over the limit."}')
    with pytest.raises(spending.SpendingRefused, match="Over the limit"):
        spending.reserve("deepseek", "flash", 5, "review")
    monkeypatch.setenv(spending.VARIABLE, '["/missing/program"]')
    with pytest.raises(spending.SpendingRefused):
        spending.reserve("deepseek", "flash", 5, "review")
    spending.settle(dict(id="a"), "uncertain")  # The reply is kept if this fails.
