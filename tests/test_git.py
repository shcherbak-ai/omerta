"""git: found safely, run with settings that keep its output exact, and read."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import zlib
from pathlib import Path

import pytest

from conftest import GIT_VERSION, Repo
from omerta import git as git_module
from omerta.errors import OmertaError
from omerta.git import (
    Git,
    GitError,
    environment,
    find_executable,
    find_repository,
    is_null,
)

_KEY = "sk-test-0123456789abcdef"


def _fake_git(folder: Path, name: str) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"")
    path.chmod(0o755)
    return str(path)


@pytest.mark.parametrize("windows", [True, False])
def test_git_is_taken_from_path_skipping_relative_current_and_repository_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows: bool
):
    monkeypatch.setattr(git_module, "WINDOWS", windows)
    name = "git.exe" if windows else "git"
    repository = tmp_path / "repo"
    start = tmp_path / "start"
    folders = [
        "relative/bin",
        "",
        str(start),
        str(repository / ".venv" / "Scripts"),
        str(tmp_path / "empty"),
        str(tmp_path / "usr" / "bin"),
        str(tmp_path / "later"),
    ]
    for folder in ("relative/bin", start, repository / ".venv" / "Scripts", "usr/bin", "later"):
        _fake_git(tmp_path / folder, name)
    monkeypatch.chdir(tmp_path)
    found = find_executable(os.pathsep.join(folders), [str(start)], str(repository))
    assert found == str(tmp_path / "usr" / "bin" / name)


def test_a_file_that_is_not_executable_is_no_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(git_module, "WINDOWS", False)
    _fake_git(tmp_path / "a", "git")
    _fake_git(tmp_path / "b", "git")
    monkeypatch.setattr(os, "access", lambda path, mode: "b" in Path(path).parent.name)
    path = os.pathsep.join([str(tmp_path / "a"), str(tmp_path / "b")])
    assert find_executable(path, [], None) == str(tmp_path / "b" / "git")


def test_no_git_on_path_is_an_error(tmp_path: Path):
    with pytest.raises(OmertaError, match="git was not found on PATH"):
        find_executable(str(tmp_path), [], None)


def test_a_folder_on_another_drive_is_not_inside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    def commonpath(paths: list[str]) -> str:
        raise ValueError("Paths don't have the same drive")

    monkeypatch.setattr(os.path, "commonpath", commonpath)
    assert not git_module._inside(str(tmp_path / "a"), str(tmp_path))


def test_the_repository_is_found_upwards_by_its_git_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "top" / "a" / "b").mkdir(parents=True)
    (tmp_path / "top" / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    assert find_repository(str(tmp_path / "top" / "a" / "b")) == str(tmp_path / "top")
    monkeypatch.setattr(os.path, "lexists", lambda path: False)
    assert find_repository(str(tmp_path / "top" / "a")) is None


def test_git_runs_with_literal_pathspecs_no_lazy_fetch_and_the_index_it_is_given(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/next-index")
    # git refuses each of these beside the literal one.
    refused = ("GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")
    for name in refused:
        monkeypatch.setenv(name, "1")
    env = environment()
    # git reads a relative one from the root, where omerta runs it.
    assert env["GIT_INDEX_FILE"] == ".git/next-index"
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    assert env["GIT_LITERAL_PATHSPECS"] == "1"
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"
    assert not env.keys() & set(refused)


def test_an_index_file_that_is_not_there_is_an_error(repo: Repo, monkeypatch: pytest.MonkeyPatch):
    # git would read it as an empty index, and every check would pass.
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/missing-index")
    with pytest.raises(OmertaError, match="GIT_INDEX_FILE names .git/missing-index, which is not"):
        _git(repo).open()


def test_a_git_error_shows_gits_output_with_each_value_replaced():
    error = GitError("diff", 128, f"fatal: bad path {_KEY}\n".encode())
    assert str(error) == "git diff failed with exit status 128"
    assert _KEY not in str(error)
    shown = error.describe(lambda data: data.replace(_KEY.encode(), b"<KEY>"))
    assert shown == "git diff failed with exit status 128:\nfatal: bad path <KEY>"
    assert (
        GitError("log", 1, b"  \n").describe(lambda data: data)
        == "git log failed with exit status 1"
    )


def _git(repo: Repo, folder: Path | None = None) -> Git:
    executable = shutil.which("git")
    assert executable is not None
    where = str(folder or repo.path)
    return Git(executable, where, environment())


def _with_version(monkeypatch: pytest.MonkeyPatch, output: bytes) -> None:
    run = Git.run

    def fake(self: Git, *args: str, **kwargs) -> bytes:
        return output if args == ("version",) else run(self, *args, **kwargs)

    monkeypatch.setattr(Git, "run", fake)


def test_open_reads_the_version_and_finds_the_root_from_a_subfolder(repo: Repo):
    (repo.path / "a" / "b").mkdir(parents=True)
    git = _git(repo, repo.path / "a" / "b")
    git.open()
    assert git.version >= (2, 31)
    assert os.path.samefile(git.top, repo.path)


def _worktree(repo: Repo) -> Path:
    """A linked worktree of the repository, with a subfolder."""
    repo.commit("start")
    linked = repo.path.parent / "linked"
    repo.git("worktree", "add", "-q", str(linked), "-b", "linked")
    (linked / "frontend").mkdir()
    return linked


def test_git_dir_is_dropped_where_git_finds_the_same_repository_without_it(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    # As a hook of `git commit` has it in a linked worktree: git would take the
    # folder it runs in for the root.
    linked = _worktree(repo)
    git_dir = repo.git("rev-parse", "--absolute-git-dir", cwd=linked).strip()
    monkeypatch.setenv("GIT_DIR", git_dir)
    for folder in (linked, linked / "frontend"):
        git = _git(repo, folder)
        git.open()
        assert os.path.samefile(git.top, linked)
        assert "GIT_DIR" not in git.env
    # With GIT_WORK_TREE, git has the root from it.
    monkeypatch.setenv("GIT_WORK_TREE", str(linked))
    git = _git(repo, linked / "frontend")
    git.open()
    assert os.path.samefile(git.top, linked)
    assert git.env["GIT_DIR"] == git_dir


def test_a_git_dir_is_kept_in_a_folder_of_no_repository(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo.write("app.py", "x = 1\n")
    repo.add("app.py")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    nowhere = tmp_path / "nowhere"
    nowhere.mkdir()
    monkeypatch.setenv("GIT_DIR", str(repo.path / ".git"))
    git = _git(repo, nowhere)
    git.open()
    assert git.top == str(nowhere)
    assert [entry.path for entry in git.index()] == [b"app.py"]


def test_a_git_dir_of_another_repository_than_the_folders_is_an_error(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # git would take the folder for the root of the repository that GIT_DIR
    # names: that one's index, and this one's env files.
    other = Repo(tmp_path / "other")
    (other.path / "sub").mkdir()
    monkeypatch.setenv("GIT_DIR", str(repo.path / ".git"))
    for folder in (other.path, other.path / "sub"):
        with pytest.raises(OmertaError, match="GIT_DIR names another repository"):
            _git(repo, folder).open()
    # With GIT_WORK_TREE, git has the root from it, wherever it runs.
    monkeypatch.setenv("GIT_WORK_TREE", str(repo.path))
    git = _git(repo, other.path)
    git.open()
    assert os.path.samefile(git.top, repo.path)


def test_an_index_file_of_another_repository_is_an_error(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo.write("app.py", "x = 1\n")
    repo.add("app.py")
    own = repo.path / ".git" / "index"
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    # An index that a tool keeps, in the working tree or in no repository, is this one's.
    for folder in (repo.path, tmp_path / "nowhere"):
        folder.mkdir(exist_ok=True)
        shutil.copy(own, folder / "an-index")
        monkeypatch.setenv("GIT_INDEX_FILE", str(folder / "an-index"))
        git = _git(repo)
        git.open()
        assert [entry.path for entry in git.index()] == [b"app.py"]
    # As a hook of `git commit -a` has it, for a repository inside the one that commits.
    monkeypatch.setenv("GIT_INDEX_FILE", str(own))
    inner = Repo(repo.path / "vendor")
    with pytest.raises(OmertaError, match="GIT_INDEX_FILE names the index of another repository"):
        _git(repo, inner.path).open()


def test_a_folder_inside_the_git_directory_is_an_error(repo: Repo, monkeypatch: pytest.MonkeyPatch):
    _worktree(repo)
    git_dir = repo.path / ".git"
    for folder in (git_dir, git_dir / "refs", git_dir / "worktrees" / "linked"):
        with pytest.raises(OmertaError, match="inside the repository's git directory"):
            _git(repo, folder).open()
    # As a hook of `git push` runs in the repository that it pushes to.
    monkeypatch.setenv("GIT_DIR", ".")
    with pytest.raises(OmertaError, match="inside the repository's git directory"):
        _git(repo, git_dir).open()


def test_a_bare_repositorys_folder_for_a_linked_worktree_is_an_error(repo: Repo, tmp_path: Path):
    repo.commit("start")
    bare = tmp_path / "bare.git"
    repo.git("clone", "-q", "--bare", str(repo.path), str(bare))
    repo.git("worktree", "add", "-q", str(tmp_path / "linked"), "-b", "linked", cwd=bare)
    # git calls it bare, as the repository is, but it has the worktree's index.
    for folder in (bare / "worktrees" / "linked", bare / "worktrees" / "linked" / "logs"):
        with pytest.raises(OmertaError, match="inside the repository's git directory"):
            _git(repo, folder).open()
    # The repository's own folders are searched as a bare repository is.
    for folder in (bare, bare / "worktrees", bare / "refs"):
        git = _git(repo, folder)
        git.open()
        assert git.top == str(folder)
    linked = _git(repo, tmp_path / "linked")
    linked.open()
    assert os.path.samefile(linked.top, tmp_path / "linked")


def test_a_git_directory_that_names_its_working_tree_leads_to_it(repo: Repo):
    # As that of a submodule does.
    repo.git("config", "core.worktree", "..")
    git = _git(repo, repo.path / ".git" / "refs")
    git.open()
    assert os.path.samefile(git.top, repo.path)


@pytest.mark.parametrize(
    ("output", "problem"),
    [
        (b"git version 2.30.9\n", "git 2.30.9 is older than 2.31"),
        (b"git version 2\n", "the version of git cannot be read"),
        (b"", "the version of git cannot be read"),
    ],
)
def test_a_git_too_old_or_unknown_is_an_error(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, output: bytes, problem: str
):
    _with_version(monkeypatch, output)
    with pytest.raises(OmertaError, match=problem):
        _git(repo).open()


def test_an_older_git_works_where_nothing_can_be_fetched(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
):
    _with_version(monkeypatch, b"git version 2.31.1 (Apple Git-130)\n")
    git = _git(repo)
    git.open()
    assert git.version == (2, 31, 1)


def test_outside_a_repository_git_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    git = Git(shutil.which("git") or "git", str(tmp_path), environment())
    with pytest.raises(GitError, match="git rev-parse failed") as error:
        git.open()
    assert b"not a git repository" in error.value.stderr


def test_a_git_inside_the_repository_is_refused(repo: Repo, monkeypatch: pytest.MonkeyPatch):
    # A git that runs only from its own installation stands in for the one in
    # the repository, which is never run.
    real, run = shutil.which("git") or "", Git.run

    def run_real(self: Git, *args: str, **kwargs) -> bytes:
        return run(Git(real, self.folder, self.env), *args, **kwargs)

    monkeypatch.setattr(Git, "run", run_real)
    planted = repo.path / "tools" / "git.exe"
    git = Git(str(planted), str(repo.path), environment())
    with pytest.raises(OmertaError, match="inside the repository"):
        git.open()


def test_promisor_remotes_make_a_partial_clone(repo: Repo):
    git = _git(repo)
    assert not git.is_partial_clone()
    repo.git("config", "remote.origin.promisor", "false")
    assert not git.is_partial_clone()
    repo.git("config", "remote.my remote.promisor", "yes")
    assert git.is_partial_clone()
    repo.git("config", "--unset", "remote.my remote.promisor")
    repo.git("config", "extensions.partialClone", "origin")
    assert git.is_partial_clone()
    repo.git("config", "--unset", "extensions.partialClone")
    assert not git.is_partial_clone()
    # git fetches from a remote that has a filter, whatever its promisor says.
    repo.git("config", "remote.origin.partialclonefilter", "blob:none")
    assert git.is_partial_clone()


def _source(tmp_path: Path) -> Repo:
    source = Repo(tmp_path / "source")
    source.git("config", "uploadpack.allowFilter", "true")
    source.write("old.txt", "old\n")
    source.add("old.txt")
    source.commit("old")
    source.git("rm", "-q", "old.txt")
    source.write("new.txt", "new\n")
    source.add("new.txt")
    source.commit("new")
    return source


@pytest.mark.parametrize("filter_only", [False, True], ids=["as cloned", "filter only"])
def test_an_older_git_is_refused_in_a_partial_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filter_only: bool
):
    source = _source(tmp_path)
    clone = tmp_path / "clone"
    source.git("clone", "-q", "--filter=blob:none", source.path.as_uri(), str(clone))
    if filter_only:
        # git still fetches from a remote that has only its filter left. An
        # older git's clone sets the extension too, a newer one's does not.
        for name in ("remote.origin.promisor", "extensions.partialClone"):
            subprocess.run(["git", "config", "--unset-all", name], cwd=clone, check=False)
    _with_version(monkeypatch, b"git version 2.44.2\n")
    git = Git(shutil.which("git") or "", str(clone), environment())
    with pytest.raises(OmertaError, match="partial clone.*git 2.44.2 can fetch.*2.45"):
        git.open()


def test_a_missing_object_is_an_error_never_a_fetch(tmp_path: Path):
    source = _source(tmp_path)
    clone = tmp_path / "clone"
    source.git("clone", "-q", "--filter=blob:none", source.path.as_uri(), str(clone))
    git = Git(shutil.which("git") or "", str(clone), environment())
    if GIT_VERSION < (2, 45):
        # This git would fetch what it reads: omerta does not run it here.
        with pytest.raises(OmertaError, match="partial clone"):
            git.open()
        return
    git.open()
    old = source.oid("HEAD~1:old.txt")
    with pytest.raises(OmertaError, match=f"git object {old} cannot be read"):
        list(git.objects([old]))
    with pytest.raises(OmertaError, match=f"git object {old} cannot be read"):
        list(git.objects([old], check=True))
    # Nothing was fetched: the clone still lacks it.
    missing = subprocess.run(
        ["git", "cat-file", "-e", old],
        cwd=clone,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        capture_output=True,
        check=False,
    )
    assert missing.returncode != 0


def test_a_shallow_clone_is_known(tmp_path: Path):
    source = _source(tmp_path)
    clone = tmp_path / "clone"
    source.git("clone", "-q", "--depth", "1", source.path.as_uri(), str(clone))
    shallow = Git(shutil.which("git") or "", str(clone), environment())
    shallow.open()
    assert shallow.is_shallow()
    full = _git(source)
    full.open()
    assert not full.is_shallow()


def test_objects_are_read_in_order_with_their_types(repo: Repo):
    blob = repo.blob(b"line\n\x00binary")
    empty = repo.blob(b"")
    git = _git(repo)
    git.open()
    assert list(git.objects([blob, empty, blob])) == [
        (blob, "blob", b"line\n\x00binary"),
        (empty, "blob", b""),
        (blob, "blob", b"line\n\x00binary"),
    ]
    assert list(git.objects([blob], check=True)) == [(blob, "blob", b"")]


def test_a_large_object_is_read_in_pieces(repo: Repo, monkeypatch: pytest.MonkeyPatch):
    # On Windows, one read of a pipe takes time that grows with the square of its size.
    data = bytes(range(256)) * (2 * git_module.PIECE // 256) + b"end"
    blob = repo.blob(data)
    git = _git(repo)
    git.open()
    sizes: list[int] = []

    class Stream(io.BytesIO):
        """git's output, which notes how much each read asks for."""

        def read(self, size: int | None = -1, /) -> bytes:
            sizes.append(size or 0)
            return super().read(size)

    monkeypatch.setattr(
        git_module,
        "_output",
        lambda process: Stream(process.communicate()[0]),
    )
    assert list(git.objects([blob])) == [(blob, "blob", data)]
    assert sizes == [git_module.PIECE, git_module.PIECE, 3, 1]


