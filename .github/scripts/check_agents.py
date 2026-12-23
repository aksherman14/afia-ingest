"""Checks that the agent team is complete and documented. Standard library only.

  * every agent or skill has a name that matches its file, and a description that says when to use it
  * every agent file states its job, steps, limits and hand-off
  * every agent is linked from the README, and every relative link in the docs resolves
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
SECTIONS = ("## Job", "## Steps", "## Limits", "## Hands off")
problems = []


def front(path):
    m = re.match(r"---\n(.*?)\n---\n", path.read_text(encoding="utf-8"), re.S)
    if not m:
        return {}
    return dict(re.findall(r"^([\w-]+):[ \t]*(.*)$", m.group(1), re.M))


readme = (ROOT / "README.md").read_text(encoding="utf-8")
agents = sorted((ROOT / ".claude/agents").glob("*.md"))
skills = sorted((ROOT / ".claude/skills").glob("*/SKILL.md"))
for path, expected in [(p, p.stem) for p in agents] + [(p, p.parent.name) for p in skills]:
    rel = path.relative_to(ROOT).as_posix()
    meta = front(path)
    if meta.get("name") != expected:
        problems.append(f"{rel}: name should be '{expected}'")
    if not meta.get("description"):
        problems.append(f"{rel}: no description")
    if path in agents:
        problems += [f"{rel}: missing '{s}'" for s in SECTIONS if s not in path.read_text(encoding="utf-8")]
    if rel not in readme:
        problems.append(f"{rel}: not linked from README.md")

docs = [ROOT / "README.md", *(ROOT / "docs").glob("*.md"), *(ROOT / "agents").glob("*.md"), *agents]
for doc in docs:
    text = re.sub(r"```.*?```", "", doc.read_text(encoding="utf-8"), flags=re.S)
    for link in re.findall(r"\]\(([^)\s]+)\)", text):
        target = link.split("#")[0]
        if target and not re.match(r"[a-z]+:", target) and not (doc.parent / target).exists():
            problems.append(f"{doc.relative_to(ROOT).as_posix()}: broken link {link}")

if not agents and not skills:
    problems.append("no agents found")
print("\n".join(problems) or f"{len(agents) + len(skills)} agents checked, all documented")
sys.exit(bool(problems))
