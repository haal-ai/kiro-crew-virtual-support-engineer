"""Teaching rules: stored per product and injected into the answer task."""
import sqlite3

from backend import answer, db



def test_rules_load_per_product_and_render():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE guidance (id INTEGER PRIMARY KEY, product TEXT, kind TEXT, subject TEXT,"
              " text TEXT, source_question_id INTEGER, created_at TEXT, active INTEGER DEFAULT 1)")
    c.execute("INSERT INTO guidance (product, kind, subject, text) VALUES ('kirocrew','avoid','Slack','organization does not use Slack')")
    c.execute("INSERT INTO guidance (product, kind, subject, active) VALUES ('kirocrew','avoid','Discord',0)")
    c.execute("INSERT INTO guidance (product, kind, subject) VALUES ('other','avoid','Webex')")
    lines = db.guidance_lines(db.load_guidance(c, "kirocrew"))
    assert lines == ["Do not mention or recommend Slack unless the question is directly about Slack. "
                     "Reason: organization does not use Slack"]


def test_task_carries_house_rules_only_when_present():
    with_rules = answer._build_task("kirocrew", "0.9.0", None, "q?", [], ["Do not mention Slack."])
    assert "HOUSE RULES" in with_rules and "- Do not mention Slack." in with_rules
    assert "HOUSE RULES" not in answer._build_task("kirocrew", "0.9.0", None, "q?", [])
