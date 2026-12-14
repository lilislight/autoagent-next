"""Discover local Skills, render a catalog, and read resources directly in Python."""

from pathlib import Path
from tempfile import TemporaryDirectory

from autoagent.agent.skills import (
    DirectorySkill,
    Skill,
    discover_skills,
    render_skill_catalog,
)


def build_instructions(skill: Skill) -> str:
    """Compose instructions from any Skill implementation without tools or an LLM."""
    return skill.read() + "\n" + skill.read_text("references/rules.md")


def main() -> None:
    with TemporaryDirectory() as temp:
        root = Path(temp) / "skills"
        skill_dir = root / "finance-analysis"
        (skill_dir / "references").mkdir(parents=True)
        (skill_dir / "assets").mkdir()
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: finance-analysis\n"
            "description: Analyze quarterly finance reports.\n"
            "metadata:\n"
            "  owner: finance-team\n"
            "---\n"
            "# Finance Analysis\n\nSummarize revenue and costs.\n",
            encoding="utf-8",
        )
        (skill_dir / "references" / "rules.md").write_text(
            "Always cite the source table.\n", encoding="utf-8"
        )
        (skill_dir / "assets" / "template.json").write_text(
            '{"sections": ["revenue", "costs"]}', encoding="utf-8"
        )
        (root / "notes.txt").write_text("not a skill", encoding="utf-8")

        skills = discover_skills([root])
        print("discovered:", [skill.name for skill in skills])
        print(render_skill_catalog(skills))

        skill = DirectorySkill(skill_dir)
        print("metadata:", skill.metadata.model_dump_json())
        print("resources:", skill.list_resources())
        print("template:", skill.read_text("assets/template.json"))
        print("instructions:")
        print(build_instructions(skill))


if __name__ == "__main__":
    main()
