# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""The licence-header gate, tools/check_spdx_headers.py.

Each failure mode it exists for has a fixture here that must fail, beside the
inputs it must let through. The checker runs over a throwaway git repo, never
this checkout, so an untracked file on a contributor's machine cannot turn the
suite red.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "check_spdx_headers",
    Path(__file__).resolve().parent.parent / "tools" / "check_spdx_headers.py",
)
spdx = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(spdx)

HASH_HEADER = (
    "# Copyright Advanced Micro Devices, Inc.\n"
    "#\n"
    "# SPDX-License-Identifier: MIT\n"
)
HTML_HEADER = (
    "<!--\n"
    "Copyright Advanced Micro Devices, Inc.\n"
    "\n"
    "SPDX-License-Identifier: MIT\n"
    "-->\n"
)


class TestTheHeaderIsSpelledOnce(unittest.TestCase):
    def test_hash_rendering_is_the_one_the_repo_uses(self) -> None:
        self.assertEqual(spdx.render(spdx.HASH), HASH_HEADER)

    def test_markdown_rendering_is_the_one_the_repo_uses(self) -> None:
        self.assertEqual(spdx.render(spdx.HTML), HTML_HEADER)


class TestTheTablesAreVisible(unittest.TestCase):
    """Changing what is checked, or what escapes, has to change these too."""

    def test_the_checked_types_are_exactly_these(self) -> None:
        self.assertEqual(
            spdx.SUFFIX_STYLES,
            {
                ".py": spdx.HASH,
                ".sh": spdx.HASH,
                ".toml": spdx.HASH,
                ".yaml": spdx.HASH,
                ".yml": spdx.HASH,
                ".md": spdx.HTML,
            },
        )
        self.assertEqual(
            spdx.NAME_STYLES,
            {".gitattributes": spdx.HASH, ".gitignore": spdx.HASH, "CODEOWNERS": spdx.HASH},
        )

    def test_the_excluded_types_are_exactly_these(self) -> None:
        self.assertEqual(set(spdx.EXCLUDED), {".json", ".jsonl", ".png"})

    def test_the_excluded_files_are_exactly_these(self) -> None:
        self.assertEqual(set(spdx.EXCLUDED_PATHS), {"LICENSE"})

    def test_every_exclusion_says_why(self) -> None:
        for name, reason in {**spdx.EXCLUDED, **spdx.EXCLUDED_PATHS}.items():
            self.assertTrue(reason.strip(), name)


