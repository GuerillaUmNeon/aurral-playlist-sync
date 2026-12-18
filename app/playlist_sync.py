
#!/usr/bin/env python3
"""Move eligible Aurral playlist tracks and update their M3U paths."""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

LOG = logging.getLogger("aurral-playlist-sync")

# Container paths
DATA_DIR = Path(os.getenv("DATA_DIR", "/music")).resolve()
PLAYLIST_DIR = Path(os.getenv("PLAYLIST_DIR", "/aurral/_playlists")).resolve()
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/aurral/_playlist_downloads")).resolve()
FLOW_DIR = Path(os.getenv("FLOW_DIR", "/aurral/_flows")).resolve()
DB_PATH = Path(os.getenv("CONFIG_DIR", "/config")).resolve() / "aurral.db"

INTERVAL = max(10, int(os.getenv("SYNC_INTERVAL", "60")))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() in {
    "1", "true", "yes", "on"
}

# Aurral's virtual paths inside its library
VIRTUAL_DATA = Path("/data")
VIRTUAL_PLAYLISTS = VIRTUAL_DATA / "_playlists"
VIRTUAL_FLOWS = VIRTUAL_DATA / "_flows"
VIRTUAL_OUTPUT = VIRTUAL_DATA / "_playlist_downloads"


def inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def virtual_path(entry: str) -> Path:
    """Resolve M3U entries using Aurral's virtual /data layout."""
    return (VIRTUAL_PLAYLISTS / entry).resolve()


def source_path(virtual: Path) -> Path:
    """Translate a normal /data path to the /music bind mount."""
    return DATA_DIR / virtual.relative_to(VIRTUAL_DATA)


def destination_path(virtual: Path) -> Path:
    """Translate a /data/_playlist_downloads path to its separate mount."""
    return OUTPUT_DIR / virtual.relative_to(VIRTUAL_OUTPUT)


def read_playlist(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8-sig").splitlines()


def write_playlist(path: Path, lines: list[str]) -> None:
    """Atomically replace a playlist while preserving its metadata lines."""
    temporary = path.with_name(path.name + ".sync-tmp")

    try:
        temporary.write_text(
            "\n".join(lines) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def check_eligibility(db: sqlite3.Connection, virtual: Path) -> tuple[bool, int | None]:
    """
    Only allow a move when:
      - Aurral has an available local media record for this exact path.
      - The track is not monitored.
      - Its album is explicitly marked unmonitored.

    Unknown or missing monitoring information means preserve.
    """
    row = db.execute("""
        SELECT
            mf.id,
            mf.track_id,
            mf.album_id,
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
    """, (virtual.as_posix(),)).fetchone()

    if row is None:
        LOG.info("Preserving: no matching available Aurral record: %s", virtual)
        return False, None

    media_id, track_id, album_id, track_monitored, album_mode = row

    if album_id is None:
        LOG.info("Preserving: track has no album association: %s", virtual)
        return False, None

    eligible = (
        track_monitored == 0
        and album_mode == "unmonitored"
    )

    if not eligible:
        LOG.info(
            "Preserving monitored or unknown track: %s "
            "(track_monitored=%s album_mode=%s)",
            virtual,
            track_monitored,
            album_mode,
        )
        return False, track_id

    return True, track_id


def update_database(
    db: sqlite3.Connection,
    old_virtual: Path,
    new_virtual: Path,
    track_id: int,
) -> None:
    """Update the existing Aurral media record without creating duplicates."""
    old_path = old_virtual.as_posix()
    new_path = new_virtual.as_posix()

    existing = db.execute("""
        SELECT id, track_id
        FROM library_media_files
        WHERE source = 'aurral' AND path = ?
    """, (new_path,)).fetchall()

    if any(row[1] != track_id for row in existing):
        raise RuntimeError(
            f"Destination database path belongs to another track: {new_path}"
        )

    old_rows = db.execute("""
        SELECT id
        FROM library_media_files
        WHERE source = 'aurral'
          AND path = ?
          AND track_id = ?
    """, (old_path, track_id)).fetchall()

    if len(old_rows) != 1:
        raise RuntimeError(
            f"Expected exactly one source media record for {old_path}; "
            f"found {len(old_rows)}"
        )

    if existing:
        raise RuntimeError(
            f"Destination already has a database record: {new_path}"
        )

    db.execute("""
        UPDATE library_media_files
        SET path = ?, updated_at = ?
        WHERE id = ?
    """, (new_path, int(time.time()), old_rows[0][0]))


def process_entry(entry: str, db: sqlite3.Connection) -> tuple[str, str | None]:
    """Process one playlist entry. Return status and optional replacement."""

    try:
        virtual = virtual_path(entry)
    except (OSError, ValueError):
        LOG.warning("Invalid playlist entry: %s", entry)
        return "skipped", None

    # Always ignore Flow entries before attempting to access /music.
    if inside(virtual, VIRTUAL_FLOWS):
        return "flow", None

    # Entries already pointing to the destination use the separate mount.
    if inside(virtual, VIRTUAL_OUTPUT):
        existing = destination_path(virtual)

        if existing.is_file():
            return "already_moved", None

        LOG.warning("Destination file missing: %s", existing)
        return "missing", None

    # Do not process playlists, flows or paths outside the library.
    if not inside(virtual, VIRTUAL_DATA):
        LOG.warning("Path outside /data; skipping: %s", entry)
        return "skipped", None

    if inside(virtual, VIRTUAL_PLAYLISTS):
        return "skipped", None

    source = source_path(virtual)

    if not source.is_file():
        LOG.warning("Source file not found: %s", source)
        return "missing", None

    # Check monitoring status immediately before considering the move.
    eligible, track_id = check_eligibility(db, virtual)

    if not eligible:
        return "preserved", None

    relative = virtual.relative_to(VIRTUAL_DATA)
    new_virtual = VIRTUAL_OUTPUT / relative
    destination = destination_path(new_virtual)

    source_lrc = source.with_suffix(".lrc")
    destination_lrc = destination.with_suffix(".lrc")

    # Never overwrite existing files.
    if destination.exists():
        LOG.error("Destination already exists: %s", destination)
        return "conflict", None

    if source_lrc.exists() and destination_lrc.exists():
        LOG.error("LRC destination already exists: %s", destination_lrc)
        return "conflict", None

    if DRY_RUN:
        LOG.info(
            "DRY RUN: eligible track %s; would move %s -> %s",
            track_id,
            source,
            destination,
        )
        return "would_move", None

    audio_moved = False
    lrc_moved = False

    try:
        # Keep the database transaction open while the filesystem operation
        # is performed, so a failed database update can restore the files.
        db.execute("SAVEPOINT move_track")

        destination.parent.mkdir(parents=True, exist_ok=True)

        shutil.move(str(source), str(destination))
        audio_moved = True

        if source_lrc.is_file():
            shutil.move(str(source_lrc), str(destination_lrc))
            lrc_moved = True

        update_database(db, virtual, new_virtual, track_id)

        db.execute("RELEASE SAVEPOINT move_track")

        # M3U paths are relative to /data/_playlists.
        replacement = os.path.relpath(
            new_virtual,
            VIRTUAL_PLAYLISTS,
        )

        LOG.info("Moved track %s: %s -> %s", track_id, source, destination)
        return "moved", replacement

    except Exception:
        LOG.exception("Move failed for %s", source)

        try:
            db.execute("ROLLBACK TO SAVEPOINT move_track")
            db.execute("RELEASE SAVEPOINT move_track")
        except sqlite3.Error:
            LOG.exception("Database rollback failed")

        # Restore source audio and LRC if possible.
        try:
            if lrc_moved and destination_lrc.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(destination_lrc), str(source_lrc))

            if audio_moved and destination.exists():
                source.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(destination), str(source))

        except OSError:
            LOG.exception("Could not restore source files after failure")

        return "error", None


