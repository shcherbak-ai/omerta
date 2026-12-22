<p align="center">
<img src="assets/omerta-wordmark.svg" alt="omerta" width="336">
</p>

<h1 align="center">Catch .env secrets leaking into git</h1>

<p align="center">Your own values, not lookalikes · Staged, tracked or in the history · Offline,&nbsp;never&nbsp;printed</p>

<p align="center">
<a href="https://pypi.org/project/omerta/"><img alt="PyPI version" src="https://img.shields.io/pypi/v/omerta?style=flat-square&labelColor=18181b&color=047857"></a>
<a href="https://pypi.org/project/omerta/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/omerta?style=flat-square&labelColor=18181b&color=047857"></a>
<a href="https://pepy.tech/projects/omerta"><img alt="Total downloads" src="https://img.shields.io/pepy/dt/omerta?style=flat-square&labelColor=18181b&color=047857&label=downloads"></a>
<a href="https://github.com/shcherbak-ai/omerta/actions/workflows/ci.yml"><img alt="CI" src="https://img.shields.io/github/actions/workflow/status/shcherbak-ai/omerta/ci.yml?branch=main&style=flat-square&labelColor=18181b&label=CI"></a>
<a href="https://github.com/shcherbak-ai/omerta/actions/workflows/ci.yml"><img alt="Coverage" src="https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/SergiiShcherbak/2fdc79fecbd56af5002d93032a6be5f3/raw/omerta-coverage.json&style=flat-square&labelColor=18181b&color=047857"></a>
</p>

<p align="center">
<a href="https://www.producthunt.com/products/omerta?embed=true&utm_source=badge-featured&utm_medium=badge&utm_campaign=badge-omerta"><img alt="omerta on Product Hunt" src="https://api.producthunt.com/widgets/embed-image/v1/featured.svg?post_id=1292641&theme=dark" width="200" height="43"></a>
</p>

<p align="center">
<a href="#quick-start"><strong>Quick start</strong></a> ·
<a href="#git-hooks"><strong>Git hooks</strong></a> ·
<a href="#ci"><strong>CI</strong></a> ·
<a href="#docker"><strong>Docker</strong></a> ·
<a href="#configuration"><strong>Configuration</strong></a> ·
<a href="CHANGELOG.md"><strong>Changelog</strong></a> ·
<a href="SECURITY.md"><strong>Security</strong></a>
</p>

<p align="center">
<img src="assets/omerta-figure.svg" alt="A commit runs omerta, which finds the OPENAI_API_KEY of .env in src/client.py and in a recorded test, and stops the commit: it names the variable and never prints the key." width="527"><br>
<sup>Illustrative: omerta names the variable, never the value.</sup>
</p>

Pattern scanners such as gitleaks and TruffleHog find what looks like a key; omerta finds *your* keys. It reads the values of your env files and fails when one is in git, as written or encoded in URLs, JSON and base64, so it catches secrets of any format: a small provider's key, a cloud bucket's name, an organisation ID. It runs entirely offline.

## Quick start

```bash
uvx omerta check --all    # every tracked file
uvx omerta history        # every commit, tag and message
uvx omerta docker         # what your Dockerfiles' builds would copy
```

