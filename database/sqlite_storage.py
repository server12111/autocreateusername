import sqlite3
from contextlib import closing
from pathlib import Path

SIDECARS = ("-wal", "-shm", "-journal")


class CorruptSQLiteFile(ValueError):
    pass


def open_sqlite(path: str | Path, *, mode: str) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + f"?mode={mode}", uri=True, timeout=30)


def check_existing_file(path: Path) -> None:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        if any(path.with_name(path.name + suffix).exists() for suffix in SIDECARS):
            raise CorruptSQLiteFile("сохранился журнал SQLite, а основной файл отсутствует")
        return
    if size == 0:
        raise CorruptSQLiteFile("файл базы пуст")

    try:
        try:
            with closing(open_sqlite(path, mode="ro")) as conn:
                result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
        except sqlite3.DatabaseError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_READONLY_ROLLBACK:
                raise
            # Незавершённый rollback-журнал SQLite восстанавливает при открытии на запись.
            with closing(open_sqlite(path, mode="rw")) as conn:
                result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
    except sqlite3.DatabaseError as error:
        code = getattr(error, "sqlite_errorcode", 0) & 0xFF
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise CorruptSQLiteFile(str(error)) from error
        raise
    if result != "ok":
        raise CorruptSQLiteFile(result)


def copy_sqlite(source: str | Path, destination: str | Path, *, destination_mode: str = "rwc") -> None:
    """Копирует БД вместе с подтверждёнными изменениями из WAL."""
    with closing(open_sqlite(source, mode="ro")) as src:
        with closing(open_sqlite(destination, mode=destination_mode)) as dst:
            src.backup(dst)
