# Changelog

All notable changes to this project will be documented in this file. Each version listed corresponds to a release published on [PyPI](https://pypi.org/project/omerta/).

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this project adheres to [Semantic Versioning](https://semver.org/).

## [0.3.0] - 2026-12-22

### Changed

- A variable's name in a finding has a value of the env files replaced by that value's variable, as a path has: with `SERVICE=PAYMENTS_API`, a finding of `PAYMENTS_API_TOKEN` named it in full, and so showed the value of `SERVICE`; it is now `<SERVICE>_TOKEN`. A name that stands for a value in a path has the value hidden in it too, as `***`: a file named after the value of `PAYMENTS_API_TOKEN` is `<***_TOKEN>.txt`. If you read `variable` or `path` from `--json`, expect these forms where a value is part of a name.
- A pattern that ends in `/**` matches what is under the folder only, as in `.gitignore`: `secrets/**` matched a tracked file named `secrets`, which was reported as a tracked env file though it was never read for values. To have the file too, add a pattern of its own (`secrets`).
- Inside the git directory (`.git`, `.git/hooks`, a linked worktree's folder in it, in a bare repository too), omerta ends with an error, exit code `2`. It took that folder for the root, read no env file there, and passed.
- In a hook, `omerta -C vendor check` for a repository inside the one that commits, such as a submodule, is an error where git's variables name the committing repository: `GIT_DIR`, which a hook has in a linked worktree, and the `GIT_INDEX_FILE` of `git commit -a`. omerta searched the commit's index for the values of the inner repository's env files. To check the inner one from such a hook, run omerta without them: `env -u GIT_DIR -u GIT_INDEX_FILE omerta -C vendor check`.
- An env file pattern of `--env-file` that cannot be read is a usage error, printed with the usage.
- Every argument after the first `--` is a PATH, wherever the `--` is: `omerta -- check`, which ran `check`, is a usage error.

### Fixed

Cases where a leak passed:

- A file whose name starts with `-` and is read as options with `-h` among them, such as `-hello.txt` or `-qh`, printed the help where a hook passed it without `--`: nothing was searched, and the hook passed. `-h` is now the help only as an argument of its own, and such a name is a usage error.
- In a hook of a linked worktree, `omerta -C frontend check`, or omerta run from a subfolder, read no env file of the root and passed a staged secret: `git commit` gives its hooks `GIT_DIR` alone there, with which git takes the folder it runs in for the root.
- After `git add -N .env`, the env file counted as tracked and its values were no longer searched for, so that a key staged in another file passed. An entry of `git add -N` holds no content: its file stays a source, and nothing of it is reported.
- With `diff.ignoreSubmodules` set to `all`, or `ignore = all` in `.gitmodules`, a value in the path of a submodule passed `check` and `history`.
- `omerta history` did not report a tracked env file that a commit puts in the place of a submodule.
- Of content of 4 GiB or more, only a part was searched.
- A value with a NUL character was reported wherever its part before the NUL was, and a value that starts with one ended every run with an unexpected error: each value of an env file in UTF-16 without a byte order mark does.
- With a key given twice, a form that two of its values share, such as a URL with and without its trailing slash, counted for the first only: `omerta history` passed over a commit that wrote the second, or reported a value again that the replaced version already held.
- `omerta docker` took a Dockerfile whose first instruction goes on in the next line (`FROM\` and an indented `scratch`, or a backtick in place of the `\` after ``# escape=` ``) for a note, and passed.
- `omerta docker` passed where a Dockerfile or a `.dockerignore` is a symbolic link that Docker follows otherwise than the disk does. It now follows the links as Docker's client, which sends the files, and its builder, which reads them, each do: a Dockerfile that links to `../recipe` is `recipe` in its own folder, a target is cleaned as text before its links are followed (`sub/../rules` is `rules`), and through a chain of links to folders the builder looks for the ignore file where the client did not send it, so that there is none.
- A linked ignore file or Dockerfile whose name has glob characters counts only where Docker's client, which reads the names it is asked for as patterns, sends it: a `.dockerignore` that links to `r[1]` does not arrive, unless another name matches it. omerta took it for the ignore file and passed, or took a Dockerfile that Docker builds for none. A Dockerfile whose own ignore file links to a name that Docker refuses as a pattern (`r[1`) is no build, as Docker cannot build it, and nor is one named `[a].Dockerfile`, a pattern that does not match its own name: omerta reported the env file in its folder. And such a name matches the names of its folder in bytes, as it does to Docker: `[x]*??` matches `x€`, whose `€` has three.
- Where a folder lists a `Dockerfile` that is no file, a folder or a link that leads to none, Docker builds the `dockerfile` beside it, with `Dockerfile.dockerignore` for its own ignore file. omerta saw no such build, and passed where only `dockerfile.dockerignore` leaves the env file out.
- On a disk that opens a name in any case, `omerta docker` judged a linked env file by the link's spelling, not by the name that its folder lists and that Docker sends, and found no env file under a `docker-contexts` folder that is such a link.
- On Windows, a `.dockerignore` pattern with a `:` is cleaned as Docker's client cleans it: `.\[[:alpha:]]\..\.env` matches nothing to Docker, which copies `.env`, and omerta passed; and `[:alpha:]/.env` leaves out `a/.env`, which omerta reported.

Values in errors:

- A usage error showed what is left of an argument once an option is read from it: for a file named `-quarterly.json`, the rest after `-q`, which holds no whole value to hide. So did the error for a `-C` folder that does not exist.
- A name with a quote, a backslash, a control character or a no-break space was escaped before the values were hidden in it, so that none was.
- The error for an env file pattern of `--env-file=PATTERN` that cannot be read named the pattern, the part of its argument after the `=`, in which a value that the whole argument holds was not hidden.
- An error hides the values of tracked env files and of those that `--env-file` names too, and a folder that cannot be listed no longer ends the reading of the values to hide.

Other:

- `omerta check a.py --json -- b.py` was a usage error: the PATHs can come before, between and after the options.
- `omerta history` prints what it found before an error, as `check` does. It printed the error alone.
- With stdout closed (`>&-`) or on a full disk, a run ended in a traceback. A closed stdout takes nothing and leaves the exit code as it is; a stdout that cannot be written is an error, exit code `2`.
- An argument with half of a character, which Windows allows, ended in a traceback: it is a usage error.
- A `.dockerignore` pattern with many stars, such as `*a*a*a*a*a*a*a*a*b`, kept `omerta docker` running without end on an env file with a long name. Patterns are now matched in a time that their length bounds. More than 1,000 copies of one item in a pattern are an error, as they are to Docker.
- A link made in WSL among a distribution's own files, read from Windows (`\\wsl.localhost\...`), is the error that such a link is on a Windows drive: `omerta docker` took a linked `.dockerignore` there for none, where Docker's Windows client fails the build.
- On Windows, a large blob is read in pieces: one of 256 MiB took 15 seconds, and takes 1.
- `omerta check` with thousands of PATHs, as pre-commit passes with `--all-files`, compared each with every index entry: 2,858 PATHs against 20,000 entries took 8.7 seconds, and take 0.3.

## [0.2.0] - 2026-11-20

### Added

- `omerta docker`: fails when an env file of the working tree, tracked or not, is in the build context of a Dockerfile, whatever git makes of either: tracked, untracked or ignored. Docker reads `.dockerignore`, not `.gitignore`, so `COPY . .` copies a `.env` that git ignores into the image unless `.dockerignore` leaves it out. The patterns are matched as Docker's BuildKit matches them, and a pattern that Docker refuses is an error. A Dockerfile (`Dockerfile`, `Dockerfile.*` or `*.Dockerfile`) is taken to be built from its own folder, with its own `<name>.dockerignore` before the folder's `.dockerignore`.
- The setting `docker-contexts`, which names the folder that a Dockerfile is built from, where it is not the Dockerfile's own, and makes any file a Dockerfile, whatever its name.
- A pre-commit hook, `omerta-docker`, which checks the whole repository at each commit.

### Fixed

- On Windows, a symbolic link whose target is written with `/`, which Windows cannot follow, is skipped as a broken link when env files are looked for, and so is a link in a loop. In a folder that the patterns walk, either ended every run with an error that the folder cannot be listed. An env file whose link leads where omerta cannot reach is reported by its own name, as one that cannot be read.

## [0.1.3] - 2026-11-09

### Fixed

- The pre-commit hook passes `--` before the staged files, so that a file at the root with the name of an option is searched as any other. Without it, a file named `-h` made the hook print its help and pass, and one named `--env-file` took the next file for its pattern, so that `.env` was not read. If you set the hook's `args`, end them with `--`; in a local hook, add `args: [--]`.
- A value whose encoded form is longer than 16,000 bytes, such as a few thousand characters of JSON once percent-encoded, is searched for like any other. It ended every run with an unexpected error.
- An editor's swap file (`*.sw?`) is not read as an env file: with `.env` open in Vim, every run ended with an error on `.env.swp`. A tracked one is still reported as a tracked env file.
- On Windows, a junction to a folder is not followed when env files are looked for, as a symbolic link to a folder is not. With a pattern that names folders, such as `**/.env`, a junction that leads back to a folder above it ended the run with an error, and one that leads elsewhere brought in the env files there.
- A repository whose remote has a `partialclonefilter` but no `promisor` setting is taken for a partial clone, as git takes it: omerta refuses it where git is older than 2.45, which could fetch a missing object there.
- A PATH written under another name of the repository's folder, such as a symbolic link to it or a Windows short name, selects the files it names. It was refused as outside the repository.
- A usage error under `-C` hides the values of the env files of that folder's repository. It took them from the folder omerta was started in, and so repeated a value in an argument, such as a file whose name starts with `-`.

## [0.1.2] - 2026-10-27

### Fixed

- Errors that come before the env files are read hide their values too, as other errors do. A usage error repeated a value in an argument, such as a staged file whose name starts with `-`, which pre-commit passes and which is read as an option; so did the error for a `-C` folder that does not exist, and for a `GIT_INDEX_FILE` that names no file.

## [0.1.1] - 2026-10-26

### Fixed

- The error for an env file that cannot be read or parsed names it with the values of the other env files replaced by their variables' names, as findings do: an env file named after a value of another, such as `.env.<BUCKET>`, showed the value.

## [0.1.0] - 2026-10-25

### Added

- `omerta check`: fails when a value of the project's env files is in the index content of the staged changes, of the paths given, or with `--all` of every index entry.
- `omerta history`: fails when such a value entered any path in the history, or is in a blob under a tag, or in the message of a commit or a tag.
- The values are searched for as written, and as encoded in URLs, JSON and base64, in the files' content and in their paths; a tracked env file is reported as a leak.
- Options `-C`, `--min-chars`, `--env-file`, `--ignore`, `--encoded`/`--no-encoded`, `--json` and `--quiet`, and the settings `min-chars`, `env-files`, `ignore` and `encoded` in `[tool.omerta]` of `pyproject.toml` or in `.omerta.toml`.
- A pre-commit hook, `omerta`.
- Its two dependencies, python-dotenv and hyperscan, pinned to exact versions: a new release of either reaches users only through a release of omerta.

[0.3.0]: https://github.com/shcherbak-ai/omerta/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/shcherbak-ai/omerta/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/shcherbak-ai/omerta/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/shcherbak-ai/omerta/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/shcherbak-ai/omerta/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/shcherbak-ai/omerta/releases/tag/v0.1.0
