"""The planner prompt stays small; split-out sections live in on-demand skills the prompt points to."""
from pathlib import Path

ROLE = Path(__file__).resolve().parent.parent / "blast/fleets/coding/roles/planner"
SPLIT = ["guide-answer", "plan-dag", "recovery"]


def test_prompt_size_budget():
    assert len((ROLE / "prompt.md").read_bytes()) <= 6500


def test_split_skills_have_frontmatter_and_prompt_pointer():
    prompt = (ROLE / "prompt.md").read_text()
    for name in SPLIT:
        text = (ROLE / "skills" / name / "SKILL.md").read_text()
        head = text.split("---")[1]
        assert f"name: {name}" in head and "description:" in head
        assert f"blast:{name}" in prompt
