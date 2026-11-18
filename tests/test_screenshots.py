"""Screenshots: which image refs are trusted, and how the vision reading steers the answer."""
from backend import answer, poller

HOSTED = ("https://graph.microsoft.com/v1.0/teams/t1/channels/19:c@thread.tacv2/messages/171/"
          "hostedContents/aWQ9eA==/$value")


def test_pasted_image_from_graph_is_kept():
    msg = {"body": {"content": f'<p>see</p><img src="{HOSTED}" alt="image">'}}
    refs = poller._image_refs(msg)
    assert refs == [{"url": HOSTED, "source": "pasted", "name": None}]


def test_foreign_or_non_hosted_urls_are_dropped():
    msg = {"body": {"content": '<img src="https://evil.example/x.png">'
                               '<img src="https://graph.microsoft.com/v1.0/me/messages">'}}
    assert poller._image_refs(msg) == []


def test_sharepoint_image_attachment_goes_through_graph_shares():
    msg = {"body": {"content": ""}, "attachments": [
        {"contentType": "reference", "name": "err.png",
         "contentUrl": "https://example.sharepoint.com/sites/x/Shared%20Documents/err.png"},
        {"contentType": "reference", "name": "doc.pdf",
         "contentUrl": "https://example.sharepoint.com/sites/x/doc.pdf"},
        {"contentType": "reference", "name": "x.png", "contentUrl": "https://evil.example/x.png"}]}
    refs = poller._image_refs(msg)
    assert len(refs) == 1 and refs[0]["source"] == "attached"
    assert refs[0]["url"].startswith("https://graph.microsoft.com/v1.0/shares/u!")


def test_at_most_three_images():
    msg = {"body": {"content": "".join(f'<img src="{HOSTED.replace("aWQ9eA==", str(i))}">' for i in range(5))}}
    assert len(poller._image_refs(msg)) == 3


def test_parse_vision_tolerates_prose_and_normalises():
    raw = 'Here: {"summary": "Cron page", "errors": ["job failed: denied"], "search_terms": ["cron"], "relevant": true} done'
    v = answer._parse_vision(raw)
    assert v["summary"] == "Cron page" and v["errors"] == ["job failed: denied"] and v["relevant"] is True
    assert answer._parse_vision("no json") is None


def test_search_query_adds_screen_errors_and_terms_only_when_relevant():
    v = {"screen": "Schedule page", "errors": ["policy denied"], "search_terms": ["cron", "timezone"], "relevant": True}
    q = answer._search_query("Why?", v)
    assert q.startswith("Why?") and "policy denied" in q and "timezone" in q
    assert answer._search_query("Why?", {**v, "relevant": False}) == "Why?"
    assert answer._search_query("Why?", None) == "Why?"


def test_task_lists_screenshots_and_reading():
    v = {"summary": "An error dialog", "screen": "Apps", "visible_text": "E42", "errors": ["E42"],
         "version": "", "relevant": True}
    task = answer._build_task("kirocrew", "0.9.0", None, "q?", [], [], vision=v, image_paths=["/x/1.png"])
    assert "SCREENSHOTS (1" in task and "An error dialog" in task and "file: /x/1.png" in task
    assert "SCREENSHOTS" not in answer._build_task("kirocrew", "0.9.0", None, "q?", [])
