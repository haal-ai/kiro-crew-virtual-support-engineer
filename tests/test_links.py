"""Public "Learn more" links built from cited docs and FAQ sources."""
from backend import links, teams_post

SHA = "abc123"


def _hit(source, item, title="", text=""):
    return {"source": source, "uri": f"vse://kirocrew/{source}", "item_id": item, "title": title, "text": text}


def test_docs_and_faq_citations_become_github_links(tmp_path):
    (tmp_path / "src/kiro_crew/docs").mkdir(parents=True)
    (tmp_path / "src/kiro_crew/docs/teams-integration.md").write_text("# Teams\n")
    hits = [
        _hit("docs", "d1", "[kirocrew 0.9.0 docs] src/kiro_crew/docs/cron-and-scheduling.md — Cron Jobs > Schedule Types chunk 0"),
        _hit("docs", "d2", "[kirocrew 0.9.0 docs] docs/system-specs/modules/messaging.md — Internals"),
        _hit("faq", "f1", "[kirocrew faq] How do I connect Teams?", "A: ...\nSource: teams-integration.md"),
        _hit("codemap", "c1", "kiro_crew.teams chunk 0"),
        _hit("answers", "a1", "an approved answer"),
    ]
    cites = [f"vse://kirocrew/{h['source']}#{h['item_id']}" for h in hits]
    out = links.answer_links("kirocrew", "0.9.0", cites, hits, worktree=str(tmp_path), commit=SHA)
    base = f"https://github.com/kirodotdev/KiroCrew/blob/{SHA}/src/kiro_crew/docs/"
    assert out == [
        {"title": "Cron and scheduling: Schedule Types", "url": base + "cron-and-scheduling.md#schedule-types"},
        {"title": "Teams integration", "url": base + "teams-integration.md"},
    ]


def test_uncited_hits_and_products_without_template_give_no_link():
    hit = _hit("docs", "d1", "src/kiro_crew/docs/x.md — Y")
    assert links.answer_links("kirocrew", "0.9.0", [], [hit], commit=SHA) == []
    assert links.answer_links("other", "1.0", ["vse://other/docs#d1"], [hit]) == []
    custom = links.answer_links("other", "1.0", ["vse://kirocrew/docs#d1"], [hit],
                                template="https://wiki.example.com/{path_noext}")
    assert custom == [{"title": "X: Y", "url": "https://wiki.example.com/src/kiro_crew/docs/x#y"}]
    assert links.answer_links("other", "1.0", ["vse://kirocrew/docs#d1"], [hit], template="file:///x/{path}") == []


def test_links_section_and_clickable_html():
    sec = links.links_section([{"title": "Doc", "url": "https://example.com/a?b=1&c=2"}, {"url": "javascript:x"}])
    assert sec == "\n\nLearn more:\n- Doc: https://example.com/a?b=1&c=2"
    html = teams_post.to_html("Answer." + sec, "AI")
    assert '<a href="https://example.com/a?b=1&amp;c=2">https://example.com/a?b=1&amp;c=2</a>' in html
    assert links.links_section([]) == ""
