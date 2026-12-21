"""Tests of the Telegram alert (Ned's rule, 21 Dec 2026): only leads at or above a score the client chooses
get a Telegram message, with the name, the score and the top reason. Fake senders only: no real Telegram call."""
import json
import urllib.error

import pytest

import telegram_alert
from db import Database
from engine import handle_message, start_lead
from telegram_alert import alert_text, make_telegram, top_reason
from test_engine import CONFIG, FakeAI, events

FIRST = {"details": {"intent": "buy", "area": "Dubai Marina", "property_type": "2-bed apartment"}, "reply": "Budget?"}
HOT = {"details": {"budget_aed": "2.5M", "timeline": "now", "payment": "cash", "name": "Omar"}, "reply": "Thank you!"}


class FakeTelegram:
    def __init__(self, error=None):
        self.texts = []
        self.error = error

    def __call__(self, text):
        self.texts.append(text)
        if self.error:
            raise self.error


@pytest.fixture
def db():
    return Database(":memory:")


def hot_lead(db, notify, config=CONFIG):
    lead_id = start_lead(db, config, "+971501234567", "Portal form", db.now())
    ai = FakeAI(FIRST, HOT)
    handle_message(db, config, lead_id, "Hi, I want to buy a 2-bed in Dubai Marina", ai, notify=notify)
    reply = handle_message(db, config, lead_id, "2.5M, cash, I can move now", ai, notify=notify)
    return lead_id, reply


def test_hot_lead_sends_one_telegram_with_name_score_and_top_reason(db):
    telegram = FakeTelegram()
    lead_id, reply = hot_lead(db, telegram)
    assert db.get_lead(lead_id)["tier"] == "HOT"
    assert len(telegram.texts) == 1
    text = telegram.texts[0]
    assert "Omar" in text and "100/100" in text
    assert "Top reason: Budget fits a purchase (AED 1M or more)" in text
    assert "Sara" in text and "+971501234567" in text
    assert "telegram_alert" in events(db, lead_id)
    assert "1)" in reply                                              # the customer still gets the viewing times


def test_no_second_alert_when_the_hot_lead_writes_again(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    handle_message(db, CONFIG, lead_id, "2", FakeAI(), notify=telegram)   # books a viewing
    assert len(telegram.texts) == 1


def test_score_below_the_chosen_minimum_sends_nothing(db):
    config = json.loads(json.dumps(CONFIG))
    config["telegram"] = {"min_score": 101}                           # nobody can reach it
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram, config)
    assert db.get_lead(lead_id)["tier"] == "HOT"
    assert telegram.texts == []
    assert "telegram_alert" not in events(db, lead_id)


def test_warm_and_qualifying_leads_send_nothing(db):
    telegram = FakeTelegram()
    lead_id = start_lead(db, CONFIG, "+971501234568", "WhatsApp", db.now())
    warm = {"details": {"budget_aed": "1.2M", "timeline": "3-6 months", "payment": "mortgage needed"}, "reply": "OK"}
    ai = FakeAI(FIRST, warm)
    handle_message(db, CONFIG, lead_id, "Hi, I want to buy in Dubai Marina", ai, notify=telegram)
    handle_message(db, CONFIG, lead_id, "1.2M, maybe in 4 months, mortgage", ai, notify=telegram)
    assert db.get_lead(lead_id)["tier"] in ("WARM", "COLD")
    assert telegram.texts == []


def test_no_telegram_set_up_still_works(db):
    lead_id, reply = hot_lead(db, None)
    assert db.get_lead(lead_id)["tier"] == "HOT" and "1)" in reply
    assert "telegram_alert" not in events(db, lead_id)


def test_telegram_failure_never_breaks_the_reply(db):
    telegram = FakeTelegram(error=RuntimeError("Telegram failed: HTTP 401"))
    lead_id, reply = hot_lead(db, telegram)
    assert "1)" in reply
    assert "telegram_failed" in events(db, lead_id)


def test_top_reason_is_the_rule_that_earned_the_most_points():
    reasons = [{"reason": "Knows which area", "points": 10, "out_of": 10},
               {"reason": "Budget fits", "points": 25, "out_of": 25},
               {"reason": "Can pay now", "points": 0, "out_of": 20}]
    assert top_reason(reasons) == "Budget fits"
    assert top_reason([{"reason": "x", "points": 0, "out_of": 5}]) == "No rule passed yet"


def test_alert_text_has_no_name_placeholder_when_name_unknown():
    lead = {"phone": "+971500000000", "source": "WhatsApp"}
    text = alert_text(lead, {}, 85, [{"reason": "Budget fits", "points": 25, "out_of": 25}], "Omar K")
    assert "No name yet" in text and "85/100" in text and "Omar K" in text


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def test_make_telegram_posts_chat_id_and_text(monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout):
        seen.update(url=request.full_url, body=json.loads(request.data), timeout=timeout)
        return FakeResponse(b'{"ok": true}')

    monkeypatch.setattr(telegram_alert.urllib.request, "urlopen", fake_urlopen)
    make_telegram("123:SECRET", "42")("Hello")
    assert seen["url"] == "https://api.telegram.org/bot123:SECRET/sendMessage"
    assert seen["body"] == {"chat_id": "42", "text": "Hello"}
    assert seen["timeout"] <= 5


def test_make_telegram_errors_never_show_the_token(monkeypatch):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

    monkeypatch.setattr(telegram_alert.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError) as caught:
        make_telegram("123:SECRET", "42")("Hello")
    assert "401" in str(caught.value) and "SECRET" not in str(caught.value)