def test_a_reader_stopped_early_stops_git(repo: Repo):
    # More IDs than the pipes hold, so that git is stopped while they are written.
    blob = repo.blob(b"x" * 4096)
    git = _git(repo)
    git.open()
    reader = git.objects([blob] * 100_000)
    assert next(reader)[0] == blob
    reader.close()


@pytest.mark.parametrize(
    "output", [b"1234 blob 10\nshort\n", b"1234 blob 5\nshortX"], ids=["short", "no newline"]
)
def test_an_object_cut_short_is_an_error(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, output: bytes
):
    git = _git(repo)
    git.open()

    class Process:
        """A git that stops in the middle of an object, yet exits without an error."""

        def __init__(self, *args, **kwargs) -> None:
            self.stdout = io.BytesIO(output)

        def kill(self) -> None:
            pass

        def wait(self) -> int:
            return 0

    monkeypatch.setattr(subprocess, "Popen", Process)
    with pytest.raises(OmertaError, match="git object 1234 cannot be read"):
        list(git.objects(["1234"]))


def test_a_git_that_stops_inside_an_object_is_reported_with_its_error(repo: Repo):
    data = bytes(range(256)) * 40
    blob = repo.blob(data)
    # The object's header and the start of its content: git announces the
    # object, and stops where the content breaks off.
    loose = repo.path / ".git" / "objects" / blob[:2] / blob[2:]
    loose.chmod(0o644)
    loose.write_bytes(zlib.compress(b"blob %d\0" % len(data) + data)[:40])
    git = _git(repo)
    git.open()
    with pytest.raises(GitError, match="git cat-file failed with exit status 128") as failure:
        list(git.objects([blob]))
    assert failure.value.stderr.startswith(b"fatal:")


def test_null_object_ids():
    assert is_null("0" * 40)
    assert is_null("0" * 64)
    assert not is_null("0" * 39 + "1")