def sync_once() -> None:
    if not DATA_DIR.is_dir():
        LOG.error("Music mount unavailable: %s", DATA_DIR)
        return

    if not PLAYLIST_DIR.is_dir():
        LOG.error("Playlist mount unavailable: %s", PLAYLIST_DIR)
        return

    if not OUTPUT_DIR.is_dir():
        LOG.error("Destination mount unavailable: %s", OUTPUT_DIR)
        return

    if not DB_PATH.is_file():
        LOG.error("Aurral database unavailable: %s", DB_PATH)
        return

    playlists = sorted(PLAYLIST_DIR.glob("*.m3u"))

    totals = {
        "moved": 0,
        "would_move": 0,
        "already_moved": 0,
        "flow": 0,
        "preserved": 0,
        "missing": 0,
        "skipped": 0,
        "conflict": 0,
        "error": 0,
    }

    db = sqlite3.connect(DB_PATH, timeout=30)
    db.execute("PRAGMA busy_timeout=30000")

    try:
        for playlist in playlists:
            try:
                lines = read_playlist(playlist)
            except (OSError, UnicodeError):
                LOG.exception("Cannot read playlist: %s", playlist)
                continue

            changed = False
            rewritten = []

            for line in lines:
                stripped = line.strip()

                if not stripped or stripped.startswith("#"):
                    rewritten.append(line)
                    continue

                status, replacement = process_entry(stripped, db)
                totals[status] = totals.get(status, 0) + 1

                if replacement is not None:
                    rewritten.append(replacement)
                    changed = True
                else:
                    rewritten.append(line)

            if changed and not DRY_RUN:
                try:
                    write_playlist(playlist, rewritten)
                    LOG.info("Updated playlist: %s", playlist.name)
                except OSError:
                    LOG.exception("Could not update playlist: %s", playlist.name)

        if not DRY_RUN:
            db.commit()

    except Exception:
        db.rollback()
        raise

    finally:
        db.close()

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
        "Started: music=%s playlists=%s output=%s flows=%s "
        "database=%s interval=%ss dry_run=%s",
        DATA_DIR,
        PLAYLIST_DIR,
        OUTPUT_DIR,
        FLOW_DIR,
        DB_PATH,
        INTERVAL,
        DRY_RUN,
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
