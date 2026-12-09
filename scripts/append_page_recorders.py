from __future__ import annotations

from pathlib import Path

PAGES_DIR = Path("pages")
MARKER = "end_of_page_auto_record("
SKIP_FILES: set[str] = {
    # Add filenames here if you want to skip specific pages, e.g.:
    # "App_And_Profit_Analyser.py",
}


def _human_page_label(py_file: Path) -> str:
    stem = py_file.stem
    # Strip leading numeric prefix like "0001_" or "0002_" if present
    parts = stem.split("_", 1)
    if len(parts) == 2 and parts[0].isdigit():
        stem = parts[1]
    return stem.replace("_", " ").strip()


def append_recorders(pages_dir: Path = PAGES_DIR, dry_run: bool = False) -> None:
    if not pages_dir.exists():
        print(f"Directory not found: {pages_dir}")
        return

    py_files = sorted(pages_dir.glob("*.py"))
    updated_count = 0

    for py_file in py_files:
        if py_file.name in SKIP_FILES:
            print(f"[SKIP] {py_file.name} (in SKIP_FILES)")
            continue

        content = py_file.read_text(encoding="utf-8")
        tail = content[-400:] if len(content) > 400 else content
        if MARKER in tail:
            print(f"[OK]   {py_file.name} already has {MARKER}")
            continue

        label = _human_page_label(py_file)
        snippet = (
            "\n\nfrom utils.auto_end_recorder import end_of_page_auto_record\n"
            f'end_of_page_auto_record("{label}")\n'
        )

        if dry_run:
            print(f"[DRY]  Would append to {py_file.name} with label '{label}'")
        else:
            new_content = content.rstrip() + snippet
            py_file.write_text(new_content, encoding="utf-8")
            updated_count += 1
            print(f"[DONE] Appended recorder to {py_file.name} -> '{label}'")

    print(f"\nFinished. Files updated: {updated_count} / {len(py_files)}")


if __name__ == "__main__":
    # Set dry_run=True first to preview changes without modifying files
    append_recorders(dry_run=False)
