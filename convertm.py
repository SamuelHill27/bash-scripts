import argparse
import glob
import os
import shutil
import subprocess

mp4_exts = (".mp4", ".m4v")
mp4_ext = ".mp4"
# Only used with --keep, where the encode cannot take the source's own name
av1_ext = ".av1.mp4"

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "directory", type=str, help="The directory of mp4 files to convert"
    )

    parser.add_argument(
        "-q",
        "--quantiser",
        type=int,
        # Video sits higher on this scale than the stills convertp encodes: a
        # still only pays for its detail once, while video pays on every frame,
        # and a quantiser low enough for near-lossless stills costs more than
        # the phone's own encode spent
        default=130,
        choices=range(0, 256),
        metavar="0-255",
        help="Av1 quantiser for the encoded video, lower is better (default: 130)",
    )

    parser.add_argument(
        "-d",
        "--device",
        type=str,
        help="Drm render node to encode on (default: the first one that does av1)",
    )

    parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Also convert mp4s in sub directories",
    )

    parser.add_argument(
        "-k",
        "--keep",
        action="store_true",
        help=f"Keep the source files, writing the encode to a {av1_ext} name instead "
        "of replacing them",
    )

    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show what would happen without writing or deleting anything",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Output helpful information during script execution",
    )


def run_ffmpeg(ffmpeg_args):
    return subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + ffmpeg_args,
        capture_output=True,
        text=True,
    )


def encodes_av1(device):
    # The smallest frame the vcn encoder accepts, so the probe says whether the
    # node can encode av1 at all rather than whether it liked these dimensions
    result = run_ffmpeg(
        [
            "-vaapi_device", device,
            "-f", "lavfi", "-i", "color=black:s=320x128", "-frames:v", "1",
            "-vf", "format=p010,hwupload",
            "-c:v", "av1_vaapi",
            "-f", "null", "-",
        ]
    )
    return result.returncode == 0


def find_av1_device():
    # A machine with both an igpu and a discrete card exposes a render node for
    # each, and only some of them have an av1 encoder behind them
    for device in sorted(glob.glob("/dev/dri/renderD*")):
        if encodes_av1(device):
            return device
    return None


def validate_args(args):
    if not os.path.isdir(args.directory):
        print(color_text(f"Error: '{args.directory}' is not a directory", ansi_red))
        exit(1)

    for dependency in ("exiftool", "ffmpeg", "ffprobe"):
        if shutil.which(dependency) is None:
            print(color_text(f"Error: {dependency} is not installed", ansi_red))
            exit(1)

    if args.device is None:
        args.device = find_av1_device()
        if args.device is None:
            print(color_text("Error: no render node can encode av1", ansi_red))
            exit(1)
    elif not encodes_av1(args.device):
        print(color_text(f"Error: '{args.device}' cannot encode av1", ansi_red))
        exit(1)

    if verbose:
        print(f"encoding on {args.device}")


def find_mp4s(directory, recursive):
    mp4s = []
    for root, dirs, files in os.walk(directory):
        dirs.sort()
        mp4s += [
            os.path.join(root, file)
            for file in sorted(files)
            if file.lower().endswith(mp4_exts)
        ]
        if not recursive:
            break
    return mp4s


