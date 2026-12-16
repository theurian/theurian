"""File-backed secret storage (ADR-0011, SEC-4).

A 0600 file inside a 0700 directory. This is the fallback backend, and it is a
*supported* configuration rather than a degraded one: a headless Linux box often
has no Secret Service, and refusing to run there would be worse than storing a
loopback token in a file only its owner can read.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final, final

from theurian.domain.errors import SecurityError
from theurian.security.env_file import TOKEN_KEY as _TOKEN_KEY
from theurian.security.existence import exists, is_symlink
from theurian.security.no_follow import (
    is_a_symbolic_link_refusal,
    open_for_reading_without_following_a_link,
    open_without_following_a_link,
)
from theurian.security.paths import ensure_private_mode, is_world_accessible
from theurian.security.regular_file import (
    IrregularArtefactError,
    shape_that_is_not_a_regular_file,
)

#: The token file, relative to the data directory. Re-exported from
#: :mod:`theurian.security.env_file`, which is where the application layer
#: reaches it without importing an adapter (ADR-0003).
TOKEN_KEY: Final = _TOKEN_KEY

_SECRET_MODE: Final = 0o600
_DIRECTORY_MODE: Final = 0o700


def _planted_shape(path: Path) -> str | None:
    """What is at ``path`` when it is not a regular file, or ``None``.

    **Answers about a name, and is used only to word a refusal that has already
    happened.** Every decision to refuse in this module is made from a
    descriptor; this is the one place a name is asked anything, and it runs after
    the kernel has declined the open -- so the swap window a path check normally
    opens has nothing left to change. ``None`` for a ``stat`` that cannot answer,
    which leaves the original ``OSError`` to be re-raised as it was.

    The **verdict** vocabulary, not the stall one, so a directory is a member:
    ``O_WRONLY`` refuses one with ``EISDIR``, which arrives here with no shape at
    all, and "Is a directory" is not a sentence that tells an operator the token's
    own name has a directory at it (#586 round two, H-3).
    """
    try:
        return shape_that_is_not_a_regular_file(path.stat().st_mode)
    except OSError:
        return None


class SecretPathIsASymbolicLinkError(SecurityError):
    """The secret's path is a symbolic link, so neither writing nor reading it is safe.

    **Raised by both sides, because closing one leaves the whole attack running.**

    *Write.* ``FileSecretStore.set`` opened with ``O_WRONLY | O_CREAT | O_TRUNC``
    and no ``O_NOFOLLOW``, so an attacker who could write to ``<data_dir>/auth``
    at the moment a token was minted planted a dangling link there and received
    the freshly minted token in a file of their choosing -- ``theurian setup``'s
    own ``apply_token`` doing the writing, and ``theurian doctor`` afterwards
    reporting ``satisfied`` because the file it stat'ed was 0600 (#371, measured).
    Tightening ``auth`` to 0700 first does not defend it: the tightening happens
    after the attacker's write bit has already been used.

    *Read.* The same plant pointed at a file the attacker had **already written**
    needs no minting at all. ``get`` followed the link and handed back the
    attacker's value; ``daemon.runner.ensure_token`` re-mints only when there is
    no token, so it accepted that value and the daemon served it as its bearer
    token; and ``probe_token_storage`` reported satisfied, since ``is_file()``
    follows the link and every mode it stats afterwards is the attacker's own.
    Measured on this branch with the write side already fixed -- which made it
    *worse* in one respect, because ``theurian auth rotate`` then refused the link
    too and nothing an operator could run replaced it (security round one,
    HIGH-1).

    Refused rather than repaired, on both sides. Unlinking the link and writing
    the real file would put the token where it belongs but leave the operator
    unaware that something with write access to their data directory had been
    waiting for it; the refusal is what makes that visible, and it is the posture
    :class:`InsecureSecretPermissionsError` beside it already takes about a mode.

    **Not the whole of #371**, and the two remainders are different shapes:

    * the *substitution* face -- an attacker unlinking ``mcp-token`` and leaving
      their own 0600 regular file, which ``set`` then truncates and overwrites and
      ``get`` reads without complaint. It is not a symbolic link, so no
      ``O_NOFOLLOW`` sees it; what it needs is ``setup`` declining to mint into a
      group- or other-writable ``auth`` directory at all
      ([#573](https://github.com/theurian/theurian/issues/573)), a different guard
      in a different place;
    * the *prefix* face -- a link at ``auth/`` rather than at the secret's own
      name. ``O_NOFOLLOW`` constrains the final component, so both sides follow it
      ([#577](https://github.com/theurian/theurian/issues/577)).

    The message says "writing" nowhere: one type serves both call sites, and a
    sentence naming the wrong verb is what a reader would act on.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        # "put it there" and not "put it there to receive the token": the same
        # link serves both the write attack and the read one, and the earlier
        # wording described only the first. An operator meeting this from `get`
        # is holding a token somebody else chose, which is the reverse direction.
        #
        # The cure names `theurian auth rotate`, which is correct because
        # `TOKEN_KEY` is the only key this store ever holds -- `git grep -n
        # "\.set(\|\.get(" -- packages/theurian-core/src` over the secret-store
        # callers returns `TOKEN_KEY` at every one (2026-09-05). A second key
        # would make this remedy name a command that does not rotate it, so a
        # `SecretStore` gaining one has to revisit this line.
        self.remedy = (
            f"Remove the symbolic link at {path} and run `theurian auth rotate` to mint a "
            f"fresh token. Something with write access to {path.parent} put it there, so "
            f"check that directory's permissions (it should be 0700) before rotating -- and "
            f"treat any token in use since it appeared as compromised."
        )
        super().__init__(
            f"{path.name} is a symbolic link, not a secret file. Theurian refuses to touch "
            f"it: writing would send the token through the link to whatever it names, and "
            f"reading would hand back whatever somebody else put there."
        )


class SecretPathIsNotAFileError(SecurityError):
    """The secret's path holds a named pipe, socket, device or directory (#586).

    :class:`SecretPathIsASymbolicLinkError`'s sibling, and it exists because
    ``O_NOFOLLOW`` answers a different question. A named pipe is not a link, so
    the link guard waved it through and the open **waited**: measured 2026-09-06
    with a 0600 pipe at ``<data_dir>/auth/mcp-token`` (at 0644 the
    world-readable guard pre-empts it), ``theurian daemon start --foreground
    --json`` published zero bytes on both channels and never returned, *after*
    taking the daemon lock -- so every later starter read a stale holder --
    and ``theurian auth rotate --json`` did the same.

    **Refused rather than replaced, the posture both neighbours already take.**
    Unlinking the artefact and minting into its place would leave the operator
    unaware that something with write access to their data directory had put it
    there, which is the whole signal.

    **A directory is a member, and adding it is round two's H-3.** The shape
    vocabulary this class was first wired to -- ``unbounded_shape``, which answers
    *"will a read of this wait?"* -- excludes one on purpose, so a ``mkdir`` at
    the token's name reached ``get``'s ``read`` as a bare ``IsADirectoryError``
    and ``auth rotate --json`` published it as a traceback with an empty machine
    channel. ``shape_that_is_not_a_regular_file`` is the verdict vocabulary and
    names it.

    The remedy is not the link's. That one says "remove the symbolic link", which
    is false here and would send a reader looking for something that is not
    there; and it treats the token as compromised, which a pipe does not
    establish -- nothing was ever read through it. What both share is the
    directory-permissions check, because whoever planted this had the same write
    access.
    """

    def __init__(self, path: Path, shape: str) -> None:
        self.path = path
        self.shape = shape
        # `ls -ld` and not `ls -l`: a directory is a member of this class now, and
        # `ls -l` on one lists what is *inside* it rather than describing the
        # artefact the operator was told to look at.
        self.remedy = (
            f"Remove {path} and run `theurian auth rotate` to mint a fresh token; "
            f"`ls -ld {path}` shows what is at the path now. Something with write access "
            f"to {path.parent} put it there, so check that directory's permissions (it "
            f"should be 0700) before rotating."
        )
        super().__init__(
            f"{path.name} is {shape}, not a secret file. Theurian refuses to touch it: "
            f"reading would wait for whoever holds the other end, and writing would send "
            f"the token there."
        )


class InsecureSecretPermissionsError(SecurityError):
    """A stored secret is readable by other local users.

    Refused rather than repaired-and-used: a token that other accounts have
    already been able to read is not a credential any more, and silently
    tightening the mode would hide that fact.
    """

    def __init__(self, path: Path, mode: int) -> None:
        self.path = path
        self.mode = mode
        super().__init__(
            f"{path} has mode {mode:04o} and is readable by other users. "
            f"Rotate it with `theurian auth rotate`; tightening the mode is not "
            f"enough once it has been exposed."
        )


@final
class FileSecretStore:
    """Stores secrets as 0600 files under a 0700 directory."""

    backend_id = "file"

    def __init__(self, data_dir: Path) -> None:
        self._root = data_dir / "auth"

    def _path(self, key: str) -> Path:
        # Keys are internal constants, never user input, but a key containing a
        # separator would silently write outside the auth directory.
        if "/" in key or "\\" in key or key.startswith("."):
            msg = f"Invalid secret key: {key!r}"
            raise SecurityError(msg)
        return self._root / key

    async def get(self, key: str) -> str | None:
        """Read a secret, refusing to read one through a symbolic link.

        **The read twin of :meth:`set`, and it is not decoration** (security round
        one, HIGH-1). Guarding only the write left the whole attack standing with
        the credential still in play: measured with a link at this path naming an
        attacker-owned 0600 file, ``get`` returned the attacker's value,
        ``daemon.runner.ensure_token`` therefore never re-minted -- it mints only
        when there is *no* token -- so the daemon served that value as its bearer
        token, and ``probe_token_storage`` reported the whole arrangement
        *satisfied*, because ``is_file()`` follows the link and every mode it then
        stats is the one the attacker chose. The write refusal made it worse
        rather than better in one respect: ``theurian auth rotate`` declines the
        link too, so nothing the operator can run replaces it.

        ``O_NOFOLLOW`` rather than an ``is_symlink()`` probe, for the reason
        :meth:`set` gives: a probe decides about a path before the call that acts
        on it, and this directory's write bit is exactly what the attacker has.

        The existing checks keep their order.
        :func:`~theurian.security.existence.exists` answers "no secret yet" with
        ``None`` only for ``ENOENT`` and ``ENOTDIR`` -- and note it answers
        ``False`` for a *dangling* link, so that shape is a missing token rather
        than a refusal, which is correct: nothing was stored and nothing was read.
        **Every other errno raises, because "no secret" is what mints one**
        (#1042): on 3.14, ``Path.exists()`` answered ``False`` for an ``auth/``
        at ``0o000`` or ``0o600``, and ``daemon.runner.ensure_token`` and
        ``setup_steps.apply_token`` each replaced the stored token (measured).
        A **prefix loop** raises ``ELOOP`` from that probe, before the open, and
        ``is_world_accessible``'s ``stat`` would raise it next: either call keeps
        a loop above this file from reaching the open -- the read side's whole
        ELOOP attribution, recorded on :mod:`theurian.security.no_follow` and
        pinned by ``test_no_follow_writes.py``. A link at the secret's own name
        whose target that probe cannot examine -- a link to itself, a target
        under a ``0o000`` directory, an over-long target -- raises there too,
        and is refused as the link it is, whatever the errno.

        **The two refusals are ordered, and the order decides which one a planted
        link produces** (round two, security M-5). ``is_world_accessible`` runs
        *before* the open, and it follows the link -- so a link naming a
        world-readable target raises :class:`InsecureSecretPermissionsError`, not
        the symbolic-link refusal, and that error reports the **target's** mode as
        though it were the token's. It is the safer of the two orders (a secret
        other accounts can already read is refused whatever else is wrong with the
        path) and it is not the more informative one; the arrangement is recorded
        rather than reordered, because moving the link check first would let a
        world-readable *regular* token file through on the same code path if the
        symlink arm ever grew a non-refusing branch.

        **The final-component bound applies here exactly as it does to**
        :meth:`set`: ``O_NOFOLLOW`` refuses a link at the secret's own name, and a
        symbolic link at ``auth/`` itself is followed
        ([#577](https://github.com/theurian/theurian/issues/577)).

        **The shape refusal is the third arm, and it is not the link one**
        (#586). A named pipe here is no symbolic link, so ``O_NOFOLLOW`` waved it
        through and this open *waited* -- see
        :class:`SecretPathIsNotAFileError` for what that did to ``daemon start``.
        It sits after the mode check for the same reason the link arm does: a
        secret other accounts can already read is refused whatever else is wrong
        with the path. A pipe created at the default umask is ``0644`` and so is
        caught by that earlier check; at ``0600`` it reaches this one.

        Raises:
            InsecureSecretPermissionsError: If the file -- or, through a link, the
                file it names -- is group- or world-accessible. Checked before the
                open, so wherever the target can be stat'ed it pre-empts the two
                refusals below.
            SecretPathIsASymbolicLinkError: If the secret's own name is a symbolic
                link whose target cannot be examined, or exists and is not
                world-accessible.
            SecretPathIsNotAFileError: If it is a named pipe, a socket or a
                device.
            OSError: For every other way the existence probe, the open or the
                read can fail.
        """
        path = self._path(key)
        try:
            if not exists(path):
                return None
        except OSError as exc:
            # `is_symlink` is an `lstat`, so it asks about the name itself: a
            # link there is refused whatever errno its target raised. A loop or
            # an unsearchable directory above the name fails the `lstat` too,
            # and that propagates.
            if is_symlink(path):
                raise SecretPathIsASymbolicLinkError(path) from exc
            raise

        if is_world_accessible(path):
            raise InsecureSecretPermissionsError(path, path.stat().st_mode & 0o777)

        try:
            descriptor = open_for_reading_without_following_a_link(path)
        except IrregularArtefactError as exc:
            # Ahead of the `OSError` arm below, which it is a subclass of: the
            # link cure names a link that is not there, and this one must not be
            # taken by a bare `raise` either -- an `OSError` reaching `daemon
            # start` is graded without ever naming what is at the path.
            raise SecretPathIsNotAFileError(path, exc.shape) from exc
        except OSError as exc:
            if is_a_symbolic_link_refusal(exc):
                raise SecretPathIsASymbolicLinkError(path) from exc
            # The same fallback `set` carries, and it was missing here (#586
            # round two, H-3): an open the kernel declines before a descriptor
            # exists leaves nothing to `fstat`, and the errno alone names no
            # artefact.
            shape = _planted_shape(path)
            if shape is not None:
                raise SecretPathIsNotAFileError(path, shape) from exc
            raise
        try:
            # **A directory reaches here and the opener does not refuse it.**
            # `assert_a_regular_file` asks the *stall* vocabulary, where a
            # directory is deliberately absent, so `O_RDONLY` returns a
            # descriptor for one and the `read` below would raise a bare
            # `IsADirectoryError` -- which escaped `auth rotate --json` as a
            # traceback with an empty machine channel. Asked of the descriptor
            # rather than the name, so the answer is about what was opened.
            directory = shape_that_is_not_a_regular_file(os.fstat(descriptor).st_mode)
            if directory is not None:
                raise SecretPathIsNotAFileError(path, directory)
        except BaseException:
            os.close(descriptor)
            raise
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            return handle.read().strip()

    async def set(self, key: str, value: str) -> None:
        """Write a secret with restrictive permissions, refusing a symbolic link.

        The file is created with 0600 *before* anything is written to it. Writing
        first and chmod-ing after leaves a window in which the secret exists at
        the default umask.

        ``O_NOFOLLOW`` is what keeps that mode meaningful (#371): without it the
        open followed a link planted at the secret's name and created the 0600
        file wherever the link pointed, so every guarantee this method makes was
        about a file in somebody else's directory. The refusal is the open itself
        rather than an ``is_symlink()`` check beside it, because a check is a
        decision taken before the call it describes and the window between the two
        is one an attacker with the directory's write bit picks.

        It covers the final component only, the bound
        :mod:`theurian.security.no_follow` records: a symlinked ``auth``
        directory is still followed. No containment check applies here at all --
        this is the per-user data directory, not a project tree -- so the link at
        the leaf is the whole of what is refused.

        **The shape refusal is the other half of #586's token face, and the write
        side needed both parts of it.** ``O_NONBLOCK`` alone answers a
        *reader-less* pipe with ``ENXIO`` -- the refusal ``connection
        .LOCK_OPEN_FLAGS`` and ``daemon/instance.py`` already rely on -- but a
        pipe with a reader attached takes the open without complaint (measured
        2026-09-06), and the token would then be written into somebody's pipe.
        The ``fstat`` inside the opener is what refuses that, and ``auth rotate``
        publishes the artefact rather than an errno.

        Raises:
            SecretPathIsASymbolicLinkError: If the secret's own name is a
                symbolic link.
            SecretPathIsNotAFileError: If it is a named pipe, a socket or a
                device.
            OSError: For every other way the open or the write can fail, which is
                what it was before.
        """
        self._root.mkdir(parents=True, exist_ok=True, mode=_DIRECTORY_MODE)
        ensure_private_mode(self._root, mode=_DIRECTORY_MODE)

        path = self._path(key)
        try:
            descriptor = open_without_following_a_link(path, mode=_SECRET_MODE)
        except IrregularArtefactError as exc:
            raise SecretPathIsNotAFileError(path, exc.shape) from exc
        except OSError as exc:
            if is_a_symbolic_link_refusal(exc):
                raise SecretPathIsASymbolicLinkError(path) from exc
            shape = _planted_shape(path)
            if shape is not None:
                # The `ENXIO` arm. `O_WRONLY | O_NONBLOCK` on a reader-less pipe
                # refuses *before* a descriptor exists, so there is nothing to
                # `fstat` and the errno names nothing: its `strerror` is "Device
                # not configured", which `daemon/instance.py` records meeting on
                # the same artefact. The shape is looked up from the name here --
                # a question this module never asks to decide whether to open,
                # only to word a refusal the kernel has already made.
                raise SecretPathIsNotAFileError(path, shape) from exc
            raise
        try:
            os.write(descriptor, value.encode("utf-8"))
        finally:
            os.close(descriptor)

        # An existing file keeps its old mode through O_CREAT, so this covers
        # the case where the secret is being replaced rather than created.
        ensure_private_mode(path, mode=_SECRET_MODE)

    async def delete(self, key: str) -> None:
        """Remove a secret. Deleting a missing key is not an error."""
        self._path(key).unlink(missing_ok=True)


def default_data_dir() -> Path:
    """The per-user Theurian data directory.

    ``THEURIAN_DATA_DIR`` overrides it, which is what lets tests and the e2e
    suite run against a disposable profile instead of the developer's own.
    """
    override = os.environ.get("THEURIAN_DATA_DIR")
    return Path(override) if override else Path.home() / ".theurian"


# `env_file_contents` used to be re-exported from here, and this adapter never
# called it. A whole-file renderer reachable as public API is #128 waiting for
# its next caller: the defect was that the file was rendered rather than merged,
# and the function that renders it is correct only where there is no file yet.
# It lives in `theurian.security.env_file` beside `merge_env_file`, which is
# where a reader meets the choice between them.
__all__ = [
    "TOKEN_KEY",
    "FileSecretStore",
    "InsecureSecretPermissionsError",
    "SecretPathIsASymbolicLinkError",
    "SecretPathIsNotAFileError",
    "default_data_dir",
]
