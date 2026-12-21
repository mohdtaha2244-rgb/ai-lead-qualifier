"""Telegram alert for the best leads (mentor Ned's rule, 21 Dec 2026).

Only leads at or above a score the client chooses (rules file: "telegram": {"min_score": ...}) get a
Telegram message, with the name, the score and the top reason, so the agent knows who to call without
opening anything. The token and chat id come from the app's secrets; they are never written to the log."""
import json
import urllib.error
import urllib.request


def top_reason(reasons):
    """The rule that earned the most points for this lead."""
    earned = [r for r in reasons if r["points"] > 0]
    return max(earned, key=lambda r: r["points"])["reason"] if earned else "No rule passed yet"


def alert_text(lead, details, score, reasons, agent):
    return ("🔥 HOT lead: %s\nScore: %d/100\nTop reason: %s\nAgent: %s\nPhone: %s\nSource: %s"
            % (details.get("name") or "No name yet", score, top_reason(reasons), agent, lead["phone"], lead["source"]))


def make_telegram(token, chat_id, timeout=5):
    """Returns send(text). It raises RuntimeError on failure, with a message that never contains the token."""
    url = "https://api.telegram.org/bot%s/sendMessage" % token

    def send(text):
        request = urllib.request.Request(url, data=json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8"),
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                answer = json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError("Telegram failed: HTTP %d" % error.code) from None
        except Exception as error:
            raise RuntimeError("Telegram failed: %s" % type(error).__name__) from None
        if not answer.get("ok"):
            raise RuntimeError("Telegram failed: the answer was not ok")

    return send
