
#!/usr/bin/env python3
"""Move Aurral playlist tracks into a shared destination and rewrite M3Us."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

LOG = logging.getLogger("aurral-playlist-sync")

DATA_DIR = Path(os.getenv("DATA_DIR", "/music")).resolve()
PLAYLIST_DIR = Path(os.getenv("PLAYLIST_DIR", "/aurral/_playlists")).resolve()
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/aurral/_playlist_downloads")).resolve()
CONFIG_DIR = Path(os.getenv("CONFIG_DIR", "/config")).resolve()
DB_PATH = CONFIG_DIR / "aurral.db"

INTERVAL = max(10, int(os.getenv("SYNC_INTERVAL", "60")))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() in {"1", "true", "yes", "on"}

VIRTUAL_DATA = Path("/data")
VIRTUAL_PLAYLISTS = VIRTUAL_DATA / "_playlists"
VIRTUAL_FLOWS = VIRTUAL_DATA / "_flows"
VIRTUAL_OUTPUT = VIRTUAL_DATA / "_playlist_downloads"


def is_eligible_to_move(virtual_path: Path) -> bool:
    """
    Only move tracks whose album is explicitly unmonitored
    and whose track is also unmonitored.
    Unknown or missing monitoring information means preserve.
    """
    if not DB_PATH.is_file():
        LOG.error("Aurral database unavailable; refusing to move")
        return False

    db = sqlite3.connect(
        f"file:{DB_PATH}?mode=ro",
        uri=True,
        timeout=30,
    )

    try:
        row = db.execute("""
            SELECT
                t.monitored,
                lm.monitor_mode
            FROM library_media_files mf
            JOIN library_tracks t
                ON t.id = mf.track_id
            LEFT JOIN library_management lm
                ON lm.entity_kind = 'album'
               AND lm.entity_id = mf.album_id
            WHERE mf.source = 'aurral'
              AND mf.path = ?
              AND mf.available = 1
        """, (virtual_path.as_posix(),)).fetchone()

        if row is None:
            LOG.info("Preserving track without matching media record: %s",
                     virtual_path)
            return False

        track_monitored, album_mode = row

        return (
            track_monitored == 0
            and album_mode == "unmonitored"
        )

    finally:
        db.close()


def inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def virtual_path(entry: str) -> Path:
    """Resolve an M3U entry using Aurral's virtual /data layout."""
    return (VIRTUAL_PLAYLISTS / entry).resolve()


def host_source(path: Path) -> Path:
    """Translate a virtual /data path to the music bind mount."""
    relative = path.relative_to(VIRTUAL_DATA)
    return DATA_DIR / relative


def destination_for(path: Path) -> Path:
    """Keep the Artist/Album/filename structure in the shared destination."""
    relative = path.relative_to(VIRTUAL_DATA)
    return OUTPUT_DIR / relative


def protected(path: Path) -> bool:
    parts = path.parts
    if len(parts) < 3:
        return False
    return tuple(parts[-3:]) in PROTECTED


