# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""Fail on any file in this repo that does not open with the licence header.

    python tools/check_spdx_headers.py

Every file git knows about, or would add -- tracked, plus untracked files that
`.gitignore` does not exclude -- is put in exactly one of these classes:

* a type that can carry a comment, which must open with `HEADER` rendered in
  that type's comment style, character for character;
* a type that cannot, listed in `EXCLUDED` with the reason, or one particular
  file that must not carry it, listed by its full path in `EXCLUDED_PATHS`;
* a generated file, which `.gitattributes` marks `linguist-generated`: what it
  says is its generator's business, and the generator lives with it, so a
  gate that adds one does not have to edit this file;
* anything else, which fails as unclassified. A new file type is a decision
  somebody makes here, not a file the check quietly skips.

The comparison is literal. There is one header and one spelling of it per
comment style, and a near miss -- another owner, a year, `//` instead of `#` --
is a failure. The only latitude is what git and editors introduce on their
own: CRLF line endings are read as LF, so a Windows checkout passes, and a
`#!` line may come first, because a script that has one has to.

Standard library only, and no shell: the unit suite runs it on Windows.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

# The header, once. Every rendering below is built from these lines.
HEADER = (
    "Copyright Advanced Micro Devices, Inc.",
    "",
    "SPDX-License-Identifier: MIT",
)

# Comment styles, by how a type writes them.
HASH = "hash"
HTML = "html"

# Commentable types, by suffix and, for files with none, by exact name.
SUFFIX_STYLES = {
    ".py": HASH,
    ".sh": HASH,
    ".toml": HASH,
    ".yaml": HASH,
    ".yml": HASH,
    ".md": HTML,
}
NAME_STYLES = {
    ".gitattributes": HASH,
    ".gitignore": HASH,
    "CODEOWNERS": HASH,
}

# Types that cannot carry the header, each with the reason. Adding one here is
# deliberately visible: the unit suite pins this table and the next.
EXCLUDED = {
    ".json": "JSON has no comment syntax.",
    ".jsonl": "JSON Lines has no comment syntax.",
    ".png": "Binary image.",
}

# Single files that must not carry it, by path from the repo root -- never by
# bare name, so a file of the same name elsewhere is still checked.
EXCLUDED_PATHS = {
    "LICENSE": "The licence text itself; a header would amend it.",
}


def render(style: str) -> str:
    """The header as a file of `style` must open with, LF line endings."""
    if style == HASH:
        return "".join(f"# {line}\n" if line else "#\n" for line in HEADER)
    if style == HTML:
        return "<!--\n" + "".join(f"{line}\n" for line in HEADER) + "-->\n"
    raise ValueError(f"unknown comment style {style!r}")


def classify(path: str) -> tuple[str, str]:
    """`("check", style)`, `("excluded", reason)` or `("unknown", "")`."""
    if path in EXCLUDED_PATHS:
        return "excluded", EXCLUDED_PATHS[path]
    pure = PurePosixPath(path)
    if pure.name in NAME_STYLES:
        return "check", NAME_STYLES[pure.name]
    suffix = pure.suffix.lower()
    if suffix in SUFFIX_STYLES:
        return "check", SUFFIX_STYLES[suffix]
    if suffix in EXCLUDED:
        return "excluded", EXCLUDED[suffix]
    return "unknown", ""


def header_problem(text: str, style: str) -> str | None:
    """Why `text` does not open with the header for `style`, or None."""
    text = text.replace("\r\n", "\n")
    if text.startswith("\ufeff"):
        return "starts with a byte-order mark"
    if style == HASH and text.startswith("#!"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
    expected = render(style)
    if text.startswith(expected):
        return None
    if HEADER[-1] in text[: len(expected) * 4]:
        return "has the SPDX line, but not as the exact header at the top"
    return "missing the header"


class GitError(Exception):
    """git could not list the files, so nothing was checked."""


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    done = subprocess.run(
        ["git", "-C", str(root), *args], input=stdin, capture_output=True
    )
    if done.returncode != 0:
        raise GitError(done.stderr.decode("utf-8", "replace").strip() or f"git {args[0]} failed")
    return done.stdout


def candidate_files(root: Path) -> list[str]:
    """Tracked files, plus untracked ones `.gitignore` does not exclude."""
    out = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    # os.fsdecode keeps a path that is not UTF-8 openable rather than crashing.
    seen = sorted({os.fsdecode(p) for p in out.split(b"\0") if p})
    # A file deleted in the working tree but not yet staged is still listed.
    return [p for p in seen if (root / p).is_file()]


def generated(root: Path, paths: list[str]) -> set[str]:
    """The paths `.gitattributes` marks `linguist-generated`."""
    if not paths:
        return set()
    stdin = b"".join(os.fsencode(p) + b"\0" for p in paths)
    fields = _git(root, "check-attr", "-z", "--stdin", "linguist-generated", stdin=stdin).split(b"\0")
    # Triples of path, attribute, value.
    return {
        os.fsdecode(fields[i])
        for i in range(0, len(fields) - 2, 3)
        if fields[i + 2] in (b"set", b"true")
    }


def check(root: Path) -> list[str]:
    """One message per file that fails, empty when the tree is clean."""
    failures = []
    paths = candidate_files(root)
    skip = generated(root, paths)
    for path in paths:
        kind, detail = classify(path)
        if kind == "excluded" or path in skip:
            continue
        if kind == "unknown":
            failures.append(
                f"{path}: unclassified file type -- add it to SUFFIX_STYLES, "
                "NAME_STYLES, EXCLUDED or EXCLUDED_PATHS in tools/check_spdx_headers.py, "
                "or mark it linguist-generated in .gitattributes if it is generated"
            )
            continue
        try:
            text = (root / path).read_text(encoding="utf-8")
        except UnicodeDecodeError:
            failures.append(f"{path}: not UTF-8, so its header cannot be read")
            continue
        problem = header_problem(text, detail)
        if problem:
            failures.append(f"{path}: {problem}")
    return failures


HEADER_PROBLEMS = (
    "missing the header",
    "has the SPDX line, but not as the exact header at the top",
    "starts with a byte-order mark",
)


def main(argv: list[str] | None = None) -> int:
    # A path that is not UTF-8 is kept as surrogate escapes; print it, do not crash.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    args = sys.argv[1:] if argv is None else argv
    root = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    try:
        failures = check(root)
    except GitError as error:
        print(f"Could not list the files -- nothing was checked.\n{error}")
        return 2
    for line in failures:
        print(line)
    if failures:
        print(f"\n{len(failures)} file(s) fail.")
        if any(line.endswith(HEADER_PROBLEMS) for line in failures):
            print("A file that must carry the header opens with:\n")
            print(render(HASH))
            print("or, in Markdown:\n")
            print(render(HTML))
        return 1
    print("Every file carries the licence header or is excluded by type.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
