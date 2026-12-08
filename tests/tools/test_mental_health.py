import pytest

from mhagent.tools.mental_health import (
    get_cbt_template,
    get_cbt_template_detail,
    knowledge_topics,
    list_cbt_templates,
    pick_knowledge,
)

TEMPLATES = ["thought_record", "distortion_check", "behavioral_activation", "problem_solving"]


@pytest.mark.parametrize("template_id", TEMPLATES)
def test_cbt_templates(template_id):
    fields = get_cbt_template(template_id)
    assert isinstance(fields, list) and fields
    detail = get_cbt_template_detail(template_id)
    assert detail["name"]
    assert detail["summary"]


def test_unknown_ids():
    with pytest.raises(KeyError):
        get_cbt_template("unknown")


def test_knowledge():
    topics = knowledge_topics()
    assert len(topics) >= 4
    total = 0
    for topic in topics:
        items = pick_knowledge(topic)
        assert items
        for item in items:
            assert item["title"] and item["body"] and item["source"]
            total += 1
    assert 15 <= total <= 20
    assert pick_knowledge("unknown") == []
