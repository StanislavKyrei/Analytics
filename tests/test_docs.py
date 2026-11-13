"""Guards that keep CLAUDE.md files and docs/ in step with the code.

No database and no network: the tests only read files of the repository.
"""

import re
from fnmatch import fnmatch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Top-level folders whose files are referenced from the documentation.
PATH_ROOTS = ("core", "web", "worker", "mcp_server", "tests", "ops", "docs", "prompts")

# Folders that must have their own CLAUDE.md (core subpackages are added below).
DOCUMENTED_FOLDERS = ("core", "web", "worker", "mcp_server", "tests", "ops", "prompts", "docs")

# Paths used in the documentation as an example, not as a reference to a real file.
EXAMPLE_PATHS = {"tests/test_x.py"}

# A path is a template, not a file, when it contains one of these.
TEMPLATE_MARKS = ("<", "*", "NNNN")

PATH_RE = re.compile(
    r"`((?:" + "|".join(PATH_ROOTS) + r")/[\w./<>*-]+\.[a-z]{1,5})(?:::[\w\[\]:.-]+)?`"
)
MIGRATION_RE = re.compile(r"`(\d{4}_\w+\.py)`")
TEST_FILE_RE = re.compile(r"`(test_[\w*]+\.py)`")
HEADING_RE = re.compile(r"^## (.+)$", re.MULTILINE)


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def claude_files() -> list[Path]:
    files = [ROOT / "CLAUDE.md"]
    for folder in PATH_ROOTS:
        files.extend(sorted((ROOT / folder).rglob("CLAUDE.md")))
    return files


def checked_documents() -> list[Path]:
    extra = ("docs/ARCHITECTURE.md", "docs/RECIPES.md", "docs/README.md")
    return claude_files() + [ROOT / name for name in extra]


def referenced_paths(text: str) -> set[str]:
    found = set(PATH_RE.findall(text))
    return {
        path
        for path in found
        if path not in EXAMPLE_PATHS and not any(mark in path for mark in TEMPLATE_MARKS)
    }


def section(text: str, heading: str) -> str:
    """Text of the `## heading` section up to the next `## ` heading."""
    start = text.index(f"## {heading}\n")
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def migration_files() -> list[str]:
    folder = ROOT / "core" / "db" / "migrations" / "versions"
    return sorted(f.name for f in folder.glob("[0-9][0-9][0-9][0-9]_*.py"))


def test_referenced_paths_skip_templates_and_examples():
    text = (
        "`core/config.py` `tests/test_web_*.py` `docs/requests/<ID>.md` "
        "`core/db/migrations/versions/NNNN_<что>.py` `tests/test_x.py` "
        "`tests/test_bot.py::test_send_message` `docker compose exec web pytest tests/a.py`"
    )
    assert referenced_paths(text) == {"core/config.py", "tests/test_bot.py"}


def test_paths_in_documentation_exist():
    documents = checked_documents()
    assert len(documents) > 4
    missing = []
    for document in documents:
        for path in sorted(referenced_paths(document.read_text(encoding="utf-8"))):
            if not (ROOT / path).is_file():
                missing.append(f"{document.relative_to(ROOT).as_posix()}: {path}")
    assert missing == []


def test_test_files_named_without_folder_exist():
    files = {f.name for f in (ROOT / "tests").glob("test_*.py")}
    missing = []
    for document in checked_documents():
        text = document.read_text(encoding="utf-8")
        for name in sorted(set(TEST_FILE_RE.findall(text))):
            if "*" not in name and name not in files and f"tests/{name}" not in EXAMPLE_PATHS:
                missing.append(f"{document.relative_to(ROOT).as_posix()}: {name}")
    assert missing == []


def test_every_documented_folder_has_claude_md():
    core_packages = sorted(
        f"core/{d.name}"
        for d in (ROOT / "core").iterdir()
        if d.is_dir() and (d / "__init__.py").is_file()
    )
    assert core_packages
    folders = [*DOCUMENTED_FOLDERS, *core_packages]
    missing = [folder for folder in folders if not (ROOT / folder / "CLAUDE.md").is_file()]
    assert missing == []


def test_last_migration_is_named_in_db_claude_md():
    latest = migration_files()[-1]
    assert f"последний `{latest}`" in read("core/db/CLAUDE.md")


def test_architecture_lists_every_migration():
    files = migration_files()
    text = section(read("docs/ARCHITECTURE.md"), "Миграции")
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    listed = sorted(name for line in rows for name in MIGRATION_RE.findall(line))
    assert listed == files
    assert f"`{files[0][:4]}` → `{files[-1][:4]}`" in text


def test_every_test_file_is_in_the_module_table():
    table = [line for line in read("tests/CLAUDE.md").splitlines() if line.startswith("| ")]
    patterns = sorted({name for line in table for name in TEST_FILE_RE.findall(line)})
    files = sorted(f.name for f in (ROOT / "tests").glob("test_*.py"))
    assert patterns and files
    uncovered = [name for name in files if not any(fnmatch(name, p) for p in patterns)]
    assert uncovered == []
    stale = [p for p in patterns if not any(fnmatch(name, p) for name in files)]
    assert stale == []


def test_architecture_sections_named_in_root_claude_md_exist():
    lines = [
        line
        for line in read("CLAUDE.md").splitlines()
        if line.startswith("- `docs/ARCHITECTURE.md`") and "Разделы:" in line
    ]
    assert len(lines) == 1
    named = re.findall(r"«([^»]+)»", lines[0].split("Разделы:", 1)[1])
    assert named
    headings = set(HEADING_RE.findall(read("docs/ARCHITECTURE.md")))
    assert [name for name in named if name not in headings] == []