class TestOneFile(unittest.TestCase):
    def test_the_exact_header_passes(self) -> None:
        self.assertIsNone(spdx.header_problem(HASH_HEADER + "x = 1\n", spdx.HASH))
        self.assertIsNone(spdx.header_problem(HTML_HEADER + "# Title\n", spdx.HTML))

    def test_a_file_without_the_header_fails(self) -> None:
        self.assertEqual(
            spdx.header_problem('"""Module."""\n', spdx.HASH), "missing the header"
        )

    def test_another_owner_fails(self) -> None:
        text = HASH_HEADER.replace("Advanced Micro Devices, Inc.", "Example Corp.")
        self.assertIsNotNone(spdx.header_problem(text, spdx.HASH))

    def test_a_year_fails(self) -> None:
        text = HASH_HEADER.replace("Copyright ", "Copyright 2026 ")
        self.assertIsNotNone(spdx.header_problem(text, spdx.HASH))

    def test_another_licence_fails(self) -> None:
        text = HASH_HEADER.replace("MIT", "Apache-2.0")
        self.assertIsNotNone(spdx.header_problem(text, spdx.HASH))

    def test_hash_comments_in_markdown_fail(self) -> None:
        self.assertIsNotNone(spdx.header_problem(HASH_HEADER, spdx.HTML))

    def test_slash_comments_in_python_fail(self) -> None:
        text = HASH_HEADER.replace("#", "//")
        self.assertIsNotNone(spdx.header_problem(text, spdx.HASH))

    def test_a_banner_around_the_header_fails(self) -> None:
        banner = "#" * 79 + "\n"
        self.assertEqual(
            spdx.header_problem(banner + HASH_HEADER + banner, spdx.HASH),
            "has the SPDX line, but not as the exact header at the top",
        )

    def test_a_header_below_other_text_fails(self) -> None:
        self.assertIsNotNone(
            spdx.header_problem('"""Doc."""\n' + HASH_HEADER, spdx.HASH)
        )

    def test_a_crlf_checkout_passes(self) -> None:
        crlf = (HASH_HEADER + "x = 1\n").replace("\n", "\r\n")
        self.assertIsNone(spdx.header_problem(crlf, spdx.HASH))
        crlf_md = (HTML_HEADER + "# Title\n").replace("\n", "\r\n")
        self.assertIsNone(spdx.header_problem(crlf_md, spdx.HTML))

    def test_a_shebang_may_come_first(self) -> None:
        text = "#!/usr/bin/env python3\n" + HASH_HEADER
        self.assertIsNone(spdx.header_problem(text, spdx.HASH))

    def test_a_file_that_is_only_a_shebang_fails_cleanly(self) -> None:
        self.assertEqual(spdx.header_problem("#!/bin/sh", spdx.HASH), "missing the header")

    def test_an_spdx_line_far_below_the_top_is_just_missing(self) -> None:
        text = "x = 1\n" * 200 + HASH_HEADER
        self.assertEqual(spdx.header_problem(text, spdx.HASH), "missing the header")

    def test_a_shebang_is_not_allowed_in_markdown(self) -> None:
        self.assertIsNotNone(spdx.header_problem("#!x\n" + HTML_HEADER, spdx.HTML))

    def test_a_byte_order_mark_fails(self) -> None:
        self.assertEqual(
            spdx.header_problem("\ufeff" + HASH_HEADER, spdx.HASH),
            "starts with a byte-order mark",
        )


class TestClassification(unittest.TestCase):
    def test_types(self) -> None:
        cases = {
            "a/b.py": ("check", spdx.HASH),
            "a/b.YML": ("check", spdx.HASH),
            ".github/CODEOWNERS": ("check", spdx.HASH),
            "docs/x.md": ("check", spdx.HTML),
            "data/x.json": ("excluded", spdx.EXCLUDED[".json"]),
            "LICENSE": ("excluded", spdx.EXCLUDED_PATHS["LICENSE"]),
            "vendor/LICENSE": ("unknown", ""),
            "notes.txt": ("unknown", ""),
            "Makefile": ("unknown", ""),
        }
        for path, expected in cases.items():
            self.assertEqual(spdx.classify(path), expected, path)


