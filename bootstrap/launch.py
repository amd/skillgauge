# Copyright Advanced Micro Devices, Inc.
#
# SPDX-License-Identifier: MIT

"""Run one skillgauge command from the composite action's own checkout.

Callers pin a tag on the action or on a reusable workflow in this repo
(``amd/skillgauge@v0.3.0``, ``.../reusable.yml@v0.3.0``). This script installs
*that* checkout with ``uvx`` and execs the command. It does not fetch some
other ref: the ``uses:`` pin is the harness.

It is written in Python rather than shell because the same step runs on
Linux, Windows, and macOS runners, self-hosted and not.

Configuration arrives as environment variables, set from the action's inputs:

    SKILLGAUGE_COMMAND      the subcommand, e.g. "structural"
    SKILLGAUGE_ARGS         further arguments, shell-quoted
    SKILLGAUGE_REPO         root of the repo under test (default ".")
    SKILLGAUGE_SKILLS       globs naming the directories that are skills
    SKILLGAUGE_STDIN        a file to feed the command on stdin
    SKILLGAUGE_ACTION_PATH  this action's checkout (always set under Actions)

Everything else a run needs is passed straight through in SKILLGAUGE_ARGS,
unread, so a new CLI flag does not require a matching action input.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

# Read out of the checkout rather than imported, because the launcher runs
# before anything is installed.
VERSION_PATTERN = re.compile(r"""^__version__\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)


def _env(name: str, default: str = "") -> str:
    # No fallback to the pre-0.2.0 SKILLSCOPE_* spelling here: action.yml
    # sets every one of these, empty when its input is, so a fallback could
    # never fire. The package's own readers keep one (skillgauge/envvars.py).
    return os.environ.get(name, default).strip()


def _emit(name: str, value: str) -> None:
    path = _env("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def _summarize(text: str) -> None:
    path = _env("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def action_root() -> Path:
    """The skillgauge checkout this action is running from."""
    override = _env("SKILLGAUGE_ACTION_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


def packaged_version(checkout: Path) -> str:
    """The version declared by the harness in `checkout`, or "" if unreadable.

    The `uses:` pin decides which harness runs, but a reusable workflow reaches
    this action through a nested checkout, where `$GITHUB_ACTION_REF` is empty
    and the path says nothing. Reporting what the checkout calls itself is what
    lets a caller confirm from the log that the pin did what they meant.
    """
    try:
        text = (checkout / "skillgauge" / "__init__.py").read_text(encoding="utf-8")
    except OSError:
        return ""
    found = VERSION_PATTERN.search(text)
    return found.group(1) if found else ""


# Commands that import none of the eval engine, so they do not need the
# `inspect` extra. Everything else does.
#
# Named as exceptions rather than listing the graded commands, because the two
# fail differently. A command missing from this set gets an install larger than
# it needs and still runs. The reverse would stop a command this list had never
# heard of on a missing wheel, and `staleness` is recent enough to show that
# the list is the thing that goes stale.
LIGHT_COMMANDS = frozenset({"structural", "select", "list-skills", "template"})


def install_source(source: Path, command: str) -> str:
    """`source`, asking for the `inspect` extra unless `command` needs none.

    The command is already declared at every call site in the workflows, so
    nothing downstream names an extra and no consumer workflow changes. The
    chosen source is printed with the command, so a log says which install a
    run got.
    """
    words = shlex.split(command)
    first = words[0] if words else command
    return str(source) if first in LIGHT_COMMANDS else f"{source}[inspect]"


def _use_utf8_streams() -> None:
    """Switch stdout/stderr to UTF-8 so forwarding UTF-8 child output cannot
    fail with `UnicodeEncodeError` on a Windows CP1252 console or pipe."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def main() -> int:
    _use_utf8_streams()
    repo = Path(_env("SKILLGAUGE_REPO", ".") or ".").expanduser().resolve()
    command = _env("SKILLGAUGE_COMMAND")
    if not command:
        raise SystemExit("error: no skillgauge command given.")

    source = action_root()
    if not (source / "pyproject.toml").is_file():
        raise SystemExit(
            f"error: {source} has no pyproject.toml. The action must run from "
            "a skillgauge checkout (for example amd/skillgauge@v0.3.0)."
        )
    version = packaged_version(source) or "unknown"

    cmd = [
        "uvx",
        "--from",
        install_source(source, command),
        "skillgauge",
        *shlex.split(command),
        *shlex.split(_env("SKILLGAUGE_ARGS")),
    ]
    print(f"[skillgauge] {version} from {source}: {' '.join(cmd)}", flush=True)

    stdin_path = _env("SKILLGAUGE_STDIN")
    stdin = open(stdin_path, "rb") if stdin_path else subprocess.DEVNULL
    # `SKILLGAUGE_REPO` because the input may be relative -- `repo: fixture` --
    # and the child runs from the repo it names, where resolving that same
    # relative path again lands a directory deeper.
    # `PYTHONUTF8` and `PYTHONIOENCODING` because the pipe below decodes as
    # UTF-8: on Windows without them the child inherits CP1252, mangling
    # non-Latin output to `?` and emitting raw CP1252 bytes that decode as
    # `\ufffd`.
    child_env = {
        **os.environ,
        "SKILLGAUGE_REPO": str(repo),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(repo),
            env=child_env,
            stdin=stdin,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        captured: list[str] = []
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if line.strip():
                captured.append(line.rstrip("\n"))
        code = proc.wait()
    except FileNotFoundError as exc:
        raise SystemExit(
            f"error: {exc.filename} is not on PATH. The action installs uv "
            "before this step; if you are running it by hand, install uv first."
        ) from exc
    finally:
        if stdin is not subprocess.DEVNULL:
            stdin.close()

    _emit("version", version)
    # Commands that answer with data (`select`) print one line of JSON, so the
    # last line of output is that answer. A command that prints a report leaves
    # a harmless last line here and is read from the step summary instead.
    _emit("stdout", captured[-1] if captured else "")
    _summarize(
        f"<sub>skillgauge <code>{command}</code> ran at <code>{version}</code>.</sub>"
    )
    return code


if __name__ == "__main__":
    sys.exit(main())
