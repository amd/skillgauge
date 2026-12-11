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


def _named(extra: str) -> str:
    # Quoted because the brackets are shell glob characters.
    return f"'{PACKAGE}[{extra}]'"


def install_command(extra: str) -> str:
    """Add `extra` to an install made with pip.

    No `--force-reinstall`: pip installs a missing extra against a package it
    already has, and forcing it would replace an editable checkout with the
    wheel from the index, which is not what a contributor reading this wants.
    An out-of-date pin is upgraded without `--upgrade`, because the extra
    carries the version with it: measured against `inspect-swe==0.2.60`, this
    line fetched 0.3.5 to satisfy `verify`'s `inspect-swe>=0.2.71`.
    """
    return f"pip install {_named(extra)}"


def tool_command(extra: str) -> str:
    """Add `extra` to an install made with `uv tool install`.

    `--force` because older uv leaves an installed tool alone when only the
    extra has changed, and reports success having done nothing. Recent uv
    (0.9.26 was measured) adds the extra without it, so the flag is belt and
    braces rather than the whole of why this works.

    `--native-tls` because uv ships its own certificate bundle, which does not
    carry the CA a TLS-inspecting corporate proxy signs with, and the install
    then fails on a verification error that says nothing about proxies. The
    README's first-install line carries it for the same reason; off such a
    network the flag only tells uv to trust what the OS already trusts. It is
    spelled `--native-tls` and not `--system-certs`: uv rejects the latter
    outright as an unknown argument, which is how the README said it until
    this change.
    """
    return f"uv tool install --force --native-tls {_named(extra)}"


def install_lines(extra: str) -> str:
    """Both routes, one per line, for a hint that stands on its own."""
    return (
        f"    {install_command(extra)}\n"
        f"    {tool_command(extra)}  # if that is how you installed it"
    )
