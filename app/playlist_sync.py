#!/usr/bin/env python3
"""Mirror Aurral M3U playlist tracks into a separate directory."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import time
from pathlib import Path

LOG = logging.getLogger("aurral-playlist-sync")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/music")).resolve()
PLAYLIST_DIR = Path(os.environ.get("PLAYLIST_DIR", "/aurral/_playlists")).resolve()
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/aurral/_playlist_downloads")).resolve()
INTERVAL = max(10, int(os.environ.get("SYNC_INTERVAL", "60")))
COPY_FALLBACK = os.environ.get("COPY_FALLBACK", "true").lower() in {
    "1", "true", "yes", "on"
}
FLOWS_VIRTUAL_DIR = (DATA_DIR / "_flows").resolve()


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def read_playlist(m3u: Path) -> list[str]:
    content = m3u.read_text(encoding="utf-8-sig")
    return [
        line.strip()
        for line in content.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def resolve_track(m3u: Path, entry: str) -> tuple[Path | None, bool]:
    # Resolve using Aurral virtual /data/_playlists location. This makes
    # ../Artist/... resolve inside DATA_DIR even though M3Us are mounted apart.
    source = (DATA_DIR / "_playlists" / entry).resolve()

    # Flow tracks are managed separately by Aurral; never mirror them.
    if is_within(source, FLOWS_VIRTUAL_DIR):
        return None, True

    # Only mirror files belonging to the configured music library.
    if not is_within(source, DATA_DIR):
        LOG.warning("Skipping path outside music root: %s", entry)
        return None, False

    # Never ingest our own generated playlist output.
    if is_within(source, OUTPUT_DIR):
        LOG.warning("Skipping generated playlist path: %s", entry)
        return None, False

    if not source.is_file():
        LOG.warning("Track not found: %s (playlist %s)", source, m3u.name)
        return None, False

    return source, False


def same_file_version(source: Path, destination: Path) -> bool:
    try:
        src = source.stat()
        dst = destination.stat()
        return src.st_size == dst.st_size and src.st_mtime_ns == dst.st_mtime_ns
    except OSError:
        return False


def install_track(source: Path, destination: Path) -> str:
    destination.parent.mkdir(parents=True, exist_ok=True)

    if destination.exists():
        try:
            if os.path.samefile(source, destination):
                return "hardlink"
        except OSError:
            pass

        if destination.is_file() and same_file_version(source, destination):
            return "existing-copy"

        destination.unlink()

    try:
        os.link(source, destination)
        return "hardlink"
    except OSError as exc:
        fallback_errors = {
            errno.EXDEV,
            errno.EPERM,
            errno.EACCES,
            getattr(errno, "ENOTSUP", errno.EPERM),
            getattr(errno, "EOPNOTSUPP", errno.EPERM),
        }
        if not COPY_FALLBACK or exc.errno not in fallback_errors:
            raise

        temporary = destination.with_name(destination.name + ".sync-tmp")
        try:
            temporary.unlink(missing_ok=True)
            shutil.copy2(source, temporary)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

        return "copy"


def prune_playlist(directory: Path, expected: set[Path]) -> None:
    """Remove obsolete entries only inside the generated playlist folder."""
    if not directory.exists():
        return

    for path in sorted(
        directory.rglob("*"),
        key=lambda item: len(item.parts),
        reverse=True,
    ):
        if path.is_file() or path.is_symlink():
            if path not in expected:
                path.unlink(missing_ok=True)
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass

    try:
        directory.rmdir()
    except OSError:
        pass


def sync_once() -> None:
    if not DATA_DIR.is_dir():
        LOG.error("Music directory does not exist: %s", DATA_DIR)
        return
    if not PLAYLIST_DIR.is_dir():
        LOG.error("Playlist directory does not exist: %s", PLAYLIST_DIR)
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    playlists = sorted(PLAYLIST_DIR.glob("*.m3u"))
    active_names: set[str] = set()

    processed = 0
    hardlinks = 0
    copies = 0
    skipped = 0
    ignored_flows = 0

    for m3u in playlists:
        name = m3u.stem
        if name in {"", ".", ".."} or Path(name).name != name:
            LOG.warning("Skipping unsafe playlist name: %s", m3u.name)
            continue

        active_names.add(name)
        playlist_output = OUTPUT_DIR / name

        try:
            entries = read_playlist(m3u)
        except (OSError, UnicodeError):
            LOG.exception("Cannot read %s; preserving previous output", m3u)
            continue

        expected: set[Path] = set()

        for entry in entries:
            source, is_flow = resolve_track(m3u, entry)

            if is_flow:
                ignored_flows += 1
                continue

            if source is None:
                skipped += 1
                continue

            relative = source.relative_to(DATA_DIR)
            destination = playlist_output / relative
            expected.add(destination)

            try:
                result = install_track(source, destination)
                if result == "hardlink":
                    hardlinks += 1
                elif result == "copy":
                    copies += 1
            except OSError:
                LOG.exception("Could not install track: %s", source)
                skipped += 1

        # Preserve existing entries for missing source tracks because their
        # hardlinks/copies may still be valid. Prune only entries no longer listed.
        prune_playlist(playlist_output, expected)
        processed += 1

    # Remove output folders for playlists that have been deleted.
    # This operation is restricted to OUTPUT_DIR.
    for child in OUTPUT_DIR.iterdir():
        if child.is_dir() and not child.is_symlink() and child.name not in active_names:
            shutil.rmtree(child)

    LOG.info(
        "Sync complete: %d/%d playlists read; "
        "%d hardlinks, %d copies, %d skipped, %d Flow tracks ignored",
        processed, len(playlists), hardlinks, copies, skipped, ignored_flows
    )


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    LOG.info(
        "Started: DATA_DIR=%s PLAYLIST_DIR=%s OUTPUT_DIR=%s interval=%ss",
        DATA_DIR, PLAYLIST_DIR, OUTPUT_DIR, INTERVAL,
    )

    while True:
        try:
            sync_once()
        except Exception:
            LOG.exception("Unexpected synchronization error")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