def read_playlist(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8-sig").splitlines()


def write_playlist(path: Path, lines: list[str]) -> None:
    temporary = path.with_name(path.name + ".sync-tmp")
    content = "\n".join(lines) + "\n"
    try:
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def move_file(source: Path, destination: Path) -> None:
    """Move without overwriting an existing destination."""
    if destination.exists():
        raise FileExistsError(f"Destination already exists: {destination}")

    destination.parent.mkdir(parents=True, exist_ok=True)

    # shutil.move handles cross-filesystem bind mounts too.
    shutil.move(str(source), str(destination))


def update_database(old_virtual: Path, new_virtual: Path) -> None:
    """Update Aurral's media path, retaining one row per matching track."""
    if not DB_PATH.is_file():
        raise FileNotFoundError(f"Aurral database not found: {DB_PATH}")

    old_path = old_virtual.as_posix()
    new_path = new_virtual.as_posix()

    db = sqlite3.connect(DB_PATH, timeout=30)
    try:
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("BEGIN IMMEDIATE")

        old_rows = db.execute("""
            SELECT id, track_id
            FROM library_media_files
            WHERE source = 'aurral' AND path = ?
        """, (old_path,)).fetchall()

        for media_id, track_id in old_rows:
            target_rows = db.execute("""
                SELECT id, track_id
                FROM library_media_files
                WHERE source = 'aurral' AND path = ?
            """, (new_path,)).fetchall()

            conflicting = [r for r in target_rows if r[1] != track_id]
            if conflicting:
                raise RuntimeError(
                    f"Database destination belongs to another track: {new_path}"
                )

            if target_rows:
                # The destination record already represents this track.
                db.execute(
                    "DELETE FROM library_media_files WHERE id = ?",
                    (media_id,),
                )
            else:
                db.execute("""
                    UPDATE library_media_files
                    SET path = ?, updated_at = ?
                    WHERE id = ?
                """, (new_path, int(time.time()), media_id))

        db.commit()

        if not old_rows:
            LOG.warning(
                "No existing Aurral media row for %s; "
                "Aurral may need to rescan this track",
                old_path,
            )

    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def process_entry(entry: str, playlist_name: str) -> tuple[str, str | None]:
    """Return (status, rewritten entry or None)."""
    try:
        virtual = virtual_path(entry)
    except (OSError, ValueError):
        LOG.warning("Invalid playlist path: %s", entry)
        return "skipped", None

    if inside(virtual, VIRTUAL_OUTPUT):
        existing = OUTPUT_DIR / virtual.relative_to(VIRTUAL_OUTPUT)

        if existing.is_file():
            return "already_moved", None

        LOG.warning("Destination file missing: %s", existing)
        return "missing", None

    if not inside(virtual, VIRTUAL_DATA):
        LOG.warning("Skipping path outside /data: %s", entry)
        return "skipped", None

    if protected(virtual):
        return "protected", None

    source = host_source(virtual)
    if not source.is_file():
        LOG.warning("Source file not found: %s", source)
        return "missing", None

    if not is_eligible_to_move(virtual):
        return "preserved", None
    destination = destination_for(virtual)
    new_virtual = VIRTUAL_OUTPUT / virtual.relative_to(VIRTUAL_DATA)

    # Check audio and sidecar conflicts before moving either file.
    source_lrc = source.with_suffix(".lrc")
    destination_lrc = destination.with_suffix(".lrc")

    if destination.exists():
        LOG.error("Destination already exists; refusing to overwrite: %s", destination)
        return "conflict", None

    if source_lrc.exists() and destination_lrc.exists():
        LOG.error("LRC destination already exists; refusing move: %s", destination_lrc)
        return "conflict", None

    if DRY_RUN:
        LOG.info("DRY RUN: would move %s -> %s", source, destination)
        return "dry_run", None

    audio_moved = False
    lrc_moved = False

    try:
        move_file(source, destination)
        audio_moved = True

        if source_lrc.is_file():
            move_file(source_lrc, destination_lrc)
            lrc_moved = True

        update_database(virtual, new_virtual)

        # Aurral M3U paths are relative to /data/_playlists.
        rewritten = os.path.relpath(
            new_virtual,
            VIRTUAL_PLAYLISTS,
        )
        return "moved", rewritten

    except Exception:
        LOG.exception("Move failed for %s", source)

        # Best-effort restore if the database update or sidecar move failed.
        try:
            if lrc_moved and destination_lrc.exists():
                move_file(destination_lrc, source_lrc)
            if audio_moved and destination.exists():
                move_file(destination, source)
        except Exception:
            LOG.exception("Could not fully restore source files after failure")

        return "error", None


def sync_once() -> None:
    if not DATA_DIR.is_dir() or not PLAYLIST_DIR.is_dir():
        LOG.error("Music or playlist directory is unavailable")
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    playlists = sorted(PLAYLIST_DIR.glob("*.m3u"))
    totals = {
        "moved": 0,
        "flow": 0,
        "protected": 0,
        "already_moved": 0,
        "missing": 0,
        "skipped": 0,
        "conflict": 0,
        "error": 0,
        "dry_run": 0,
    }

    for playlist in playlists:
        try:
            lines = read_playlist(playlist)
        except (OSError, UnicodeError):
            LOG.exception("Cannot read playlist %s", playlist)
            continue

        changed = False
        rewritten_lines = []

        for line in lines:
            stripped = line.strip()

            if not stripped or stripped.startswith("#"):
                rewritten_lines.append(line)
                continue

            status, new_entry = process_entry(stripped, playlist.stem)
            totals[status] = totals.get(status, 0) + 1

            if new_entry is not None:
                rewritten_lines.append(new_entry)
                changed = True
            else:
                rewritten_lines.append(line)

        if changed and not DRY_RUN:
            try:
                write_playlist(playlist, rewritten_lines)
                LOG.info("Rewrote playlist: %s", playlist.name)
            except OSError:
                LOG.exception("Could not rewrite playlist %s", playlist.name)

    LOG.info(
        "Sync complete (%s): %s",
        "DRY RUN" if DRY_RUN else "LIVE",
        totals,
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    LOG.info(
        "Started: music=%s playlists=%s output=%s database=%s "
        "interval=%ss dry_run=%s",
        DATA_DIR, PLAYLIST_DIR, OUTPUT_DIR, DB_PATH, INTERVAL, DRY_RUN,
    )

    if "--once" in sys.argv:
        sync_once()
        return

    while True:
        try:
            sync_once()
        except Exception:
            LOG.exception("Unexpected synchronization error")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
