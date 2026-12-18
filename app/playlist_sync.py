
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path, PurePosixPath

# ------------------------------------------------------------
# Configuration
# ------------------------------------------------------------

DATA_DIR = Path(os.getenv("DATA_DIR", "/music"))
PLAYLIST_DIR = Path(os.getenv("PLAYLIST_DIR", "/aurral/_playlists"))
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR", "/aurral/_playlist_downloads"))
DB_PATH = Path(os.getenv("CONFIG_DIR", "/config")) / "aurral.db"

SYNC_INTERVAL = int(os.getenv("SYNC_INTERVAL", "60"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")

VIRTUAL_DATA = PurePosixPath("/data")
VIRTUAL_PLAYLISTS = VIRTUAL_DATA / "_playlists"
VIRTUAL_FLOWS = VIRTUAL_DATA / "_flows"
VIRTUAL_OUTPUT = VIRTUAL_DATA / "_playlist_downloads"

# Audio formats used when identifying music files during cleanup.
MUSIC_EXTENSIONS = {
    ".aac", ".aif", ".aiff", ".alac", ".ape", ".dsf", ".dff",
    ".flac", ".m4a", ".m4b", ".m4p", ".mka", ".mp3", ".mpc",
    ".oga", ".ogg", ".opus", ".wav", ".wma", ".wv"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("aurral-playlist-sync")


# ------------------------------------------------------------
# Path helpers
# ------------------------------------------------------------

def is_inside(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def virtual_path(entry):
    """Resolve an M3U entry in Aurral's virtual /data namespace."""
    return PurePosixPath(
        os.path.normpath(str(VIRTUAL_PLAYLISTS / entry))
    )


def host_music_path(virtual):
    relative = Path(*virtual.relative_to(VIRTUAL_DATA).parts)
    return DATA_DIR / relative


def host_output_path(virtual):
    relative = Path(*virtual.relative_to(VIRTUAL_OUTPUT).parts)
    return OUTPUT_DIR / relative


def playlist_entry_for(virtual):
    """Return a relative POSIX path suitable for an M3U file."""
    return os.path.relpath(
        str(virtual),
        str(VIRTUAL_PLAYLISTS)
    ).replace("\\", "/")


# ------------------------------------------------------------
# Database helpers
# ------------------------------------------------------------

def get_media_by_path(db, virtual):
    return db.execute(
        """
        SELECT
            mf.id,
            mf.track_id,
            mf.album_id,
            mf.path,
            mf.source,
            mf.available,
            t.monitored
        FROM library_media_files mf
        JOIN library_tracks t ON t.id = mf.track_id
        WHERE mf.source = 'aurral'
          AND mf.path = ?
          AND mf.available = 1
        """,
        (str(virtual),)
    ).fetchone()


def get_album_mode(db, album_id):
    if album_id is None:
        return None

    row = db.execute(
        """
        SELECT monitor_mode
        FROM library_management
        WHERE entity_kind = 'album'
          AND entity_id = ?
        """,
        (album_id,)
    ).fetchone()

    return row[0] if row else None


def is_eligible(db, media):
    album_mode = get_album_mode(db, media[2])

    if album_mode == "unmonitored":
        return True

    log.info(
        "Preserving track: %s (album_mode=%s)",
        media[3],
        album_mode
    )
    return False


def update_database_path(db, media_id, old_virtual, new_virtual):
    existing = get_media_by_path(db, new_virtual)

    if existing:
        raise RuntimeError(
            f"Database destination already exists: {new_virtual}"
        )

    cursor = db.execute(
        """
        UPDATE library_media_files
        SET path = ?, updated_at = ?
        WHERE id = ?
          AND path = ?
          AND source = 'aurral'
          AND available = 1
        """,
        (
            str(new_virtual),
            int(time.time()),
            media_id,
            str(old_virtual)
        )
    )

    if cursor.rowcount != 1:
        raise RuntimeError(
            f"Database path update affected {cursor.rowcount} rows "
            f"for {old_virtual}"
        )


# ------------------------------------------------------------
# File and directory helpers
# ------------------------------------------------------------

def move_lyrics(source, destination, dry_run):
    """Move a matching .lrc file alongside its audio file."""
    source_lrc = source.with_suffix(".lrc")
    destination_lrc = destination.with_suffix(".lrc")

    if not source_lrc.exists():
        return False

    if destination_lrc.exists():
        raise FileExistsError(
            f"Lyric destination already exists: {destination_lrc}"
        )

    if not dry_run:
        destination_lrc.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source_lrc), str(destination_lrc))

    return True


def remove_empty_source_directories(start_dir):
    """
    Remove genuinely empty directories upwards, stopping at DATA_DIR.

    Non-music files are never deleted. A directory containing artwork,
    NFO files, or any other file will therefore remain in place.
    """
    current = start_dir

    while current != DATA_DIR and is_inside(current, DATA_DIR):
        if not current.exists() or not current.is_dir():
            current = current.parent
            continue

        try:
            current.rmdir()
            log.info("Removed empty source directory: %s", current)
        except OSError:
            # Directory still contains something. Do not delete its contents.
            break

        current = current.parent


# ------------------------------------------------------------
# Track processing
# ------------------------------------------------------------

def process_entry(entry, db, stats):
    virtual = virtual_path(entry)

    # Flow entries must never be processed or mapped into /music.
    if is_inside(virtual, VIRTUAL_FLOWS):
        stats["flow"] += 1
        return entry

    # Ignore paths outside Aurral's virtual data directory.
    if not is_inside(virtual, VIRTUAL_DATA) or virtual == VIRTUAL_DATA:
        stats["skipped"] += 1
        log.warning("Skipping path outside /data: %s", virtual)
        return entry

    if is_inside(virtual, VIRTUAL_PLAYLISTS):
        stats["skipped"] += 1
        log.warning("Skipping playlist path: %s", virtual)
        return entry

    # --------------------------------------------------------
    # First: recognize an entry already pointing at the output.
    # --------------------------------------------------------

    if is_inside(virtual, VIRTUAL_OUTPUT):
        media = get_media_by_path(db, virtual)
        destination = host_output_path(virtual)

        if media and destination.is_file():
            stats["already_moved"] += 1
            return playlist_entry_for(virtual)

        stats["missing"] += 1
        log.warning("Destination file missing: %s", destination)
        return entry

    # --------------------------------------------------------
    # Second: check whether this original path has already been
    # moved and its database path now points to the destination.
    # --------------------------------------------------------

    relative = virtual.relative_to(VIRTUAL_DATA)
    canonical_virtual = VIRTUAL_OUTPUT / relative
    canonical_host = host_output_path(canonical_virtual)

    canonical_media = get_media_by_path(db, canonical_virtual)

    if canonical_media:
        if canonical_host.is_file():
            stats["already_moved"] += 1
            log.info(
                "Already moved; updating playlist entry: %s -> %s",
                virtual,
                canonical_virtual
            )
            return playlist_entry_for(canonical_virtual)

        stats["missing"] += 1
        log.warning(
            "Database points to destination, but file is missing: %s",
            canonical_host
        )
        return entry

    # --------------------------------------------------------
    # Third: process a track still at its original location.
    # --------------------------------------------------------

    source = host_music_path(virtual)
    media = get_media_by_path(db, virtual)

    if not source.is_file():
        stats["missing"] += 1
        log.warning("Source file not found: %s", source)
        return entry

    if not media:
        stats["preserved"] += 1
        log.info(
            "Preserving track without an available Aurral database record: %s",
            virtual
        )
        return entry

    if not is_eligible(db, media):
        stats["preserved"] += 1
        return entry

    destination = canonical_host

    if destination.exists():
        stats["conflict"] += 1
        log.error("Destination already exists without matching DB record: %s",
                  destination)
        return entry

    source_lrc = source.with_suffix(".lrc")
    destination_lrc = destination.with_suffix(".lrc")

    if source_lrc.exists() and destination_lrc.exists():
        stats["conflict"] += 1
        log.error("Lyric destination already exists: %s", destination_lrc)
        return entry

    if DRY_RUN:
        stats["would_move"] += 1
        log.info("DRY RUN: would move %s -> %s", source, destination)
        return playlist_entry_for(canonical_virtual)

    # --------------------------------------------------------
    # Perform the move and DB update as one recoverable operation.
    # --------------------------------------------------------

    moved_audio = False
    moved_lrc = False
    savepoint = f"move_{media[0]}"

    try:
        db.execute(f"SAVEPOINT {savepoint}")

        destination.parent.mkdir(parents=True, exist_ok=True)

        shutil.move(str(source), str(destination))
        moved_audio = True

        if source_lrc.exists():
            shutil.move(str(source_lrc), str(destination_lrc))
            moved_lrc = True

        update_database_path(
            db,
            media[0],
            virtual,
            canonical_virtual
        )

        db.execute(f"RELEASE SAVEPOINT {savepoint}")

        stats["moved"] += 1
        log.info("Moved: %s -> %s", source, destination)

        # Only remove directories after a successful DB update.
        remove_empty_source_directories(source.parent)

        return playlist_entry_for(canonical_virtual)

    except Exception:
        log.exception("Move failed for %s", source)

        try:
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
        except sqlite3.Error:
            log.exception("Could not roll back database savepoint")

        # Restore files to their original locations if possible.
        try:
            source.parent.mkdir(parents=True, exist_ok=True)

            if moved_lrc and destination_lrc.exists():
                shutil.move(str(destination_lrc), str(source_lrc))

            if moved_audio and destination.exists():
                shutil.move(str(destination), str(source))

        except Exception:
            log.exception("Could not restore source files after failed move")

        stats["error"] += 1
        return entry


# ------------------------------------------------------------
# Playlist processing
# ------------------------------------------------------------

def process_playlist(playlist, db, stats):
    try:
        original_text = playlist.read_text(encoding="utf-8-sig")
    except Exception:
        log.exception("Could not read playlist: %s", playlist)
        stats["error"] += 1
        return

    lines = original_text.splitlines()
    rewritten = []
    changed = False

    for line in lines:
        stripped = line.strip()

        if not stripped or stripped.startswith("#"):
            rewritten.append(line)
            continue

        new_entry = process_entry(stripped, db, stats)
        rewritten.append(new_entry)

        if new_entry != stripped:
            changed = True

    if changed:
        new_text = "\n".join(rewritten) + "\n"

        if DRY_RUN:
            log.info("DRY RUN: would rewrite playlist: %s", playlist)
        else:
            temporary = playlist.with_name(playlist.name + ".tmp")

            try:
                temporary.write_text(new_text, encoding="utf-8")
                os.replace(temporary, playlist)
                log.info("Updated playlist: %s", playlist)
            except Exception:
                stats["error"] += 1
                log.exception("Could not update playlist: %s", playlist)

                if temporary.exists():
                    temporary.unlink()


# ------------------------------------------------------------
# Synchronization
# ------------------------------------------------------------

def sync_once():
    if not PLAYLIST_DIR.is_dir():
        log.error("Playlist directory does not exist: %s", PLAYLIST_DIR)
        return

    if not OUTPUT_DIR.is_dir():
        log.error("Output directory does not exist: %s", OUTPUT_DIR)
        return

    if not DB_PATH.is_file():
        log.error("Aurral database does not exist: %s", DB_PATH)
        return

    stats = {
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

    db = None

    try:
        db = sqlite3.connect(str(DB_PATH), timeout=30)
        db.execute("PRAGMA busy_timeout = 30000")

        playlists = sorted(PLAYLIST_DIR.glob("*.m3u"))

        for playlist in playlists:
            process_playlist(playlist, db, stats)

        if not DRY_RUN:
            db.commit()

        log.info(
            "Sync complete (%s): %s",
            "DRY RUN" if DRY_RUN else "LIVE",
            stats
        )

    except Exception:
        if db:
            db.rollback()
        log.exception("Synchronization failed")

    finally:
        if db:
            db.close()


def main():
    log.info(
        "Started: music=%s playlists=%s output=%s flows=%s "
        "database=%s interval=%ss dry_run=%s",
        DATA_DIR,
        PLAYLIST_DIR,
        OUTPUT_DIR,
        "/aurral/_flows",
        DB_PATH,
        SYNC_INTERVAL,
        DRY_RUN
    )

    while True:
        sync_once()
        time.sleep(SYNC_INTERVAL)


if __name__ == "__main__":
    main()
