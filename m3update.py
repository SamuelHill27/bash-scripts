import argparse
import os
import unicodedata

audio_exts = (".mp3", ".flac", ".opus", ".m4a", ".ogg", ".oga", ".wav", ".aac", ".wma")
m3u_ext = ".m3u"

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "directory", type=str, help="The music library holding the song folders"
    )

    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show what would be added or removed without writing anything",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Output helpful information during script execution",
    )


def validate_args(args):
    if not os.path.isdir(args.directory):
        print(color_text(f"Error: '{args.directory}' is not a directory", ansi_red))
        exit(1)


def normalise(name):
    # The same name can be stored with its accents composed or decomposed
    # depending on what wrote it, and the two compare unequal while naming one
    # file. Composing both sides is what stops a song that synced in from a
    # phone being added again under the spelling the playlist already carries
    return unicodedata.normalize("NFC", name)


def find_playlists(directory):
    # A folder's playlist is the m3u named after the folder. The library root
    # also holds hand made m3u files that draw songs from several folders at
    # once, and looking only one level down for a folder's own name is what
    # keeps this script away from those
    playlists = []
    for entry in sorted(os.scandir(directory), key=lambda entry: entry.name):
        if not entry.is_dir() or entry.name.startswith("."):
            continue

        playlist = os.path.join(entry.path, f"{entry.name}{m3u_ext}")
        if os.path.isfile(playlist):
            playlists.append(playlist)
        else:
            print(
                color_text(f"Warning: '{entry.name}' has no playlist", ansi_orange)
            )
    return playlists


def read_playlist(playlist):
    # utf-8-sig drops the byte order mark some editors start a file with, which
    # would otherwise stick to the first song's name and make it look gone
    with open(playlist, encoding="utf-8-sig") as file:
        return [line.rstrip("\n") for line in file]


def entry_name(line):
    # Bare file names are what these playlists hold, but a comment, a stray
    # blank line and a path would all be legal m3u, so read the last path
    # segment of anything that is not one of the first two
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    return normalise(os.path.basename(line))


def drop_stale(lines, present):
    kept = []
    removed = []
    for line in lines:
        name = entry_name(line)
        if name is None or name in present:
            kept.append(line)
            continue

        removed.append(line.strip())
        # An #EXTINF line describes the entry after it, so left behind it would
        # end up describing whichever song follows instead
        while kept and kept[-1].strip().startswith("#EXTINF"):
            kept.pop()
    return kept, removed


def write_playlist(playlist, lines):
    # Write beside the playlist and swap it in, so a run cut short partway
    # through cannot leave a song library's only index of itself truncated
    temp_playlist = f"{playlist}.tmp"
    try:
        with open(temp_playlist, "w", encoding="utf-8") as file:
            file.writelines(f"{line}\n" for line in lines)
        os.replace(temp_playlist, playlist)
    finally:
        if os.path.isfile(temp_playlist):
            os.remove(temp_playlist)


def sync(playlist, dry_run=False):
    folder = os.path.dirname(playlist)
    files = [entry.name for entry in os.scandir(folder) if entry.is_file()]
    songs = sorted(name for name in files if name.lower().endswith(audio_exts))

    # An entry stays as long as the folder holds a file of that name, audio or
    # not, so a song in a format missing from audio_exts is never dropped
    present = {normalise(name) for name in files}
    kept, removed = drop_stale(read_playlist(playlist), present)

    listed = {entry_name(line) for line in kept}
    missing = [song for song in songs if normalise(song) not in listed]

    name = os.path.basename(playlist)
    if not removed and not missing:
        if verbose:
            print(f"{name} is up to date")
        return 0, 0

    for entry in removed:
        print(f"{name} -= {entry}")
    for song in missing:
        print(f"{name} += {song}")

    if not dry_run:
        write_playlist(playlist, kept + missing)

    return len(missing), len(removed)


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} appends any song a folder holds but "
        "its own m3u playlist does not list to the end of that playlist, and "
        "removes any entry naming a file the folder no longer holds"
    )

    get_args(parser)
    args, unknown_args = parser.parse_known_args()

    global verbose
    verbose = args.verbose
    if verbose:
        if unknown_args != []:
            print(color_text(f"Warning: Unknown args: {unknown_args}", ansi_orange))
        print(", ".join(f"{key}: {value}" for key, value in args.__dict__.items()))

    validate_args(args)

    playlists = find_playlists(args.directory)
    if not playlists:
        print(f"No playlists found in '{args.directory}'")
        return

    added = 0
    removed = 0
    failed = 0
    for playlist in playlists:
        # One unreadable playlist is not a reason to leave the rest of the
        # library unlisted, so carry on and say so at the end
        try:
            playlist_added, playlist_removed = sync(playlist, args.dry_run)
            added += playlist_added
            removed += playlist_removed
        except Exception as e:
            print(color_text(f"Warning: {os.path.basename(playlist)} failed ({e})", ansi_orange))
            failed += 1

    print(
        f"Added {added} and removed {removed} songs "
        f"across {len(playlists) - failed} playlists"
    )
    if failed:
        exit(1)


if __name__ == "__main__":
    main()
