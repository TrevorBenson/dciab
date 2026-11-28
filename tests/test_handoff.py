"""Handoff tasks and reports follow handoff/README.md."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
HANDOFF = ROOT / "handoff"
NAME = re.compile(r"(\d{4})-[a-z0-9-]+\.md")


def front_matter(path):
    text = path.read_text()
    assert text.startswith("---\n"), f"{path.name}: no front matter"
    return yaml.safe_load(text.split("---\n", 2)[1])


def tasks():
    return sorted((HANDOFF / "tasks").glob("*.md"))


def test_task_files_follow_the_protocol():
    ids = set()
    for path in tasks():
        m = NAME.fullmatch(path.name)
        assert m, f"{path.name}: name must be NNNN-<slug>.md"
        fm = front_matter(path)
        assert fm["id"] == m.group(1), f"{path.name}: id must be the quoted string {m.group(1)!r}"
        assert fm["id"] not in ids, f"duplicate task id {fm['id']}"
        ids.add(fm["id"])
        assert fm["status"] in {"open", "in-progress", "done", "blocked"}, path.name
        assert fm["runner"] == "workstation", path.name
        assert fm["report"] == f"handoff/reports/{path.name}", f"{path.name}: report path must match"
        for f in fm.get("may_change") or []:
            assert not f.startswith("handoff/"), f"{path.name}: handoff/ is always allowed"
            assert (ROOT / f).exists(), f"{path.name}: may_change names a missing file {f}"
        for section in ("## Goal", "## Needs", "## Steps", "## Stop and ask", "## Report"):
            assert section in path.read_text(), f"{path.name}: missing {section}"
    assert ids, "no tasks"


def archived_ids():
    """Task ids listed under "Finished and retired tasks" in handoff/README.md."""
    text = (HANDOFF / "README.md").read_text()
    section = text.split("## Finished and retired tasks", 1)[1].split("\n## ", 1)[0]
    return set(re.findall(r"^\| (\d{4}) ", section, re.MULTILINE))


def test_task_dependencies_exist():
    ids = {front_matter(p)["id"] for p in tasks()}
    archived = archived_ids()
    for path in tasks():
        for dep in front_matter(path).get("depends") or []:
            assert dep in ids | archived, f"{path.name}: depends on unknown task {dep}"


def test_archived_task_ids_are_not_reused():
    archived = archived_ids()
    assert archived, "no archived tasks listed in handoff/README.md"
    for path in tasks():
        assert front_matter(path)["id"] not in archived, f"{path.name}: task id is archived; ids are never reused"


def test_reports_match_a_task_and_finished_tasks_have_reports():
    task_names = {p.name for p in tasks()}
    for path in (HANDOFF / "reports").glob("*.md"):
        if path.name == "README.md":
            continue
        assert path.name in task_names, f"report {path.name} has no task"
        fm = front_matter(path)
        assert fm["id"] == path.name[:4], f"report {path.name}: id must be {path.name[:4]!r}"
        assert fm["result"] in {"pass", "fail", "partial", "blocked"}, path.name
    for path in tasks():
        if front_matter(path)["status"] in {"done", "blocked"}:
            assert (HANDOFF / "reports" / path.name).exists(), f"{path.name} is finished but has no report"


def test_attachments_stay_small():
    for folder in (HANDOFF / "reports").iterdir():
        if folder.is_dir():
            total = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            assert total < 200_000, f"{folder.name}: attachments total {total} bytes, over 200 KB"
