"""The copy of a folder that Docker reads a Dockerfile and an ignore file from.

BuildKit reads neither from the disk. It asks Docker's client for them by name,
and reads the names in the copy of the folder that arrives, which holds what
the client sent and no more. Two programs follow the links on the way, each in
its own fashion:

- the client, which decides what to send (``FollowLinks`` and ``filterFS`` of
  tonistiigi/fsutil), cleans a link's target as text before it goes on, and
  follows each link once, whatever comes after it in the path;
- the builder, which reads a name in the copy (``RootPath`` of
  containerd/continuity), takes one step along each link of a path at a time,
  has Linux follow the others, and cleans the path in between.

So a file that a link leads to on disk may not arrive, or may not be the one
that the builder reads, or arrive for another name's sake. Each program is
repeated here step by step, as fsutil and continuity 0.5.0 take it.
"""

from __future__ import annotations

import os
import posixpath
import re
from pathlib import Path

from omerta.dockerignore import RefusedError, Sent, clean, names
from omerta.git import WINDOWS

# RootPath gives up on a path after this many symbolic links, and Linux on one
# that it follows itself after this many.
_LINKS = 255
_LINKS_OF_LINUX = 40


class _LostError(Exception):
    """A path that the builder gives up on: through a file, or too many links."""


class WslLinkError(Exception):
    """A link made in WSL, which Windows reads through but Docker's Windows client refuses."""


def asked(dockerfile: str) -> list[str]:
    """The names that BuildKit asks for together to read a Dockerfile, its own ignore file's too.

    It takes a ``dockerfile`` for a ``Dockerfile`` that it cannot read, and asks for both.
    """
    found = [dockerfile, f"{dockerfile}.dockerignore"]
    return [*found, "dockerfile"] if dockerfile == "Dockerfile" else found


class Copy:
    """The copy of a folder that Docker's client sends for some names, as the builder reads it.

    Args:
        root: The folder.
        wanted: The names that BuildKit asks for together, each in the folder.

    Raises:
        UnsupportedError: A name on the way is one that omerta cannot match as
            Docker does, read as a pattern.
        WslLinkError: A link on the way was made in WSL.
    """

    def __init__(self, root: Path, wanted: list[str]) -> None:
        self._root = root
        self._sent: Sent | None = None
        try:
            self._sent = Sent(_followed(root, wanted), _listing(root))
        except RefusedError:
            # The client fails, and the folder does not arrive.
            return

    def file(self, name: str) -> Path | None:
        """The file that the builder reads by a name in the copy, or ``None`` where it reads none.

        Raises:
            UnsupportedError: As above.
            WslLinkError: As above.
        """
        if self._sent is None:
            return None
        try:
            found, _ = self._look(self._sent, self._path(self._sent, name))
        except (RefusedError, _LostError):
            return None
        return found if found is not None and found.is_file() else None

    def _path(self, sent: Sent, name: str) -> str:
        """Where the links of a name lead in the copy, as ``RootPath`` follows them.

        It goes over the path from its start, again and again, until no link is
        left on it.

        Raises:
            _LostError: It gives up.
        """
        path = name
        links = 0
        while True:
            path, followed = self._step(sent, path)
            if not followed:
                return path
            links += followed
            if links > _LINKS:
                raise _LostError

    def _step(self, sent: Sent, path: str) -> tuple[str, int]:
        """A path after a step along each link on it (``walkLinks``), and how many links there were.

        The target of a link takes its place as it is written, links of its
        own and all: Linux follows those as the names after it are looked up,
        so that ``..`` in a link at the end counts from the folder's name in
        the path, not from where the folder is.
        """
        # A target is cleaned only as it is joined to the folder before it.
        at = "/" if path.startswith("/") else ""
        followed = 0
        for part in filter(None, path.split("/")):
            joined = clean(f"{at}/{part}" if at else part)
            here = clean(f"/{joined}")
            target = self._look(sent, here)[1]
            if target is None:
                at = here
                continue
            followed += 1
            at = target if not at or target.startswith("/") else clean(f"{at}/{target}")
        return at, followed

    def _look(self, sent: Sent, path: str) -> tuple[Path | None, str | None]:
        """What is at a path of the copy, as Linux looks it up without following its last name.

        A name is one that its folder lists, spelled as there: the client sends
        each file under its name on disk, and the builder asks for the name it
        reads, byte for byte. So on Windows and macOS, where ``.DOCKERIGNORE``
        opens as ``.dockerignore``, it is no ignore file, as Docker 29.9 builds
        show. An absolute target, and a ``..`` above the copy, lead out of it
        into the builder's own files, where omerta takes nothing to be.

        Returns:
            Where it is on disk, or ``None`` where nothing is there in the copy,
            and the target, for a link.

        Raises:
            _LostError: The path leads through a file, or too many links.
        """
        parts: list[str] = []
        pending = path.split("/")
        followed = 0
        while pending:
            part = pending.pop(0)
            if part in ("", "."):
                continue
            if part == "..":
                if not parts or not self._arrives(sent, "/".join(parts)):
                    return None, None
                parts.pop()
                continue
            if part not in _listing(self._root.joinpath(*parts)):
                return None, None
            parts.append(part)
            here = self._root.joinpath(*parts)
            target = _link(here)
            if target is None and here.is_dir():
                continue
            if not sent.holds("/".join(parts)):
                return None, None
            if not pending:
                return here, target
            followed += 1
            if target is None or followed > _LINKS_OF_LINUX:
                raise _LostError
            if target.startswith("/"):
                return None, None
            parts.pop()
            pending = [*target.split("/"), *pending]
        return self._root.joinpath(*parts), None

    def _arrives(self, sent: Sent, folder: str) -> bool:
        """Whether a folder is in the copy: the client sends it, or something under it."""
        if sent.holds(folder):
            return True
        for path, folders, files in os.walk(self._root.joinpath(*folder.split("/"))):
            inside = Path(path).relative_to(self._root).as_posix()
            if any(sent.holds(f"{inside}/{name}") for name in [*folders, *files]):
                return True
        return False


