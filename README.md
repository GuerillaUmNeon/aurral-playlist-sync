# Aurral Playlist Sync

A Docker sidecar that synchronizes tracks referenced by Aurral `.m3u` playlists into a separate directory, without moving or modifying the original artist/album library.

It uses hardlinks whenever possible, avoiding additional disk usage. If hardlinks are not supported, it falls back to copying files.

## Directory structure

Based on your Docker Compose configuration:

| Purpose | Host path | Container path |
|---|---|---|
| Aurral configuration | `/docker/aurral/config` | `/config` |
| Music library | `/data/media/music` | `/data` |
| Aurral flows | `/data/media/aurral/_flows` | `/data/_flows` |
| Aurral playlists | `/data/media/aurral/_playlists` | `/data/_playlists` |
| Generated playlist library | `/data/media/music/_playlist_downloads` | `/data/_playlist_downloads` |
| slskd downloads | `/data/downloads/music/complete` | `/downloads/slskd/complete` |
| Torrent downloads | `/data/downloads/torrents/aurral` | `/downloads/torrents` |
| Tidarr downloads | `/data/downloads/music/tidarr` | `/downloads/tidarr` |
| Music imports | `/data/downloads/music/import` | `/downloads/import` |

## Example

Aurral playlist:

`/data/_playlists/New Releases.m3u`

Playlist entry:

```text
../Comeback Kid/Chosen Hell/03 - Shedding Season.flac
```

Original file remains untouched:

```text
/data/Comeback Kid/Chosen Hell/03 - Shedding Season.flac
```

Generated playlist file:

```text
/data/_playlist_downloads/New Releases/Comeback Kid/Chosen Hell/03 - Shedding Season.flac
```

Both files share the same underlying data when hardlinks are supported.

## Installation

1. Place the repository in:

   `/docker/aurral-playlist-sync`

2. Add the `playlist-sync` service from `compose.service.yml` to your existing Docker Compose configuration.

3. Verify that the playlist mount points to:

   `/data/media/aurral/_playlists`

4. Start the service:

```bash
docker compose up -d playlist-sync
```

5. Check the logs:

```bash
docker compose logs -f playlist-sync
```

## Configuration

| Setting | Value |
|---|---|
| Music root | `/data` |
| Playlist directory | `/data/_playlists` |
| Output directory | `/data/_playlist_downloads` |
| Synchronization interval | 60 seconds |
| Hardlink fallback | Enabled |
| Container user | `777:775` |

## Features

- Supports multiple Aurral playlists.
- Creates one directory per playlist.
- Preserves artist and album folder structure.
- Preserves original filenames.
- Uses hardlinks to avoid duplicate storage.
- Falls back to copies when hardlinks are unavailable.
- Detects new tracks automatically.
- Removes obsolete playlist entries.
- Removes generated folders when playlists are deleted.
- Does not move, rename, or delete original music files.
- Preserves existing output if a playlist cannot be read.

## Verify hardlinks

Compare inode numbers:

```bash
ls -li "/data/media/music/Comeback Kid/Chosen Hell/03 - Shedding Season.flac"

ls -li "/data/media/music/_playlist_downloads/New Releases/Comeback Kid/Chosen Hell/03 - Shedding Season.flac"
```

Matching inode numbers confirm that hardlinks are being used.

## Important notes

- The `_playlist_downloads` directory is exclusively managed by this synchronizer.
- Do not manually place files in that directory.
- Hardlinks require both locations to reside on the same filesystem.
- Editing a hardlinked file changes the shared file contents.
- Aurral's original artist/album library remains intact.
- Aurral's own `_playlists` directory continues to contain its playlist metadata.