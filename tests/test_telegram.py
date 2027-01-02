"""Tests of the Telegram alert (Ned's rule, 21 Dec 2026): only leads at or above a score the client chooses
get a Telegram message, with the name, the score and the top reason. Fake senders only: no real Telegram call."""
import json
import sqlite3
import urllib.error
from datetime import timedelta

import pytest

import telegram_alert
from db import Database
from engine import handle_message, mark_called, minutes_to_call, run_telegram_repeats, start_lead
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


# ---------- Ned's next step (23 Dec 2026): not marked as called in 10 minutes -> the alert comes again ----------
def sent_at(db, lead_id):
    return db.get_lead(lead_id)["telegram_alert_at"]


def test_alert_repeats_after_10_minutes_when_nobody_called(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    start = sent_at(db, lead_id)
    assert start is not None
    assert run_telegram_repeats(db, CONFIG, start + timedelta(minutes=9), telegram) == 0
    assert run_telegram_repeats(db, CONFIG, start + timedelta(minutes=10), telegram) == 1
    assert len(telegram.texts) == 2
    assert telegram.texts[1].startswith("⏰ Not called yet (10 min)")
    assert "Omar" in telegram.texts[1] and "Sara" in telegram.texts[1] and "+971501234567" in telegram.texts[1]
    assert "telegram_repeat" in events(db, lead_id)


def test_marked_as_called_stops_the_repeats(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    start = sent_at(db, lead_id)
    mark_called(db, lead_id, start + timedelta(minutes=4))
    assert run_telegram_repeats(db, CONFIG, start + timedelta(minutes=30), telegram) == 0
    assert len(telegram.texts) == 1
    assert "lead_called" in events(db, lead_id)


def test_repeats_stop_after_the_maximum(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    start = sent_at(db, lead_id)
    for minutes in (10, 20, 30, 40, 50):
        run_telegram_repeats(db, CONFIG, start + timedelta(minutes=minutes), telegram)
    assert len(telegram.texts) == 1 + CONFIG["telegram"]["max_repeats"]


def test_a_late_check_sends_one_catch_up_alert_not_a_burst(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    start = sent_at(db, lead_id)
    assert run_telegram_repeats(db, CONFIG, start + timedelta(hours=2), telegram) == 1
    assert run_telegram_repeats(db, CONFIG, start + timedelta(hours=3), telegram) == 0
    assert len(telegram.texts) == 2


def test_two_checks_at_the_same_moment_send_only_one_repeat(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    later = sent_at(db, lead_id) + timedelta(minutes=10)
    run_telegram_repeats(db, CONFIG, later, telegram)       # the page check
    run_telegram_repeats(db, CONFIG, later, telegram)       # the background check, same minute
    assert len(telegram.texts) == 2


def test_a_failed_repeat_is_logged_and_not_retried_in_a_loop(db):
    lead_id, _ = hot_lead(db, FakeTelegram())
    start = sent_at(db, lead_id)
    broken = FakeTelegram(error=RuntimeError("Telegram failed: HTTP 502"))
    assert run_telegram_repeats(db, CONFIG, start + timedelta(minutes=10), broken) == 0
    assert run_telegram_repeats(db, CONFIG, start + timedelta(minutes=11), broken) == 0
    assert len(broken.texts) == 1
    assert "telegram_failed" in events(db, lead_id)


def test_no_repeat_without_a_first_alert_or_without_telegram(db):
    lead_id, _ = hot_lead(db, None)                         # no Telegram set up: no first alert
    assert sent_at(db, lead_id) is None
    telegram = FakeTelegram()
    assert run_telegram_repeats(db, CONFIG, db.now() + timedelta(hours=1), telegram) == 0
    assert run_telegram_repeats(db, CONFIG, db.now() + timedelta(hours=1), None) == 0
    assert telegram.texts == []


def test_an_old_database_gets_the_new_columns(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, client TEXT, phone TEXT, source TEXT, "
                "created_at TEXT, fields TEXT DEFAULT '{}', score INTEGER DEFAULT 0, tier TEXT DEFAULT 'NEW', "
                "stage TEXT DEFAULT 'New', agent TEXT, language TEXT DEFAULT 'en', first_reply_seconds REAL, "
                "last_inbound_at TEXT, followups_sent INTEGER DEFAULT 0, offered_slots TEXT DEFAULT '[]', "
                "viewing_at TEXT, booked_at TEXT, reminder_sent INTEGER DEFAULT 0, UNIQUE (client, phone))")
    old.execute("INSERT INTO leads (client, phone, source, created_at) VALUES ('X', '+971500000001', 'WhatsApp', "
                "'2026-12-20T10:00:00+04:00')")
    old.commit()
    old.close()
    db = Database(path)
    lead = db.get_lead(1)
    assert lead["phone"] == "+971500000001"                 # the old lead is still there
    assert lead["telegram_alert_at"] is None and lead["called_at"] is None and lead["telegram_repeats"] == 0


# ---------- Ned's idea (2 Jan 2027): minutes from the first alert to the call ----------
def test_minutes_to_call_stop_when_the_agent_calls(db):
    telegram = FakeTelegram()
    lead_id, _ = hot_lead(db, telegram)
    start = sent_at(db, lead_id)
    assert minutes_to_call(db.get_lead(lead_id), start + timedelta(minutes=3)) == 3
    run_telegram_repeats(db, CONFIG, start + timedelta(minutes=10), telegram)      # a repeat must not restart the clock
    mark_called(db, lead_id, start + timedelta(minutes=12, seconds=40))
    assert minutes_to_call(db.get_lead(lead_id), start + timedelta(hours=5)) == 12


def test_minutes_to_call_is_none_without_an_alert():
    assert minutes_to_call({"telegram_alert_at": None, "called_at": None}, None) is None