def video_codec(source):
    # An mp4 goes back out as an mp4, so the codec is the only thing separating a
    # converted file from one still waiting; without this a second run would
    # re-encode everything and lose a generation of quality each time
    result = subprocess.run(
        [
            "ffprobe",
            "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=codec_name",
            "-of", "default=nw=1:nk=1",
            source,
        ],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def report_ffmpeg_error(result):
    # ffmpeg unwinds every thread it touched on the way out, so only the first
    # line says anything useful unless the whole trace was asked for
    lines = result.stderr.strip().splitlines()
    if verbose:
        for line in lines:
            print(f"  {line}")
    return lines[0] if lines else "ffmpeg failed"


def encode_args(source, target, args):
    # Rotation is left to ffmpeg's own autorotate, which turns the picture as it
    # decodes, because exiftool does not carry a display matrix between files and
    # a rotated source would otherwise come out lying on its side
    return [
        "-vaapi_device", args.device,
        "-i", source,
        # Phone video is variable frame rate, and ffmpeg would otherwise force it
        # to a constant rate on the way out and drop every frame that did not
        # land on the grid, so the timing is passed through as it was shot
        "-fps_mode", "passthrough",
        # The vcn encoder codes width in multiples of 8, and 4:2:0 chroma needs
        # an even height, so anything else gets rounded up and the added pixels
        # filled with zeroed chroma, which decodes to a bright green bar rather
        # than to neutral grey. Autorotate is prepended to this chain, so iw and
        # ih are the turned dimensions the encoder will actually be handed, not
        # the ones the file stores
        "-vf", "crop=trunc(iw/8)*8:trunc(ih/2)*2:0:0,format=p010,hwupload",
        "-c:v", "av1_vaapi",
        "-rc_mode", "CQP",
        "-global_quality", str(args.quantiser),
        # The audio is aac already and mp4 holds it as-is, so it rides along
        # untouched rather than losing a generation to a needless re-encode
        "-c:a", "copy",
        # Carries the stream level tags exiftool leaves alone, such as the
        # creation time and language on each track
        "-map_metadata", "0",
        "-f", "mp4", target,
    ]


def encode_mp4(source, target, args):
    # Encode aside and swap in, so a failed encode never leaves a partial mp4
    # behind, and so an in place conversion still has its source to read the
    # metadata off once the encode is done
    temp_target = f"{target}.tmp"
    try:
        result = run_ffmpeg(encode_args(source, temp_target, args))

        if result.returncode != 0:
            raise RuntimeError(report_ffmpeg_error(result))

        # A fixed quantiser spends whatever the picture asks for, and dense
        # detail such as foliage can ask for more than the phone's own encode
        # used, so an encode that grew is dropped instead of swapped in
        if os.path.getsize(temp_target) >= os.path.getsize(source):
            os.remove(temp_target)
            return False

        # The make, model and gps tags live outside what ffmpeg copies over, and
        # they go on before the swap because the source may be the target
        copy_metadata(source, temp_target)

        os.replace(temp_target, target)
        return True
    except Exception:
        if os.path.isfile(temp_target):
            os.remove(temp_target)
        raise


def copy_metadata(source, target):
    result = subprocess.run(
        [
            "exiftool",
            "-TagsFromFile",
            source,
            "-All:All",
            "-FileModifyDate",
            "-overwrite_original",
            target,
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "exiftool failed")

    if verbose:
        print(f"  {result.stdout.strip()}")


def convert(source, args):
    # Catches both a library that was converted already and the encodes a --keep
    # run left next to their sources
    if video_codec(source) == "av1":
        if verbose:
            print(f"{os.path.basename(source)} (already av1)")
        return False

    base = os.path.splitext(source)[0]
    target = f"{base}{av1_ext}" if args.keep else f"{base}{mp4_ext}"
    # An mp4 keeps its name, so the encode takes the source's place; only an m4v
    # or a --keep run writes somewhere the source is not
    in_place = target == source
    reusing = not in_place and os.path.isfile(target)
    action = "reusing existing mp4" if reusing else "encoding"

    print(f"{os.path.basename(source)} -> {os.path.basename(target)} ({action})")
    if args.dry_run:
        return True

    if reusing:
        copy_metadata(source, target)
    elif not encode_mp4(source, target, args):
        print(
            color_text(
                "  encode came out no smaller than the source, leaving it alone",
                ansi_orange,
            )
        )
        return False

    # An in place conversion has already taken the source's name
    if not args.keep and not in_place:
        os.remove(source)

    return True


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} re-encodes every mp4 in a directory "
        "to av1 on the gpu's av1 encoder, carrying over all metadata, and replaces "
        "the originals with them"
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

    mp4s = find_mp4s(args.directory, args.recursive)
    if not mp4s:
        print(f"No mp4 files found in '{args.directory}'")
        return

    converted = 0
    skipped = 0
    failed = 0
    for mp4 in mp4s:
        # A failed conversion keeps its source, so a later run can retry it
        try:
            if convert(mp4, args):
                converted += 1
            else:
                skipped += 1
        except Exception as e:
            failed += 1
            print(
                color_text(f"Warning: {os.path.basename(mp4)} failed ({e})", ansi_orange)
            )

    print(f"Converted {converted}/{len(mp4s)} mp4 files", end="")
    print(f" ({skipped} left as they were)" if skipped else "")
    if failed:
        exit(1)


if __name__ == "__main__":
    main()
