# bin

A personal collection of scripts for keeping a home media setup running:
converting and tagging a camera photo library, maintaining music playlists,
wrapping a couple of systemd services, waking machines over the network, and
driving a living-room PC from a phone.

Everything here is designed to live in `~/bin` and be run by hand, by a GNOME
keyboard shortcut, or by a user systemd service (see [Automation](#automation)).

## Photo pipeline

The daily photo flow turns a directory of phone exports (jpegs + mp4s) into a
synced library of avif stills and av1 videos, with searchable tags.

| Script | What it does |
| --- | --- |
| `convertp.py` | Converts every jpeg in a directory to avif on the GPU's AV1 encoder, carrying over all metadata and the embedded thumbnail, then deletes the jpegs. Writes atomically so syncthing never sees a half-finished file. |
| `convertm.py` | Re-encodes every mp4 in a directory to AV1 on the GPU, carrying over all metadata, and replaces the originals. |
| `webp2avif.py` | One-shot transcode of a webp library to avif — the throwaway companion for webps that an older `convertp` produced before it emitted avif. Lossy-to-lossy; quality is capped by the original webp. |
| `convertp-repair.py` | Repairs avif files an earlier `convertp` left with a zero-channel `pixi` box, gain-map XMP, or little-endian exif, by re-wrapping the encoded stream or rewriting the exif instead of re-encoding. |
| `tagp.py` | Tags every untagged photo in a directory with what a local vision model sees in it and where it was taken (nearest town/region via GeoNames), written as XMP keywords and an EXIF description so galleries can search them. Starts its own llama.cpp server if none is answering, and shuts it down afterwards. |
| `datefromname.py` | Sets file timestamps from `YYYYMMDD_HHMMSS` patterns in filenames (interactive, webp-focused). |
| `restoremeta` | Restores EXIF from the phone's Syncthing `.stversions` onto converted stills. |

Common flags across the converters: `-q/--quantiser` (AV1 quality, default
130), `-d/--device` (pick the DRM render node), `-r/--recursive`,
`-n/--dry-run`, `-v/--verbose`. `convertp.py` and `convertm.py` also take
`-k/--keep` to keep the source files.

## Music

| Script | What it does |
| --- | --- |
| `addsong` / `add_song.py` | Downloads a YouTube song as an mp3 into the music library, tags it, and adds it to a playlist's `.m3u`. The wrapper installs `mutagen` if missing. Supports `--list`, `--remove`, `--check`, and `--find`. |
| `m3update.py` | Keeps each folder's playlist in step with the folder, across the whole library: appends songs the playlist doesn't mention and removes entries for files that are gone. Handles accent-composed vs decomposed filenames so synced songs aren't added twice or dropped. |

`add_song.py` reads its settings from `config.ini` (see below) and needs
`yt-dlp` and `mutagen`.

## Services & networking

| Script | What it does |
| --- | --- |
| `httpservice` | Short wrapper for `systemctl` commands on `httpd.service`. |
| `syncservice` | Short wrapper for `systemctl --user` commands on `syncthing.service`. |
| `rdp-audio-switch` | While someone is connected through GNOME Desktop Sharing (RDP), sends the PC's sound to a silent virtual output instead of the speakers, switching back on disconnect. Intended to run as an always-on user service. |
| `wake-host.py` | Sends a Wake-on-LAN magic packet and waits for the machine to become reachable. Per-host config in `~/.config/wake-host/<host>.conf` (`MAC=`, optional `PORT=`); see `wake-host-example/`. |

## TV remote

Controls for a living-room PC (GNOME on Wayland) driven from a phone through
KDE Connect / GSConnect remote input. The phone sends key combinations, GNOME
custom shortcuts run these scripts, and the scripts synthesise input through
Mutter's `org.gnome.Mutter.RemoteDesktop` D-Bus API, so there's no root,
`ydotool` or extra service.

| Script | What it does |
| --- | --- |
| `tv-key` | `back` sends the XF86Back key (browser history back; unlike Alt+Left, a page such as YouTube can't claim it). `slower` / `faster` send Shift+comma / Shift+period, YouTube's playback-speed shortcuts. |
| `tv-scroll` | `up` / `down` scroll smoothly under the pointer. A tap moves `TAP` pixels; a held key (the phone repeats it about every 50 ms) scrolls at `HOLD_SPEED` pixels per second. The first press starts a small background helper that takes later presses over a socket and exits after 5 s idle. Tune the constants at the top of the script. |

The shortcuts, set as GNOME custom keybindings
(`org.gnome.settings-daemon.plugins.media-keys`) with each script's absolute
path:

| Keys | Action |
| --- | --- |
| Ctrl+Shift+F6 | `tv-key back` |
| Ctrl+Shift+F7 | GNOME overview (`org.gnome.shell.keybindings toggle-overview`) |
| Ctrl+Shift+F8 / F9 / F10 | Mute / volume down / volume up (built-in media keys) |
| Ctrl+Shift+F11 / F12 | `tv-key slower` / `tv-key faster` |
| F8 / F9 | `tv-scroll up` / `tv-scroll down` (no modifiers: Ctrl held during a scroll would zoom the browser) |

Two things learned the hard way, both noted in the scripts: Mutter can drop the
first event of a new session, so each script sends a harmless one first; and on
a UK layout, sending the `<` / `>` keysyms directly types `z` / `x`, so
`tv-key` holds Shift and presses comma / period instead.

## Helpers

| Script | What it does |
| --- | --- |
| `eh` | Calls the `-h`/help path of another script in this directory. |
| `weblink` | Creates a `.desktop` launcher file for a URL in `~/.local/share/applications`. |

## Configuration

- `config.ini` (see `config.ini.example`): settings for `addsong` —
  `music_home_dir`, `audio_ext`, `browser`. Copy the example and edit:

  ```bash
  cp config.ini.example config.ini
  ```

- `~/.config/wake-host/`: one `<host>.conf` per machine for `wake-host.py`,
  plus an optional `default` file naming the machine to wake when none is
  given. Examples live in `wake-host-example/`.

## Automation

`systemd-services.txt` documents which scripts run under user systemd
services and timers (unit files in `~/.config/systemd/user/`): a daily
camera-conversion service running `convertp.py` → `convertm.py` → `tagp.py`,
a daily playlist sync running `m3update.py`, and an always-on
`rdp-audio-switch` service. Useful checks:

```bash
systemctl --user list-timers
systemctl --user status <service>
journalctl --user -u <service> -n 50
```

## Requirements

- Python 3 (stdlib only for the converters; `mutagen` for `add_song.py`)
- `ffmpeg` and `exiftool` for the photo converters and `restoremeta`
- A GPU with AV1 encoding for `convertp.py`, `convertm.py`, and `webp2avif.py`
- `yt-dlp` for `addsong`
- GNOME on Wayland and PyGObject (`python3-gobject`) for `tv-key` and
  `tv-scroll`
- A local vision-model server (llama.cpp via the `qwen4` launcher in
  `~/.local/bin`) for `tagp.py`

## Layout

- `*-test/` directories hold sample files used while developing the
  converters; `__pycache__/` and the `*.log` files are runtime leftovers.
- Everything is personal-tooling quality: the scripts assume my own paths,
  hardware, and library layout.
