#!/usr/bin/env python3
"""Mirror Aurral M3U playlist tracks into a separate directory."""

from __future__ import annotations

import errno
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Iterable

LOG = logging.getLogger("aurral-playlist-sync")


def env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).resolve()


DATA_DIR = env_path("DATA_DIR", "/data")
PLAYLIST_DIR = env_path("PLAYLIST_DIR", "/data/_playlists")
OUTPUT_DIR = env_path("OUTPUT_DIR", "/data/_playlist_downloads")
INTERVAL = max(10, int(os.environ.get("SYNC_INTERVAL", "60")))
COPY_FALLBACK = os.environ.get("COPY_FALLBACK", "true").lower() in {
    "1", "true", "yes", "on"
}


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def safe_playlist_name(stem: str) -> str:
    """Prevent playlist names from escaping the output root."""
    name = Path(stem).name.strip()
    if name in {"", ".", ".."}:
        raise ValueError(f"Invalid playlist filename stem: {stem!r}")
    return name


def read_playlist(m3u: Path) -> list[str]:
    # utf-8-sig handles an optional UTF-8 BOM.
    text = m3u.read_text(encoding="utf-8-sig")
    entries: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.append(line)
    return entries

def resolve_track(m3u: Path, entry: str) -> tuple[Path | None, bool]:
    # Resolve relative to the M3U playlist.
    source = (m3u.parent / entry).resolve()

    # Ignore tracks managed by Aurral Flows.
    flows_root = (DATA_DIR / "_flows").resolve()
    if is_within(source, flows_root):
        return None, True

    # Reject paths outside the music library.
    if not is_within(source, DATA_DIR):
        LOG.warning("Skipping path outside music root: %s", entry)
        return None, False

    if not source.is_file():
        LOG.warning("Track not found: %s (playlist %s)", source, m3u.name)
        return None, False

    return source, False



def same_file_content_version(source: Path, destination: Path) -> bool:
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
                return "linked"
        except OSError:
            pass

        # A previous copy is already current: don't copy it every scan.
        if destination.is_file() and same_file_content_version(source, destination):
            return "existing-copy"

        destination.unlink()

    try:
        os.link(source, destination)
        return "linked"
    except OSError as exc:
        if not COPY_FALLBACK:
            LOG.error("Hardlink failed and COPY_FALLBACK is disabled: %s", exc)
            return "skipped"

        if exc.errno not in {
            errno.EXDEV,       # different filesystems
            errno.EPERM,       # filesystem/permissions do not allow hardlinks
            errno.EACCES,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
        }:
            raise

        # Copy to a temporary file then atomically replace destination.
        temporary = destination.with_name(destination.name + ".sync-tmp")
        try:
            temporary.unlink(missing_ok=True)
            shutil.copy2(source, temporary)
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

        LOG.info("Copied (hardlink unavailable): %s", source)
        return "copied"


def remove_empty_directories(root: Path) -> None:
    if not root.exists():
        return
    for directory in sorted(
        (p for p in root.rglob("*") if p.is_dir() and not p.is_symlink()),
        key=lambda p: len(p.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            pass


def prune_playlist_directory(directory: Path, expected: set[Path]) -> None:
    """Remove stale entries only under this playlist's generated directory."""
    if not directory.exists():
        return

    for path in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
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
        LOG.error("DATA_DIR does not exist: %s", DATA_DIR)
        return
    if not PLAYLIST_DIR.is_dir():
        LOG.error("PLAYLIST_DIR does not exist: %s", PLAYLIST_DIR)
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    playlists = sorted(PLAYLIST_DIR.glob("*.m3u"))
    active_names: set[str] = set()
    processed = hardlinks = copies = skipped = ignored_flows = 0

    for m3u in playlists:
        try:
            name = safe_playlist_name(m3u.stem)
        except ValueError as exc:
            LOG.error("%s", exc)
            continue

        active_names.add(namea)
        playlist_output = OUTPUT_DIR / name

        try:
            entries = read_playlist(m3u)
        except (OSError, UnicodeError) as exc:
            # Preserve this playlist's last good output if the file is unreadable.
            LOG.error("Cannot read %s; preserving previous output: %s", m3u, exc)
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

            # Retain artist/album hierarchy below each playlist folder.
            relative = source.relative_to(DATA_DIR.resolve())
            destination = playlist_output / relative

            if not is_within(destination.resolve(strict=False), playlist_output.resolve()):
                LOG.warning("Skipping unsafe destination: %s", destination)
                skipped += 1
                continue

            expected.add(destination)
            try:
                result = install_track(source, destination)
                if result == "linked":
                    linked += 1
                elif result == "copied":
                    copied += 1
                else:
                    skipped += 1
            except OSError:
                LOG.exception("Failed to install %s", source)
                skipped += 1

        # Prune only after successfully reading the playlist.
        prune_playlist_directory(playlist_output, expected)
        processed += 1

    # Remove generated folders for playlists that no longer exist.
    # This is restricted to OUTPUT_DIR, which is dedicated to this tool.
    for child in OUTPUT_DIR.iterdir():
        if child.is_dir() and not child.is_symlink() and child.name not in active_names:
            shutil.rmtree(child)

    remove_empty_directories(OUTPUT_DIR)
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
