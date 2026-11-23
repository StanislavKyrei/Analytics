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
ARCH_DIR = "docs/architecture"
# The migrations topic keeps a table row only for this many latest migrations.
LATEST_MIGRATIONS_LISTED = 3

# Size and form budgets of the agent documentation.
CLAUDE_MD_MAX_BYTES = 6144
CLAUDE_MD_TOTAL_MAX_BYTES = 46080
DOC_LINE_MAX_CHARS = 300

# Top-level folders never searched for CLAUDE.md: secrets and backups are not read at all.
SKIPPED_TOP_DIRS = {"secrets", "backups"}

CYRILLIC_RE = re.compile(r"[Ѐ-ӿ]")


def read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def claude_files() -> list[Path]:
    """Root CLAUDE.md and every CLAUDE.md below a visible top-level folder."""
    files = [ROOT / "CLAUDE.md"]
    for folder in sorted(ROOT.iterdir()):
        if not folder.is_dir() or folder.name.startswith(".") or folder.name in SKIPPED_TOP_DIRS:
            continue
        files.extend(sorted(folder.rglob("CLAUDE.md")))
    return files


def headings(text: str) -> list[tuple[int, str]]:
    """Markdown heading lines (1-based number, text), skipping fenced code blocks."""
    found = []
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and line.startswith("#"):
            found.append((number, line))
    return found


def rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def checked_documents() -> list[Path]:
    extra = ("docs/RECIPES.md", "docs/README.md")
    topics = sorted((ROOT / ARCH_DIR).glob("*.md"))
    return claude_files() + topics + [ROOT / name for name in extra]


def referenced_paths(text: str) -> set[str]:
    found = set(PATH_RE.findall(text))
    return {
        path
        for path in found
        if path not in EXAMPLE_PATHS and not any(mark in path for mark in TEMPLATE_MARKS)
    }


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


def test_last_migration_is_named_in_migrations_claude_md():
    latest = migration_files()[-1]
    assert f"Latest migration: `{latest}`" in read("core/db/migrations/CLAUDE.md")


def test_architecture_lists_latest_migrations():
    files = migration_files()
    text = read(f"{ARCH_DIR}/migrations.md")
    rows = [line for line in text.splitlines() if line.startswith("| ")]
    listed = sorted(name for line in rows for name in MIGRATION_RE.findall(line))
    assert listed == files[-LATEST_MIGRATIONS_LISTED:]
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


def test_architecture_contents_links_every_topic():
    contents = read(f"{ARCH_DIR}/README.md")
    linked = sorted(p for p in referenced_paths(contents) if p.startswith(f"{ARCH_DIR}/"))
    topics = sorted(
        f"{ARCH_DIR}/{f.name}" for f in (ROOT / ARCH_DIR).glob("*.md") if f.name != "README.md"
    )
    assert topics
    assert [path for path in topics if path not in linked] == []
    assert [path for path in linked if not (ROOT / path).is_file()] == []


def test_headings_skip_fenced_code():
    text = "# Title\ntext\n```\n# comment in code\n```\n## Section\n #not a heading"
    assert headings(text) == [(1, "# Title"), (6, "## Section")]


def test_checked_documents_cover_every_claude_md():
    checked = {rel(path) for path in checked_documents()}
    for name in (
        "CLAUDE.md",
        "core/db/migrations/CLAUDE.md",
        "web/routes/CLAUDE.md",
        "web/templates/CLAUDE.md",
        f"{ARCH_DIR}/README.md",
        "docs/RECIPES.md",
    ):
        assert name in checked
    assert not any(name.split("/")[0] in SKIPPED_TOP_DIRS for name in checked)


def test_each_claude_md_fits_its_budget():
    files = claude_files()
    sizes = {rel(path): path.stat().st_size for path in files}
    too_big = [f"{name}: {size} B" for name, size in sizes.items() if size > CLAUDE_MD_MAX_BYTES]
    assert too_big == []
    assert sum(sizes.values()) <= CLAUDE_MD_TOTAL_MAX_BYTES, sorted(
        sizes.items(), key=lambda item: -item[1]
    )


def test_doc_lines_are_short():
    documents = claude_files() + sorted((ROOT / ARCH_DIR).glob("*.md"))
    long_lines = [
        f"{rel(document)}:{number}: {len(line)} chars"
        for document in documents
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), 1)
        if len(line) > DOC_LINE_MAX_CHARS
    ]
    assert long_lines == []


def test_doc_headings_are_english():
    documents = claude_files() + sorted((ROOT / ARCH_DIR).glob("*.md"))
    documents.append(ROOT / "docs/RECIPES.md")
    cyrillic = [
        f"{rel(document)}:{number}: {line}"
        for document in documents
        for number, line in headings(document.read_text(encoding="utf-8"))
        if CYRILLIC_RE.search(line)
    ]
    assert cyrillic == []


def compose_service(name: str) -> str:
    """Text of one service block of docker-compose.yml (from `  name:` to the next service)."""
    lines = read("docker-compose.yml").splitlines()
    start = lines.index(f"  {name}:")
    block = []
    for line in lines[start + 1 :]:
        if re.match(r"  [\w#]", line):
            break
        block.append(line)
    return "\n".join(block)


def test_worker_healthcheck_checks_both_heartbeats():
    worker = compose_service("worker")
    test_line = next(line for line in worker.splitlines() if "os.path.getmtime(" in line)
    assert "'/tmp/heartbeat'" in test_line
    assert "'/tmp/heartbeat-collect'" in test_line
    assert "< 1800" in test_line
    assert "stop_grace_period: 150s" in worker
