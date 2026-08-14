"""One-shot transcode of an already-converted webp library to avif.

Throwaway companion to convertp.py, for the webps that convertp.py produced
before it emitted avif. The jpegs those webps came from are gone, so this is a
lossy-to-lossy hop: quality is capped by the webp pass and no setting here can
recover detail it discarded. See the quality note on --quantiser.
"""

import argparse
import glob
import os
import shutil
import subprocess

webp_ext = ".webp"
avif_ext = ".avif"

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "directory", type=str, help="The directory of webp files to convert"
    )

    parser.add_argument(
        "-q",
        "--quantiser",
        type=int,
        # Higher than the quantiser convertp encodes jpegs at, because a webp
        # has already thrown away what a jpeg still had: spending convertp's
        # quality on one only preserves the webp's own artefacts, at a size
        # larger than the webp itself. See the note below
        default=130,
        choices=range(0, 256),
        metavar="0-255",
        help="Av1 quantiser for the encoded avif files, lower is better "
        "(default: 130, see the note below)",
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
        help="Also convert webps in sub directories",
    )

    parser.add_argument(
        "-k",
        "--keep",
        action="store_true",
        help="Keep the webp files instead of deleting them after conversion",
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
    result = run_ffmpeg(
        [
            "-vaapi_device", device,
            "-f", "lavfi", "-i", "color=black:s=320x128", "-frames:v", "1",
            "-vf", "format=p010,hwupload",
            "-c:v", "av1_vaapi",
            "-f", "avif", os.devnull,
        ]
    )
    return result.returncode == 0


def find_av1_device():
    for device in sorted(glob.glob("/dev/dri/renderD*")):
        if encodes_av1(device):
            return device
    return None


def validate_args(args):
    if not os.path.isdir(args.directory):
        print(color_text(f"Error: '{args.directory}' is not a directory", ansi_red))
        exit(1)

    for dependency in ("exiftool", "ffmpeg"):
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


def find_webps(directory, recursive):
    webps = []
    for root, dirs, files in os.walk(directory):
        # Syncthing keeps its bookkeeping in dot directories next to the photos
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        webps += [
            os.path.join(root, file)
            for file in sorted(files)
            if file.lower().endswith(webp_ext)
        ]
        if not recursive:
            break
    return webps


def report_ffmpeg_error(result):
    lines = result.stderr.strip().splitlines()
    if verbose:
        for line in lines:
            print(f"  {line}")
    return lines[0] if lines else "ffmpeg failed"


def encode_args(source, target, args):
    # iccdetect turns the webp's icc profile into the colour tags avif carries
    # natively, because exiftool cannot write an icc profile into an avif
    return [
        "-vaapi_device", args.device,
        "-noautorotate", "-i", source, "-frames:v", "1",
        # The vcn encoder codes width in multiples of 8, and 4:2:0 chroma needs
        # an even height, so anything else gets rounded up and the added pixels
        # filled with zeroed chroma. That is not neutral grey but the furthest
        # green the colour space reaches. The container still declares the true
        # size, so the padding sits outside the image the file claims to be, but
        # every decoder here draws the coded frame instead and shows the bar
        # p010 gives the tv->pc range conversion more headroom in near-black,
        # where 8-bit only has a handful of levels to place shadow detail in
        "-vf", "iccdetect,crop=trunc(iw/8)*8:trunc(ih/2)*2:0:0,format=p010,hwupload",
        "-c:v", "av1_vaapi",
        "-rc_mode", "CQP",
        "-global_quality", str(args.quantiser),
        "-f", "avif", target,
    ]


def encode_avif(source, target, args):
    # Encode aside and swap in, so a failed encode never leaves a partial avif
    # behind for a later run to mistake for a finished conversion
    temp_target = f"{target}.tmp"
    try:
        # The panoramas in this library are far past the frame size the vcn
        # encoder takes, and the software encoder sizes its buffer pool off the
        # picture rather than the one frame asked of it, so falling back on them
        # asks for more memory than the machine has. The kernel then picks a
        # victim, and because this runs under the desktop's own cgroup that
        # victim can be the session itself, so they are left for the note below
        result = run_ffmpeg(encode_args(source, temp_target, args))

        if result.returncode != 0:
            raise RuntimeError(report_ffmpeg_error(result))

        os.replace(temp_target, target)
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
            # Google leaves two payloads in these files that survived the jpeg to
            # webp hop and cost more than the picture does: hdr+ intermediate
            # data the processed image no longer needs, and, in panoramas, a
            # duplicate of the photo as an embedded jpeg. The preview thumbnail
            # is small enough to be worth carrying, so it stays.
            "--XMP-GCamera:HDRPlusMakerNote",
            "--XMP-GImage:ImageData",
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
    target = f"{os.path.splitext(source)[0]}{avif_ext}"
    action = "reusing existing avif" if os.path.isfile(target) else "encoding"

    print(f"{os.path.basename(source)} -> {os.path.basename(target)} ({action})")
    if args.dry_run:
        return 0, 0

    if action == "encoding":
        encode_avif(source, target, args)

    copy_metadata(source, target)

    sizes = (os.path.getsize(source), os.path.getsize(target))

    if not args.keep:
        os.remove(source)

    return sizes


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} converts every webp in a directory "
        "to avif on the gpu's av1 encoder, carrying over all metadata, then deletes "
        "the webps",
        epilog="Quality note: these webps are already lossy, so avif cannot restore "
        "what they dropped. Measured on this library, -q 102 shrinks it by ~14%, "
        "-q 127 by ~32%, and -q 140 by ~41%, all staying above 0.97 ssim against the "
        "webp source. Below -q 89 the avif files come out larger than the webps, "
        "which is why this does not encode at the quantiser convertp uses on jpegs. "
        "The 62 panoramas larger than 8192x4352 are past what the gpu encoder takes "
        "and are reported as failures rather than converted.",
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

    webps = find_webps(args.directory, args.recursive)
    if not webps:
        print(f"No webp files found in '{args.directory}'")
        return

    converted = 0
    before = after = 0
    for webp in webps:
        # A failed conversion keeps its webp, so a later run can retry it
        try:
            source_size, target_size = convert(webp, args)
            before += source_size
            after += target_size
            converted += 1
        except Exception as e:
            print(
                color_text(
                    f"Warning: {os.path.basename(webp)} failed ({e})", ansi_orange
                )
            )

    print(f"Converted {converted}/{len(webps)} webp files")
    if before:
        gb = 1024**3
        print(
            f"{before / gb:.2f} GB -> {after / gb:.2f} GB "
            f"({100 * (1 - after / before):.0f}% smaller)"
        )
    if converted != len(webps):
        exit(1)


if __name__ == "__main__":
    main()
