# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""The install lines this tool tells anyone to run.

A function rather than a string per call site. The hints and the docs drifted
apart once already: `docs/usage.md` named one install form while three hints
in the code named another, and the only way a reader found out which was
current was to run one and see what it fetched.

Hints name the bare package, which is this project on PyPI. They did not
always: before 0.2.0 this tool was `skillscope`, a name an unrelated project
owns there, and every hint had to name the repository URL instead so a reader
did not install somebody else's package. The rename settled that, and a hint
pointing at `git+` now sends a reader the long way round and needs `git` on
their PATH to follow.

Both routes are offered, because the two cannot reach each other. The README
installs the tool with `uv tool install`, which puts it in an environment of
its own; `pip install` from a shell lands in whichever interpreter is on PATH
and leaves that tool environment as it was. A hint naming only one of them is
wrong for half its readers, and wrong silently: the command succeeds and the
next run refuses exactly as before.
"""

from __future__ import annotations

PACKAGE = "skillgauge"


def _named(extra: str | None) -> str:
    # Quoted only where there is an extra: the brackets are shell glob
    # characters, and a bare name needs no quoting to paste safely.
    return f"'{PACKAGE}[{extra}]'" if extra else PACKAGE


def install_command(extra: str | None = None) -> str:
    """Add `extra` to an install made with pip.

    No `--force-reinstall`: pip installs a missing extra against a package it
    already has, and forcing it would replace an editable checkout with the
    wheel from the index, which is not what a contributor reading this wants.
    """
    return f"pip install {_named(extra)}"


def tool_command(extra: str | None = None) -> str:
    """Add `extra` to an install made with `uv tool install`.

    `--force` because older uv leaves an installed tool alone when only the
    extra has changed, and reports success having done nothing. Recent uv
    (0.9.26 was measured) adds the extra without it, so the flag is belt and
    braces rather than the whole of why this works.
    """
    return f"uv tool install --force {_named(extra)}"


def install_lines(extra: str | None = None, indent: str = "    ") -> str:
    """Both routes, one per line, for a hint that stands on its own."""
    return (
        f"{indent}{install_command(extra)}\n"
        f"{indent}{tool_command(extra)}  # if that is how you installed it"
    )
