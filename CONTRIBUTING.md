<!--
Copyright Advanced Micro Devices, Inc.

SPDX-License-Identifier: MIT
-->

# Contributing to Skillgauge

Thank you for helping. This page covers how to report a problem, how to set up
a checkout, which checks a change has to pass, and what happens in review.

## Code of Conduct

By taking part in this project you agree to abide by the
[Code of Conduct](CODE_OF_CONDUCT.md).

## Issues

Problems and requests are tracked as
[GitHub Issues](https://github.com/amd/skillgauge/issues). Search the existing
ones first. Pick the template that matches:

| Template | Use it when |
| --- | --- |
| Bug report | Skillgauge itself breaks: a crash, a wrong error message, a flag or workflow input that does not do what [docs/usage.md](docs/usage.md) says. |
| Eval failure | A verdict looks wrong: a case passes or fails when it should not, a score changes between identical runs, or the judge disagrees with what the agent visibly did. |
| Skill support request | You have a skill Skillgauge cannot grade yet: a layout it does not find, an expectation the dataset cannot express, hardware or prerequisites it cannot provide. |
| Feature request | You want something else Skillgauge does not do yet: a check, a harness, an engine, a workflow input, a report field. |

An eval failure is about Skillgauge's verdict, not about the skill. If the
grading is right and the skill is what misbehaves, report it to the repo that
owns the skill.

Skillgauge ships no skills. To propose a new skill, or to report a problem with
one in the AMD catalog, use the
[amd/skills issue templates](https://github.com/amd/skills/issues/new/choose).

Do not open a public issue for a security problem. See [SECURITY.md](SECURITY.md).

## Development setup

You need Python 3.10 or newer, the floor [pyproject.toml](pyproject.toml)
declares. From a clone:

```bash
python -m pip install -e .
```

That is enough for the unit suite, the `structural`, `select`, `list-skills`
and `template` commands, and the `host` engine. The `sandbox` engine is Linux
only and also needs `pip install -e '.[verify]'` and Docker, or
`pip install -e '.[verify,podman]'` and podman, which needs more setup;
[docs/usage.md](docs/usage.md) has the details under "Which engine grades a
run" and "Where a sandboxed run is sandboxed". `routing`, `behavioral` and
`staleness` drive a real agent, so they need its CLI and a credential, as the
[README](README.md) describes.

Those three also spend real money. `staleness` runs every case twice, once with
the skill installed and once without, so it costs double. Cap a run with
`--max-budget-usd`, and read the section on making it bind in
[docs/usage.md](docs/usage.md) first: the default engine enforces it out of the
box, and the `claude-code` engine does not unless inspect knows the model's
rates.

The repo has no pre-commit hooks. The checks below are the ones CI runs.

## Checks

Four workflows check a pull request. None needs an API key or a secret, so each
runs the same way on a pull request from a fork. None of them is a required
status check: branch protection on `main` requires none, so a red check does
not block the merge button, and reviewers read it as not ready.

- [selftest.yml](.github/workflows/selftest.yml), on every pull request and
  every push to `main`.
- [licence-headers.yml](.github/workflows/licence-headers.yml), on every pull
  request and every push to `main`.
- [commit-signoff.yml](.github/workflows/commit-signoff.yml), on every pull
  request.
- [third-party-notices.yml](.github/workflows/third-party-notices.yml), on a
  pull request or push to `main` that changes `pyproject.toml`,
  `THIRD_PARTY_NOTICES.txt`, `tools/notices/`, `tools/third_party_notices.py`
  or that workflow.

Run the first five locally before you open a pull request:

| Workflow | CI job | Run it locally with |
| --- | --- | --- |
| selftest | Unused imports and locals | `ruff check --select F401,F841 skillgauge tests tools` |
| selftest | Unit tests | `python -m unittest discover -s tests -t .` |
| selftest | Action against a throwaway repo (its step that checks this repo's own references) | `python -m skillgauge structural --docs '*.md,docs/**/*.md'` |
| licence-headers | Licence headers (hawkeye) | `.hawkeye-bin/hawkeye check --fail-on-unknown`, after installing hawkeye as below |
| commit-signoff | Commits signed off and signed | `python tools/verify_commits.py --base origin/main` |
| selftest | Sandbox machinery | `python tools/sandbox_smoketest.py <fixture> --skill <name> --expect-sandbox docker`, against a fixture repo the workflow builds inline |
| third-party-notices | Third-party notices current | the commands under [Dependencies](#dependencies) |

The unit suite runs on Ubuntu and Windows with Python 3.10 and 3.12. It grades
no skills of its own and calls no model. Some tests do read this tree, such as
`pyproject.toml`, `bootstrap/launch.py`, `.github/workflows/skill-evals.yml` and
`examples/skill-with-a-device/evals`, so editing one of those is what turns them
red. Keep Windows in mind when you change path handling, subprocesses or the
sandbox helpers: that is where those break.

Some tests run `git commit` in their throwaway repos, under your global git
config. If that config signs commits and signing cannot run unattended, run the
suite with `GIT_CONFIG_GLOBAL` pointing at a config that does not sign.

The references check is offline. Every relative link in the root markdown files
and under `docs/` has to resolve, so cite a file in this repo as a relative
link rather than a bare path, and the check will tell you when it moves.

`ruff` is not a project dependency, so install it yourself (`pip install ruff`,
or run it as `uvx ruff`). The job selects only those two rules on purpose;
there is no house formatter to run.

The licence-header check is [hawkeye](https://github.com/fast/hawkeye),
configured by [licenserc.toml](licenserc.toml). It checks every file it
discovers, honouring `.gitignore`, against the header in `licenserc.toml`,
rendered in each file's comment style and followed by one blank line.
`LICENSE`, JSON, JSON Lines and PNG files, `THIRD_PARTY_NOTICES.txt` and
`tools/notices/requirements.txt` are excluded there, each with its reason. A
file of a type hawkeye has no rule for fails (`--fail-on-unknown`) until
`licenserc.toml` gives it a rule or an exclude. The workflow pins hawkeye
v7.0.0 by version and SHA-256; on Linux x86-64 install the same build into
`.hawkeye-bin/`, which `.gitignore` lists, with:

```bash
tarball=hawkeye-x86_64-unknown-linux-gnu.tar.xz
curl --proto '=https' --tlsv1.2 -LsSf "https://github.com/fast/hawkeye/releases/download/v7.0.0/$tarball" -o "$tarball"
echo "2617b43ec6f871511f7b381e3d34544d6aa47c2468541ca67102d69ff7d0f541  $tarball" | sha256sum -c -
mkdir -p .hawkeye-bin && tar -xJf "$tarball" -C .hawkeye-bin --strip-components=1 && rm -f "$tarball"
```

`--base origin/main` is the branch your work starts from; on a fork, name the
remote that points at this repository. Locally the sign-off check can only see
that a commit carries a signature, not that GitHub shows it as Verified,
because that needs the commit on GitHub.

## Making changes

1. Fork the repository, or branch from `main` if you have write access.
2. Keep each pull request to one logical change, and add or update tests under
   [tests/](tests/) for any behavior you change.
3. If you change a flag, a workflow input, a report format or the dataset
   schema, update [README.md](README.md) and the matching page under
   [docs/](docs/) in the same pull request.
4. Give new files the same SPDX license header their neighbours carry.
5. If you change the `dependencies` list in `pyproject.toml`, update the
   notices in the same pull request, as [Dependencies](#dependencies)
   describes.
6. Open the pull request against `main` and fill in the template.

### Commits

Write commit subjects as a plain sentence saying what the change does for its
user, the way the history does: "Let a repo set the dataset bar its skills are
held to", not `feat: dataset bar`. Explain why in the body.

Sign your commits (SSH or GPG): branch protection on `main` accepts signed
commits only. Sign each commit off for the
[Developer Certificate of Origin](https://developercertificate.org) with
`git commit -s`.

The commit-signoff workflow runs
[tools/verify_commits.py](tools/verify_commits.py) over the commits between
`main` and your pull request's head. It fails a commit, other than a merge,
whose `Signed-off-by` trailer is missing, or carries no email address, or
carries one that is neither the commit's author's nor its committer's. It reads
the trailer block at the end of the message, as `git commit -s` writes it, and
compares emails ignoring case. It also fails any commit GitHub does not show as
Verified. Each failing commit gets an error annotation whose title starts with
`FAILED`, and the job summary opens with `FAILED`, lists every commit and gives
the commands that fix it. If GitHub could not be asked about a commit, the job
fails without a verdict on it: its annotation and the summary say `UNDECIDED,
re-run the job`.

### Review and merge

Branch protection on `main` requires one approving review, every review
conversation resolved, a linear history and signed commits. Together those
leave squash as the way a pull request lands: a merge commit breaks the linear
history, and GitHub cannot sign the commits a rebase merge rewrites.
Reviewers are requested automatically from [CODEOWNERS](.github/CODEOWNERS).

Keep these checks green. A red check reads as not ready, even when it
is unrelated to your change; say so in the pull request if you believe it is.

## Dependencies

[THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt) records the licences of
what a default install on Python 3.12 brings in. It is generated from
[tools/notices/requirements.txt](tools/notices/requirements.txt), a hashed lock
of `pyproject.toml`. When you change the `dependencies` list, recompile the
lock with the command written at its top, and regenerate the notices from a
fresh environment holding exactly the lock. On Linux x86-64, with
[uv](https://github.com/astral-sh/uv) 0.13.6, the version the workflow pins,
and Python 3.12:

```bash
uv pip compile pyproject.toml --python-version 3.12 --python-platform x86_64-manylinux_2_28 --generate-hashes -o tools/notices/requirements.txt
python3.12 -m venv --clear .notices-venv
.notices-venv/bin/python -m pip install --require-hashes --no-deps -r tools/notices/requirements.txt
.notices-venv/bin/python tools/third_party_notices.py
.notices-venv/bin/python tools/third_party_notices.py --check
```

The third-party-notices workflow fails when the lock no longer follows from
`pyproject.toml`, or the notices from the lock. `--clear` matters: the tool
refuses an environment whose packages or versions differ from the lock, which
is what an environment kept from an older lock is.

## Releases and the public interface

The version is declared in two places, `pyproject.toml` and
`skillgauge/__init__.py`, and `test_the_packaged_version_matches_the_module`
fails when they differ, so bump both together, along with the `@vX.Y.Z` pins in
the docs and examples. A release is a `vX.Y.Z` tag plus a GitHub release.
Pushing the tag runs [publish.yml](.github/workflows/publish.yml), which
refuses a tag that is not on `main` or does not match the package version,
then waits for a maintainer to approve the `pypi` deployment before uploading
the package to PyPI. The GitHub release is still created by hand.

People pin those tags, for example `reusable.yml@v0.2.0` in the
[README](README.md) and `amd/skillgauge@v0.2.0` in [action.yml](action.yml). The
inputs of `.github/workflows/reusable.yml` and `action.yml`, and the
command-line flags, are therefore a public interface: callers pass them by name.
Renaming or removing one breaks every caller on an older tag, so a change that
does so is a breaking change, and the pull request should say so.

## License

By contributing you agree that your contributions are licensed under the
[MIT License](LICENSE).
