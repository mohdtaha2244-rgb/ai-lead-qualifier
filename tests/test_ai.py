"""Tests for the AI wrapper's safety logic, with a fake Google client (no internet)."""
import json

import ai

CONFIG = json.load(open("clients/real_estate.json", encoding="utf-8"))


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes, self.tried = outcomes, []

    def generate_content(self, model, contents, config):
        self.tried.append(model)
        result = self.outcomes[model]
        if callable(result):
            result = result(config)
        if isinstance(result, Exception):
            raise result
        return result


class FakeResponse:
    def __init__(self, text):
        self.text, self.parsed = text, None


def make(monkeypatch, outcomes, models):
    fake = FakeModels(outcomes)
    monkeypatch.setattr(ai.genai, "Client", lambda **kw: type("C", (), {"models": fake})())
    monkeypatch.setattr(ai, "pick_models", lambda key: models)
    ai.SWITCHED_OFF.clear(); ai.RESTING.clear(); ai.NO_SPEED_SETTING.clear()
    return ai.make_ai("key"), fake


GOOD = FakeResponse('{"details": {"intent": "buy"}, "wants_human": false, "reply": "Hi!"}')
HISTORY = [{"direction": "in", "text": "I want to buy"}]


def test_switched_off_model_is_skipped_forever(monkeypatch):
    ask, fake = make(monkeypatch, {"old": RuntimeError("404 NOT_FOUND no longer available"), "new": GOOD}, ["old", "new"])
    answer, model = ask(CONFIG, HISTORY, {}, ["intent"])
    assert model == "new" and answer["details"]["intent"] == "buy"
    ask(CONFIG, HISTORY, {}, ["intent"])
    assert fake.tried == ["old", "new", "new"]                  # 'old' was not tried the second time


def test_model_out_of_quota_rests_and_the_next_answers(monkeypatch):
    ask, fake = make(monkeypatch, {"a-lite": RuntimeError("429 RESOURCE_EXHAUSTED retryDelay': '40s'"), "b-lite": GOOD}, ["a-lite", "b-lite"])
    assert ask(CONFIG, HISTORY, {}, [])[1] == "b-lite"
    assert "a-lite" in ai.RESTING


def test_when_every_model_fails_the_error_says_why(monkeypatch):
    ask, fake = make(monkeypatch, {"a": RuntimeError("404 NOT_FOUND"), "b": RuntimeError("500 INTERNAL")}, ["a", "b"])
    try:
        ask(CONFIG, HISTORY, {}, [])
        assert False, "should have failed"
    except RuntimeError as error:
        assert "a: 404" in str(error) and "b: 500" in str(error)


def test_fast_lite_model_is_first_and_a_bigger_backup_is_always_tried(monkeypatch):
    def refuses_thinking_off(config):                            # like the real lite models: 400 for the speed setting
        return RuntimeError("400 INVALID_ARGUMENT thinking") if config.thinking_config else GOOD

    models = ["f1", "f2", "f3", "l1-lite", "l2-lite", "l3-lite", "l4-lite"]
    ask, fake = make(monkeypatch, dict.fromkeys(models, refuses_thinking_off), models)
    assert ask(CONFIG, HISTORY, {}, [])[1] == "l1-lite"
    assert ask(CONFIG, HISTORY, {}, [])[1] == "l1-lite"
    assert fake.tried == ["l1-lite"] * 3                         # only the first message pays for the refused try

    busy = RuntimeError("429 RESOURCE_EXHAUSTED")
    ask, fake = make(monkeypatch, {**dict.fromkeys(models, busy), "f2": GOOD}, models)
    assert ask(CONFIG, HISTORY, {}, [])[1] == "f2"
    assert fake.tried == ["l1-lite", "l2-lite", "l3-lite", "f1", "f2"]


def test_slow_model_is_not_retried_the_next_one_answers(monkeypatch):
    slow = RuntimeError("504 DEADLINE_EXCEEDED")
    ask, fake = make(monkeypatch, {"a-lite": slow, "b-lite": GOOD}, ["a-lite", "b-lite"])
    assert ask(CONFIG, HISTORY, {}, [])[1] == "b-lite"
    assert fake.tried == ["a-lite", "b-lite"]                    # found by the live AI test: no waiting twice


def test_when_all_models_rest_the_soonest_ready_is_still_tried(monkeypatch):
    import time
    ask, fake = make(monkeypatch, {"a-lite": GOOD, "b-lite": GOOD}, ["a-lite", "b-lite"])
    ai.RESTING.update({"a-lite": time.time() + 50, "b-lite": time.time() + 10})
    assert ask(CONFIG, HISTORY, {}, [])[1] == "b-lite"
