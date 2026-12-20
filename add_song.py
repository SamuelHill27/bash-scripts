import argparse
import configparser
import glob
import os
import re
import subprocess

from mutagen.id3._frames import TIT1, TIT2, TPE1
from mutagen.mp3 import MP3

import m3update

config = configparser.ConfigParser()
config.read(os.path.join(os.path.dirname(__file__), "config.ini"))

music_home_dir = os.path.expanduser(config["addsong"]["music_home_dir"])
audio_ext = config["addsong"]["audio_ext"]
browser = config["addsong"]["browser"]

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_playlists():
    playlists = list(
        filter(
            lambda f: os.path.isdir(os.path.join(music_home_dir, f))
            and not f.startswith("."),
            os.listdir(music_home_dir),
        )
    )
    return playlists


def get_args(parser):
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Output helpful information during script execution",
    )

    parser.add_argument(
        "-l", "--list", action="store_true", help="List all available playlists"
    )

    parser.add_argument(
        "-r", "--remove", type=str, help="Remove a song from the music library"
    )

    parser.add_argument(
        "-c",
        "--check",
        action="store_true",
        help="Check if playlist contains all songs in corresponding folder",
    )

    parser.add_argument(
        "-f",
        "--find",
        type=re.compile,
        help="Determine if a song is present in the music library",
    )


def in_library_root(folder):
    return os.path.normpath(folder) == os.path.normpath(music_home_dir)


def update_playlist(folder):
    # Hand the folder to m3update rather than rewriting its playlist from a
    # directory listing, which loses the playlist's order and every song that
    # is not an mp3. It only adds the songs the playlist is missing and drops
    # the entries whose file is gone, the same as its daily run
    playlist = os.path.join(folder, f"{os.path.basename(folder)}.m3u")
    if not os.path.isfile(playlist):
        open(playlist, "a", encoding="utf-8").close()
    m3update.sync(playlist)


def remove_song(target_name):
    # Song titles often carry brackets, which glob would read as a pattern
    search_path = os.path.join(
        glob.escape(music_home_dir), "**", glob.escape(f"{target_name}{audio_ext}")
    )
    song_paths = glob.glob(search_path, recursive=True)

    if not song_paths:
        print(
            color_text(
                f"Error: Song '{target_name}' not found in any playlist", ansi_red
            )
        )
        exit(1)

    os.remove(song_paths[0])

    folder = os.path.dirname(song_paths[0])
    playlist = "music library"
    if not in_library_root(folder):
        playlist = os.path.basename(folder)
        update_playlist(folder)

    print(f"Removed '{target_name}' from {playlist}")


def check_playlists(playlists):
    for playlist in playlists:
        with open(f"{music_home_dir}/{playlist}/{playlist}.m3u", "r") as f:
            playlist_length = len(f.readlines())

        song_count = len(
            glob.glob(os.path.join(f"{music_home_dir}/{playlist}", f"*{audio_ext}"))
        )

        if verbose:
            print(
                f"playlist: {playlist}, playlist_length: {playlist_length}, song_count: {song_count}"
            )

        if playlist_length != song_count:
            print(
                color_text(
                    f"Playlist '{playlist}' is missing {playlist_length - song_count} song(s)",
                    ansi_red,
                )
            )
            exit(1)

    print("Playlist check complete!")


def find_song(pattern):
    found = False
    for root, dirs, files in os.walk(music_home_dir):
        for file in files:
            if file.endswith(audio_ext) and pattern.search(file):
                print(os.path.relpath(os.path.join(root, file), music_home_dir))
                found = True

    if not found:
        print(f"No song found matching '{pattern}'")


def handle_args(parser):
    args, _ = parser.parse_known_args()

    global verbose
    verbose = args.verbose
    if verbose:
        print("Verbose mode enabled")

    playlists = get_playlists()

    if args.list:
        print(*playlists, sep="  ")
        exit(0)

    if args.remove is not None:
        remove_song(args.remove)
        exit(0)

    if args.check:
        check_playlists(playlists)
        exit(0)

    if args.find is not None:
        find_song(args.find)
        exit(0)


def get_metadata_args(parser):
    parser.add_argument(
        "-p",
        "--playlist",
        type=str,
        default=music_home_dir,
        help=f"The playlist you want to save the file to (default: {music_home_dir})",
    )

    parser.add_argument(
        "-t",
        "--title",
        type=str,
        default="%(title)s",
        help="The title for the songs metadata you want to change (default: from video metadata)",
    )

    parser.add_argument(
        "-a",
        "--artist",
        type=str,
        default="Unknown Artist",
        help="The artist for the songs metadata you want to change (default: Unknown Artist)",
    )

    parser.add_argument(
        "-s",
        "--show",
        type=str,
        default="",
        help="The show for the songs metadata you want to specify",
    )


