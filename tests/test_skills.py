import pytest

from open_terminal.utils.skills import parse_skill_frontmatter


@pytest.mark.parametrize(
    "indicator", [">", ">-", ">+", ">2", ">-2", ">2-", ">- # comment"]
)
def test_parse_skill_frontmatter_folded_block_scalars(indicator: str) -> None:
    text = (
        f"---\n"
        f"name: demo\n"
        f"description: {indicator}\n"
        f"  Deploy the site.\n"
        f"  Use when the user asks to ship.\n"
        f"---\n"
        f"Body content.\n"
    )
    frontmatter, body = parse_skill_frontmatter(text)
    assert frontmatter == {
        "name": "demo",
        "description": "Deploy the site. Use when the user asks to ship.",
    }
    assert body == "Body content."


@pytest.mark.parametrize(
    "indicator", ["|", "|-", "|+", "|2", "|-2", "|2+", "|- # comment"]
)
def test_parse_skill_frontmatter_literal_block_scalars(indicator: str) -> None:
    text = (
        f"---\n"
        f"name: demo\n"
        f"description: {indicator}\n"
        f"  First line.\n"
        f"  Second line.\n"
        f"license: MIT\n"
        f"---\n"
        f"# Heading\n"
    )
    frontmatter, body = parse_skill_frontmatter(text)
    assert frontmatter == {
        "name": "demo",
        "description": "First line.\nSecond line.",
        "license": "MIT",
    }
    assert body == "# Heading"


def test_parse_skill_frontmatter_block_scalar_preserves_paragraph_breaks() -> None:
    text = (
        "---\n"
        "name: orca-cli\n"
        "description: >-\n"
        "  First sentence.\n"
        "  Second sentence.\n"
        "\n"
        "  Second paragraph: with colon.\n"
        "author: team\n"
        "---\n"
        "Body.\n"
    )
    frontmatter, body = parse_skill_frontmatter(text)
    assert frontmatter == {
        "name": "orca-cli",
        "description": "First sentence. Second sentence.\nSecond paragraph: with colon.",
        "author": "team",
    }
    assert body == "Body."


def test_parse_skill_frontmatter_plain_value_starting_with_bracket() -> None:
    text = (
        "---\nname: threshold\ndescription: > 5 items triggers batch mode\n---\nBody.\n"
    )
    frontmatter, body = parse_skill_frontmatter(text)
    assert frontmatter["description"] == "> 5 items triggers batch mode"
    assert body == "Body."