[uv](https://docs.astral.sh/uv/) brings its own Python; with pip, `pip install omerta`. Values that are not secrets, such as `DB_HOST=localhost` and `DB_USER=postgres`, are found too: leave them out in `.omerta.toml`:

```toml
ignore = ["DB_HOST", "DB_USER"]
```

## Git hooks

`omerta check` searches the staged changes. With [pre-commit](https://pre-commit.com):

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/shcherbak-ai/omerta
    rev: v0.2.0
    hooks:
      - id: omerta
```

The hook runs on pre-commit's own Python, which must be 3.11 or later: install pre-commit with `uv tool install pre-commit` or Homebrew, not from Ubuntu 22.04's apt or into macOS's system Python.

If you give the hook `args`, end them with a double dash, as its own do. The staged files come after them, and a file named `-h` would otherwise be read as the option.

```yaml
- id: omerta
  args: [--json, --]
```

<details>
<summary>Husky, Lefthook, a plain git hook, or omerta pinned in your lockfile</summary>

```bash
#!/bin/sh
# .husky/pre-commit, or .git/hooks/pre-commit (made executable)
uvx omerta@0.2.0 check
```

```yaml
# lefthook.yml
pre-commit:
  commands:
    omerta:
      run: uvx omerta@0.2.0 check
```

In a Python project, `uv add --dev omerta`, and a local pre-commit hook:

```yaml
repos:
  - repo: local
    hooks:
      - id: omerta
        name: omerta
        entry: uv run omerta check
        args: [--]
        language: system
        types: []
        types_or: [file, symlink]
```

</details>

## CI

CI has no `.env` to take values from, so there omerta finds the env files that were committed:

```yaml
# .github/workflows/omerta.yml
name: omerta
on: [push, pull_request]
permissions:
  contents: read
jobs:
  omerta:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
        with:
          fetch-depth: 0  # all of the history
          persist-credentials: false
      - uses: astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951  # v10.4.2
      - run: uvx omerta@0.2.0 check --all
      - run: uvx omerta@0.2.0 history
```

## Docker

Docker reads `.dockerignore`, not `.gitignore`: without a line for it, `COPY . .` copies the `.env` that git ignores into the image. `omerta docker` fails when an env file is in the build context of a Dockerfile, matching `.dockerignore` as Docker's BuildKit does, whatever git makes of either: tracked, untracked or ignored. It needs no Docker and builds nothing.

```text
$ omerta docker
.env: in the build context of Dockerfile
```

Like the other commands, it looks at the env files that `env-files` names, by default those at the root. For a `.env` beside each service's Dockerfile, such as `api/.env`, name them:

```toml
# .omerta.toml
env-files = ["**/.env", "**/.env.*"]
```

A Dockerfile (`Dockerfile`, `Dockerfile.*` or `*.Dockerfile`) is taken to be built from its own folder, as `docker build .` beside it builds it, and its own `<name>.dockerignore` comes before the folder's `.dockerignore`, as in Docker. For one built from another folder, name it:

```toml
# .omerta.toml
docker-contexts = { "docker/Dockerfile" = "." }
```

As a pre-commit hook, beside `omerta`; it checks the whole repository at each commit:

```yaml
hooks:
  - id: omerta
  - id: omerta-docker
```

A CI checkout has no `.env` until a job writes one: there, run `uvx omerta@0.2.0 docker` after writing it and before `docker build`.

## What it finds

```bash
omerta check           # the staged changes, as git holds them
omerta check PATH      # the tracked files at or under PATH
omerta check --all     # every tracked file
omerta history         # every file version and message reachable from a branch, a tag or HEAD
omerta docker          # the env files in the build context of each Dockerfile
```

- **Values** come from `.env` and `.env.*` at the root that git does not track; `env-files` names others. Templates (`*.example`, `*.sample`, `*.template`) are skipped.
- **A tracked env file** is a leak in itself.
- **Each value** is searched as written, percent-encoded, JSON-escaped and base64-encoded, in text, binary files and file names.
- **`history`** reports a value at the commit where it enters a file.
- **A rotated key** is no longer in your `.env`, so `history` no longer looks for it. To find the old one, put it in another untracked env file, such as `.env.old`: findings then say `(from .env.old)`.
- **Values under 8 characters** (`true`, `5432`) are skipped. For a shorter secret, lower `min-chars`, and `ignore` what then matches ordinary text.

## Output

```text
src/client.py:12: OPENAI_API_KEY (from .env)          # check
<commit> src/client.py: OPENAI_API_KEY (from .env)    # history
<commit> (message): OPENAI_API_KEY (from .env)        # a commit or tag message
infra/<BUCKET>.json (path): BUCKET (from .env)        # a value in a name
.env.production: tracked env file
.env: in the build context of Dockerfile              # docker
```

A value is never printed: in a name, its variable stands in its place. The exit code is `0` when nothing is found, `1` when something is, and `2` on an error. `--json` writes JSON Lines, with the form each value was found in.

## Configuration

Settings go in `.omerta.toml` at the root of the repository, or in `[tool.omerta]` of `pyproject.toml`:

```toml
# .omerta.toml
env-files = [".env.local", ".env.*.local"]
ignore = ["DB_HOST", "DB_USER"]
```

Each setting but `docker-contexts` has an option, which overrides it for one run, except `--ignore`, which adds to it. `-C PATH` goes before the command, as in git:

```bash
omerta check --all --ignore DB_HOST --ignore DB_USER
omerta -C ../api history --env-file .env.local --json
```

| Option | Setting and default | What it does |
| --- | --- | --- |
| `--env-file PATTERN` | `env-files = [".env", ".env.*"]` | The env files to take values from |
| `--ignore NAME` | `ignore = []` | Variables not searched for |
| `--min-chars N` | `min-chars = 8` | The shortest value searched for |
| `--encoded`,<br>`--no-encoded` | `encoded = true` | Also search URL, JSON and base64 forms |
| | `docker-contexts = {}` | Dockerfiles built from another folder than their own |
| `--json` | | Findings as JSON Lines |
| `-q`, `--quiet` | | Only the exit code and errors |
| `-C PATH` | | Run as if started in `PATH` |

`--env-file` and `--ignore` can be given more than once. Patterns are relative to the root of the repository, and `**` matches any folders.

A project that commits an env file on purpose (Symfony's `.env`, Vite's `.env.production`, dotenvx) lists in `env-files` only those that hold its secrets, as in the example above.

## Requirements and security

- **git 2.31** or later on `PATH`, and **2.45** in a partial clone, the first that can be kept from fetching. A CI container whose user does not own the checkout needs `git config --global --add safe.directory "$PWD"`.
- **Python 3.11** or later, which `uvx` brings along. On Windows on ARM, use an x64 Python: hyperscan, which omerta searches with, has no wheels for Windows on ARM.
- **Security:** its two dependencies are pinned to exact versions, and git is run by its absolute path, never from inside the repository it checks, and is never given a value on its command line. See [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)

<p align="center"><img src="assets/omerta-separator.svg" alt="" width="446" height="22"></p>

## More from shcherbak_ai

<!-- markdownlint-disable MD033 -->
<table>
  <tr>
    <td width="36%" align="center"><a href="https://github.com/shcherbak-ai/contextgem"><img src="assets/contextgem-wordmark.svg" alt="ContextGem" width="252"></a></td>
    <td>Structured extraction from documents with LLMs.</td>
  </tr>
  <tr>
    <td width="36%" align="center"><a href="https://github.com/shcherbak-ai/licenseal"><img src="assets/licenseal-wordmark.svg" alt="licenseal" width="252"></a></td>
    <td>License compatibility checks for dependency trees, fast enough for CI.</td>
  </tr>
  <tr>
    <td width="36%" align="center"><a href="https://github.com/shcherbak-ai/tethered"><img src="assets/tethered-wordmark.svg" alt="tethered" width="252"></a></td>
    <td>Runtime network egress control for Python.</td>
  </tr>
</table>
<!-- markdownlint-enable MD033 -->

Questions or collaboration ideas? Reach out on [LinkedIn](https://www.linkedin.com/in/sergii-shcherbak-10068866/) or [X](https://x.com/seshch). Built with ❤️ in Oslo, Norway.
