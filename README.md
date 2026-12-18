# Aurral Playlist Sync

A configurable Docker Compose sidecar that mirrors regular Aurral M3U playlist
tracks into separate per-playlist folders. It leaves the original music library
untouched and ignores tracks stored in Aurral's `_flows` directory.

Hardlinks are used when supported. If the music library and Aurral data are on
different filesystems, the synchronizer can fall back to copies.

## Repository layout

```text
aurral-playlist-sync/
├── app/
│   └── playlist_sync.py
├── compose.yaml
├── .env.example
├── .gitignore
├── README.md
└── LICENSE
```

## Configuration

Copy `.env.example` to `.env` and edit the values:

```dotenv
MUSIC_PATH=/path/to/music
AURRAL_PATH=/path/to/aurral
PUID=1000
PGID=1000
SYNC_INTERVAL=60
COPY_FALLBACK=true
```

- `MUSIC_PATH`: host path to the music library Aurral exposes inside its
  container as `/data`.
- `AURRAL_PATH`: host path containing Aurral's `_flows` and `_playlists`
  directories.
- `PUID` / `PGID`: user and group IDs used by the synchronizer. They need read
  access to music and playlists, and write access to `AURRAL_PATH`.
- `SYNC_INTERVAL`: scan interval in seconds (minimum 10).
- `COPY_FALLBACK`: copy files if hardlinks cannot be created.

Do not commit your real `.env` file. It is ignored by `.gitignore`.

## Example configuration

For a host where the music library is `/data/media/music` and Aurral's data
directory is `/data/media/aurral`:

```dotenv
MUSIC_PATH=/data/media/music
AURRAL_PATH=/data/media/aurral
PUID=666
PGID=665
SYNC_INTERVAL=60
COPY_FALLBACK=true
```

The resulting host structure is:

```text
/path/to/music/
  Artist/
    Album/
      Track.flac

/path/to/aurral/
  _flows/
  _playlists/
    New Releases.m3u
  _playlist_downloads/
    New Releases/
      Artist/
        Album/
          Track.flac
```

## How playlist paths are resolved

Aurral M3U entries are resolved using Aurral’s virtual `/data/_playlists`
location, so `../Artist/...` resolves inside the configured music library.
A regular entry such as:

```text
../Comeback Kid/Chosen Hell/03 - Shedding Season.flac
```

is resolved against the configured Aurral playlist directory and must point
inside `MUSIC_PATH`.

Entries resolving inside the sibling `_flows` directory are ignored. They are
already managed by Aurral Flows and are not copied or linked by this project.

## Run with Docker Compose

```bash
cp .env.example .env
# Edit .env with your paths and UID/GID.
docker compose config
docker compose up -d
docker compose logs -f playlist-sync
```

The service checks playlists periodically. It creates one folder per M3U file
under `<AURRAL_PATH>/_playlist_downloads`.

## Deploy with Komodo

1. Push the repository to your Git provider.
2. Create a Komodo Stack using this Git repository.
3. Set the repository branch and use the repository root as the Run Directory.
4. Set the Compose file path to `compose.yaml`.
5. Provide the variables from `.env.example` in Komodo's Stack Environment
   configuration, or create a real `.env` file in the Stack working directory.
6. The Compose file uses `${...}` interpolation. Make sure Komodo supplies
   these variables when it runs `docker compose config` and deploys. A checked-in
   `.env.example` is documentation only; Compose does not automatically load it.
7. Save, pull the latest commit, and deploy.

## Safety and behavior

- Original music files are never moved, renamed, or deleted.
- Only generated files under `_playlist_downloads` are cleaned up.
- Flow tracks under `_flows` are ignored.
- Tracks outside the configured music root are rejected.
- Playlist output folders are removed when their M3U playlist is deleted.
- If an M3U cannot be read, its existing output is preserved for that scan.
- The output directory is exclusively managed by this synchronizer.
- Hardlinks share file contents; do not edit files through the generated
  playlist folders.
- If hardlinks are unavailable, copies are made when `COPY_FALLBACK=true`.

## Verify hardlinks

Compare inode numbers on the host for a source track and its generated
playlist counterpart. Matching inode numbers indicate a hardlink:

```bash
ls -li "/path/to/music/Artist/Album/Track.flac"
ls -li "/path/to/aurral/_playlist_downloads/Playlist/Artist/Album/Track.flac"
```

## Permissions

The synchronizer must be able to read `MUSIC_PATH` and
`AURRAL_PATH/_playlists`, and write to `AURRAL_PATH/_playlist_downloads`.
Adjust `PUID` and `PGID` to match your host permissions.