def get_user_input(args, parser):
    if (
        args.playlist == parser.get_default("playlist")
        and args.title == parser.get_default("title")
        and args.artist == parser.get_default("artist")
        and args.show == ""
    ):
        print(*get_playlists(), sep="  ")
        args.playlist = (
            input("Enter playlist from above (skip for none): ") or args.playlist
        )
        args.title = input("Enter title (skip for from video metadata): ") or args.title
        args.artist = input(f"Enter artist (skip for {args.artist}): ") or args.artist
        args.show = input("Enter show (skip for none): ") or args.show


def validate_args(args):
    if args.playlist != music_home_dir and not os.path.isdir(
        os.path.join(music_home_dir, args.playlist)
    ):
        print(
            color_text(
                f"Error: Playlist '{args.playlist}' does not exist. Use -l to list available playlists",
                ansi_red,
            )
        )
        exit(1)

    if not args.url.startswith("http"):
        print(color_text(f"Error: URL '{args.url}' is not valid", ansi_red))
        exit(1)


def download_song(args):
    artist_or_blank = f"{args.artist} - " if args.artist != "Unknown Artist" else ""
    show_or_blank = f" ({args.show})" if args.show != "" else ""
    args.title += show_or_blank
    filename = f"{artist_or_blank}{args.title}{audio_ext}"

    cmd = [
        "yt-dlp",
        "-x",
        "--audio-format",
        audio_ext.lstrip("."),
        "--audio-quality",
        "0",
        # "--cookies-from-browser", browser,
        "--ppa",
        "EmbedThumbnail+ffmpeg_o:-c:v mjpeg -vf crop=\"'if(gt(ih,iw),iw,ih)':'if(gt(iw,ih),ih,iw)'\"",
        "--embed-thumbnail",
        "--add-metadata",
        "-o",
        os.path.join(music_home_dir, args.playlist, filename),
        args.url,
    ]

    pip_upgrade_cmd = ["pip", "install", "--upgrade", "yt-dlp"]

    if not verbose:
        cmd.insert(1, "-q")
        pip_upgrade_cmd.insert(2, "-q")
    else:
        print("Trying to upgrade yt-dlp...")

    try:
        subprocess.run(pip_upgrade_cmd, check=True)
        subprocess.run(cmd, check=True)
    except subprocess.CalledProcessError as e:
        print(color_text(f"Error: {e}", ansi_red))
        exit(1)


def set_metadata(file_path, args, parser):
    try:
        audio = MP3(file_path)
        if not audio.tags:
            raise ValueError("No tags found in the file")
        if parser.get_default("title") not in args.title:
            audio.tags["TIT2"] = TIT2(encoding=3, text=args.title)
        if args.artist != parser.get_default("artist"):
            audio.tags["TPE1"] = TPE1(encoding=3, text=args.artist)
        if args.show != "":
            audio.tags["TIT1"] = TIT1(encoding=3, text=args.show)
        audio.save()
    except Exception as e:
        print(color_text(f"Error setting metadata: {e}", ansi_red))
        exit(1)


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} downloads a youtube mp3 file to {music_home_dir}"
    )

    get_args(parser)
    handle_args(parser)

    get_metadata_args(parser)

    parser.add_argument(
        "url", type=str, help="The youtube url of the song you want to download"
    )

    args, unknown_args = parser.parse_known_args()

    validate_args(args)
    get_user_input(args, parser)
    validate_args(args)

    if verbose:
        if unknown_args != []:
            print(color_text(f"Warning: Unknown args: {unknown_args}", ansi_orange))
        print(", ".join(f"{key}: {value}" for key, value in args.__dict__.items()))

    print("Downloading song...")
    download_song(args)
    print("Download complete!")

    mp3_files = glob.glob(os.path.join(music_home_dir, f"*{audio_ext}")) + glob.glob(
        os.path.join(music_home_dir, args.playlist, f"*{audio_ext}")
    )
    most_recent_mp3_file = max(mp3_files, key=os.path.getctime)

    print("Setting metadata...")
    set_metadata(most_recent_mp3_file, args, parser)

    song_name = os.path.basename(most_recent_mp3_file).rsplit(".", 1)[0]
    print(f'"{song_name}" added to {args.playlist}')

    folder = os.path.dirname(most_recent_mp3_file)
    if not in_library_root(folder):
        update_playlist(folder)


if __name__ == "__main__":
    main()