class TestAWholeRepo(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)

    def write(self, path: str, text: str, *, add: bool = True) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
        if add:
            subprocess.run(["git", "-C", str(self.root), "add", path], check=True)

    def run_main(self) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return spdx.main([str(self.root)])

    def test_a_clean_tree_passes(self) -> None:
        self.write("pkg/mod.py", HASH_HEADER)
        self.write("README.md", HTML_HEADER)
        self.write("data/x.json", "{}")
        self.assertEqual(spdx.check(self.root), [])
        self.assertEqual(self.run_main(), 0)

    def test_a_tracked_file_without_the_header_fails(self) -> None:
        self.write("pkg/mod.py", "x = 1\n")
        self.assertEqual(spdx.check(self.root), ["pkg/mod.py: missing the header"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(spdx.main([str(self.root)]), 1)
        self.assertIn("pkg/mod.py: missing the header", out.getvalue())
        self.assertIn(HASH_HEADER, out.getvalue())
        self.assertIn(HTML_HEADER, out.getvalue())

    def test_an_unclassified_file_alone_does_not_print_the_header(self) -> None:
        self.write("notes.txt", "hello\n")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(spdx.main([str(self.root)]), 1)
        self.assertNotIn("SPDX-License-Identifier", out.getvalue())

    def test_a_clean_tree_says_so(self) -> None:
        self.write("a.py", HASH_HEADER)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(spdx.main([str(self.root)]), 0)
        self.assertIn("Every file carries the licence header", out.getvalue())

    def test_crlf_and_bom_files_on_disk(self) -> None:
        self.write("crlf.py", (HASH_HEADER + "x = 1\n").replace("\n", "\r\n"))
        self.write("bom.py", "\ufeff" + HASH_HEADER)
        self.assertEqual(spdx.check(self.root), ["bom.py: starts with a byte-order mark"])

    def test_failures_are_listed_in_path_order(self) -> None:
        for name in ("z.py", "a.py", "m/b.py"):
            self.write(name, "x = 1\n")
        self.assertEqual(
            [line.split(":")[0] for line in spdx.check(self.root)], ["a.py", "m/b.py", "z.py"]
        )

    def test_an_untracked_file_is_checked_before_it_is_added(self) -> None:
        self.write("new.py", "x = 1\n", add=False)
        self.assertEqual(spdx.check(self.root), ["new.py: missing the header"])

    def test_an_ignored_file_is_not_checked(self) -> None:
        self.write(".gitignore", HASH_HEADER + "scratch.py\n")
        self.write("scratch.py", "x = 1\n", add=False)
        self.assertEqual(spdx.check(self.root), [])

    def test_an_unclassified_type_fails(self) -> None:
        self.write("notes.txt", "hello\n")
        (failure,) = spdx.check(self.root)
        self.assertTrue(failure.startswith("notes.txt: unclassified file type"))

    def test_a_file_that_is_not_utf8_fails(self) -> None:
        target = self.root / "latin.py"
        target.write_bytes(b"# caf\xe9\n")
        self.assertEqual(
            spdx.check(self.root), ["latin.py: not UTF-8, so its header cannot be read"]
        )

    def test_a_file_marked_generated_is_skipped(self) -> None:
        self.write(".gitattributes", HASH_HEADER + "out.txt linguist-generated\n")
        self.write("out.txt", "made by a tool\n")
        self.write("other.txt", "hand-written\n")
        (failure,) = spdx.check(self.root)
        self.assertTrue(failure.startswith("other.txt: unclassified file type"))

    def test_generated_true_is_skipped_too(self) -> None:
        self.write(".gitattributes", HASH_HEADER + "out.txt linguist-generated=true\n")
        self.write("out.txt", "made by a tool\n")
        self.assertEqual(spdx.check(self.root), [])

    def test_a_file_marked_not_generated_is_checked(self) -> None:
        self.write(".gitattributes", HASH_HEADER + "x.py -linguist-generated\n")
        self.write("x.py", "x = 1\n")
        self.assertEqual(spdx.check(self.root), ["x.py: missing the header"])

    @unittest.skipIf(os.name == "nt", "Windows paths are always Unicode")
    def test_a_path_that_is_not_utf8_is_reported_not_a_crash(self) -> None:
        name = os.fsdecode(b"caf\xe9.py")
        (self.root / name).write_bytes(b"x = 1\n")
        self.assertEqual(spdx.check(self.root), [f"{name}: missing the header"])
        env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        done = subprocess.run(
            [sys.executable, spdx.__file__, str(self.root)], capture_output=True, env=env
        )
        self.assertEqual(done.returncode, 1, done.stderr.decode("utf-8", "replace"))
        self.assertIn(b"caf\\udce9.py: missing the header", done.stdout)

    def test_outside_a_git_repo_nothing_is_checked_and_it_says_so(self) -> None:
        with tempfile.TemporaryDirectory() as bare:
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(spdx.main([bare]), 2)
        self.assertIn("nothing was checked", out.getvalue())

    def test_a_file_deleted_from_the_working_tree_is_skipped(self) -> None:
        self.write("gone.py", "x = 1\n")
        (self.root / "gone.py").unlink()
        self.assertEqual(spdx.check(self.root), [])


if __name__ == "__main__":
    unittest.main()