def _followed(root: Path, wanted: list[str]) -> set[str]:
    """What Docker's client looks for to send some names of a folder (``FollowLinks``).

    Returns:
        The names, and each link and file that they lead to, there or not, as
        paths from the folder with ``/``, ``.`` for the folder itself.

    Raises:
        RefusedError: A name on the way cannot be looked up.
    """
    found: set[str] = set()
    pending = [[name] for name in reversed(wanted)]
    while pending:
        parts = pending.pop()
        for end in range(1, len(parts) + 1):
            targets = _targets(root, parts[: end - 1], parts[end - 1])
            if not targets:
                continue
            path = "/".join(parts[:end])
            if path not in found:
                found.add(path)
                pending += [[*target, *parts[end:]] for target in reversed(targets)]
            break
        else:
            found.add("/".join(parts) or ".")
    return found


def _targets(root: Path, folder: list[str], name: str) -> list[list[str]]:
    """Where a name in a folder leads, each target as the parts of a path from ``root``.

    A name with glob characters is each name of the folder that it matches as a
    pattern, and not itself where it does not match itself.

    Raises:
        RefusedError: The name cannot be looked up, on which the client fails.
    """
    if WINDOWS and any(":" in part for part in folder):
        # No Windows file has such a name, which would be joined as a drive.
        return []
    here = root.joinpath(*folder)
    matched = [name]
    if _is_glob(name):
        # A folder that is a link, reached by such a name, is not listed.
        listed = _listing(here) if not folder or _link(here) is None else []
        matched = [other for other in sorted(listed, key=os.fsencode) if names(name, other)]
    found = []
    for other in matched:
        there = not (WINDOWS and ":" in other) and _is_there(here / other)
        target = _link(here / other) if there else None
        if target is not None:
            found.append(_sought(folder, target))
    return found


def _sought(folder: list[str], target: str) -> list[str]:
    """Where the client looks for the target of a link in a folder, as the parts of a path.

    An absolute target starts from the folder that BuildKit asks for. On
    Windows it is one with a drive, which is taken off, while ``/x`` starts
    from the link's folder, and the drive of ``C:x`` stays, in no folder's
    name, whatever ``..`` comes after it.
    """
    absolute = target.startswith("//" if WINDOWS else "/")
    if WINDOWS and target[1:2] == ":":
        absolute = target[2:3] == "/"
        target = target[2:] if absolute else target[:2] + clean(target[2:])
    path = "/".join(["", *([] if absolute else folder), target])
    return [part for part in posixpath.normpath(path).split("/") if part]


# What Windows answers for a name that no file can have, such as `a|b` (ERROR_INVALID_NAME).
_INVALID_NAME = 123


def _is_there(path: Path) -> bool:
    """Whether something is at a path, as Docker's client looks it up.

    Raises:
        RefusedError: The system does not tell, over a folder that may not be
            entered or a loop of links, and Docker's client fails.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as error:
        if getattr(error, "winerror", 0) == _INVALID_NAME:
            return False
        raise RefusedError from None
    return True


def _is_glob(name: str) -> bool:
    """Whether fsutil takes a name for a glob: it has a ``*``, a ``?`` or a ``[``, not escaped."""
    if not WINDOWS:
        name = re.sub(r"\\.", "", name, flags=re.DOTALL)
    return any(char in name for char in "*?[")


def _listing(folder: Path) -> list[str]:
    """The names that a folder lists, none where it is no folder or cannot be listed."""
    try:
        return os.listdir(folder)
    except OSError:
        return []


# The reparse tag of a link made in WSL (IO_REPARSE_TAG_LX_SYMLINK).
_WSL_LINK = 0xA000001D

# What Windows answers for the target of anything among a WSL distribution's
# own files, a link too, which it reads as a network share (ERROR_INVALID_FUNCTION).
_INVALID_FUNCTION = 1


def _made_in_wsl(path: Path) -> bool:
    """Whether what is at a path is a link made in WSL, by its reparse tag."""
    return getattr(os.lstat(path), "st_reparse_tag", 0) == _WSL_LINK


def _link(path: Path) -> str | None:
    """The target of a symbolic link, or ``None`` where the path is no link, or nothing.

    Docker's Windows client sends a target with ``/`` for ``\\`` and without
    ``\\\\?\\``, so that ``C:\\x`` arrives as ``C:/x``, whose ``C:`` is in no folder.

    Raises:
        WslLinkError: The path is a link made in WSL, on a Windows drive or
            among the distribution's own files (``\\\\wsl.localhost\\...``),
            whose target Python cannot read on Windows, while Windows opens
            the file it leads to on a drive, out of the folder too. Docker's
            Windows client fails the build on one ("invalid file request").
    """
    try:
        target = os.readlink(path)
    except OSError as error:
        if getattr(error, "winerror", 0) == _INVALID_FUNCTION and _made_in_wsl(path):
            raise WslLinkError from None
        return None
    except ValueError:
        # Windows raises it for a reparse point that is neither a link nor a
        # junction: one made in WSL, or a file that OneDrive keeps, a file.
        if _made_in_wsl(path):
            raise WslLinkError from None
        return None
    return target.removeprefix("\\\\?\\").replace("\\", "/") if WINDOWS else target
