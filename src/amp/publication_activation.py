from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .errors import IntegrityViolation
from .logging import StructuredLogger
from .storage import LockLease, SQLiteLockManager


def swap_publication_link(publish_root: Path, name: str, target: Path) -> None:
    active_link = publish_root / name
    if active_link.exists() and not active_link.is_symlink():
        raise IntegrityViolation(f"publication target already exists and is not a symlink: {active_link}")
    temp_link = publish_root / f".amp-activate-{uuid4().hex}"
    try:
        temp_link.symlink_to(os.path.relpath(target, publish_root))
        os.replace(temp_link, active_link)
    finally:
        temp_link.unlink(missing_ok=True)


def recover_pending_publication(
    connection: sqlite3.Connection, publish_root: Path, name: str
) -> bool:
    intent = connection.execute(
        "SELECT target_root FROM publication_activation_intents WHERE publication_name = ?", (name,)
    ).fetchone()
    if intent is None:
        return False
    committed = connection.execute(
        "SELECT active_root FROM publications WHERE name = ?", (name,)
    ).fetchone()
    link = publish_root / name
    if committed is not None:
        target = Path(committed["active_root"])
        if not target.is_dir():
            raise IntegrityViolation(f"cannot recover publication '{name}': missing committed root {target}")
        if not link.is_symlink() or link.resolve() != target.resolve():
            swap_publication_link(publish_root, name, target)
    elif link.is_symlink() and link.resolve() == Path(intent["target_root"]).resolve():
        link.unlink()
    connection.execute(
        "DELETE FROM publication_activation_intents WHERE publication_name = ?", (name,)
    )
    return True


@contextmanager
def activate_publication(
    connection: sqlite3.Connection,
    lease: LockLease,
    publish_root: Path,
    name: str,
    target: Path,
    logger: StructuredLogger,
    *,
    staging_root: Path | None = None,
) -> Iterator[None]:
    locks = SQLiteLockManager(connection)
    with locks.writing(lease):
        if recover_pending_publication(connection, publish_root, name):
            logger.info("publish.recovery", "restored committed publication", publication=name)
        connection.execute(
            "INSERT INTO publication_activation_intents(publication_name, target_root) VALUES (?, ?)",
            (name, str(target)),
        )
    try:
        with locks.writing(lease):
            if staging_root is not None:
                os.rename(staging_root, target)
            swap_publication_link(publish_root, name, target)
            yield
            connection.execute(
                "DELETE FROM publication_activation_intents WHERE publication_name = ?", (name,)
            )
    except BaseException:
        try:
            with locks.writing(lease):
                if recover_pending_publication(connection, publish_root, name):
                    logger.warning("publish.recovery", "restored committed publication", publication=name)
        except Exception as exc:
            logger.error(
                "publish.recovery", "publication may require repair",
                publication=name, error=str(exc),
            )
        raise
