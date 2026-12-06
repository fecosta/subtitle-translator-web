"""``subtitle-web`` command: serve the app and run maintenance tasks."""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import sys
import tarfile
import time
from pathlib import Path

from .sanitize import install_log_redaction


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .config import load_config
    from .web.app import create_app

    config = load_config()
    app = create_app(config)
    uvicorn.run(
        app,
        host=args.host,
        port=args.port or config.port,
        workers=1,  # single process by design: one worker, one database owner
        proxy_headers=False,
        server_header=False,
        log_level=args.log_level,
        timeout_graceful_shutdown=100,
        log_config=None,  # uvicorn logs propagate to the root handler, which redacts
    )
    return 0


def _hash_password(_args: argparse.Namespace) -> int:
    from .auth import hash_password

    if sys.stdin.isatty():
        first = getpass.getpass("New administrator password (min 10 chars): ")
        second = getpass.getpass("Repeat password: ")
        if first != second:
            print("Passwords do not match", file=sys.stderr)
            return 1
    else:
        first = sys.stdin.readline().rstrip("\n")
    try:
        print(hash_password(first))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def _backup(args: argparse.Namespace) -> int:
    """Consistent online backup: SQLite backup API + checkpoints, outputs, uploads
    and the subtitle backups kept by timing adjustments and restores."""
    from .config import load_config
    from .db import Database

    config = load_config()
    destination = Path(args.destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    db_copy = destination / f"app-{stamp}.db"
    Database(config.db_path).backup_to(db_copy)
    archive = destination / f"subtitle-translator-data-{stamp}.tar.gz"
    # The database holds session and job data: keep the archive owner-only.
    archive.touch(mode=0o600, exist_ok=False)
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(db_copy, arcname="app.db")
        for path in (
            config.data_dir / "checkpoints",
            config.data_dir / "outputs",
            config.data_dir / "uploads",
            config.backups_dir,
        ):
            if path.exists():
                tar.add(path, arcname=path.name)
    db_copy.unlink()
    print(str(archive))
    return 0


def _check_storage(_args: argparse.Namespace) -> int:
    from .config import load_config
    from .storage import StorageMonitor

    status = StorageMonitor(load_config()).check(force=True)
    print(json.dumps(status.to_dict(), indent=2))
    return 0 if status.ok else 2


def _prepare_rollback(_args: argparse.Namespace) -> int:
    """Before rolling back to v1.3.x, with the application stopped (docs/deployment.md)."""
    from .config import load_config
    from .db import Database
    from .rollback import RollbackRefused, prepare_rollback

    config = load_config()
    try:
        result = prepare_rollback(Database(config.db_path), config.sync_dir)
    except RollbackRefused as exc:
        print(str(exc), file=sys.stderr)
        return 3
    print(json.dumps(result, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    install_log_redaction()
    parser = argparse.ArgumentParser(prog="subtitle-web")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the web application")
    serve.add_argument("--host", default="0.0.0.0")  # noqa: S104 - container-internal bind
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--log-level", default="info")
    serve.set_defaults(func=_serve)

    hashp = sub.add_parser("hash-password", help="Print a password hash for ST_ADMIN_PASSWORD_HASH")
    hashp.set_defaults(func=_hash_password)

    backup = sub.add_parser("backup", help="Write a consistent backup archive of app data")
    backup.add_argument("destination", help="Directory for the backup archive")
    backup.set_defaults(func=_backup)

    check = sub.add_parser("check-storage", help="Verify the media storage identity")
    check.set_defaults(func=_check_storage)

    rollback = sub.add_parser(
        "prepare-rollback",
        help="Before rolling back to v1.3.x: discard results it would not restrict, expire plans",
    )
    rollback.set_defaults(func=_prepare_rollback)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
