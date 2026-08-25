import argparse
import glob
import os
import shutil
import subprocess

jpeg_exts = (".jpg", ".jpeg")
avif_ext = ".avif"

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "directory", type=str, help="The directory of jpeg files to convert"
    )

    parser.add_argument(
        "-q",
        "--quantiser",
        type=int,
        # Vcn spends bits less efficiently than software av1, so this sits
        # lower than a software crf would. Retune it from here: some of what
        # looked like compression damage was the colour tagging below, so the
        # bitrate needed may be lower than 90 once the tags are right
        default=110,
        choices=range(0, 256),
        metavar="0-255",
        help="Av1 quantiser for the encoded avif files, lower is better "
        "(default: 130)",
    )

    parser.add_argument(
        "-d",
        "--device",
        type=str,
        help="Drm render node to encode on (default: the first one that does av1)",
    )

    parser.add_argument(
        "-b",
        "--depth",
        type=str,
        choices=("8", "10"),
        default="8",
        help="Bit depth to encode at, 8 matches what android decodes cleanly "
        "(default: 8)",
    )

    parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Also convert jpegs in sub directories",
    )

    parser.add_argument(
        "-k",
        "--keep",
        action="store_true",
        help="Keep the jpeg files instead of deleting them after conversion",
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
            "-vf", "format=nv12,hwupload",
            "-c:v", "av1_vaapi",
            "-f", "avif", os.devnull,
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


def find_jpegs(directory, recursive):
    jpegs = []
    for root, dirs, files in os.walk(directory):
        dirs.sort()
        jpegs += [
            os.path.join(root, file)
            for file in sorted(files)
            if file.lower().endswith(jpeg_exts)
        ]
        if not recursive:
            break
    return jpegs


def report_ffmpeg_error(result):
    # ffmpeg unwinds every thread it touched on the way out, so only the first
    # line says anything useful unless the whole trace was asked for
    lines = result.stderr.strip().splitlines()
    if verbose:
        for line in lines:
            print(f"  {line}")
    return lines[0] if lines else "ffmpeg failed"


def encode_args(source, target, args):
    # No iccdetect: pixel jpegs carry a plain sRGB profile, so it added nothing
    # except a color_trc of iec61966-2-1, which is legal but rare enough in
    # avif that android's decoder appears to mishandle it. sRGB and bt709
    # differ mostly in the near black toe, which is where the damage showed.
    # Jpeg is bt601, so the matrix is converted rather than just relabelled
    pixel_format = "p010" if args.depth == "10" else "nv12"
    return [
        "-vaapi_device", args.device,
        "-noautorotate", "-i", source, "-frames:v", "1",
        # The vcn encoder codes width in multiples of 8, and 4:2:0 chroma needs
        # an even height, so anything else gets rounded up and the added pixels
        # filled with zeroed chroma. That is not neutral grey but the furthest
        # green the colour space reaches. The container still declares the true
        # size, so the padding sits outside the image the file claims to be, but
        # every decoder here draws the coded frame instead and shows the bar.
        # The crop costs up to 7 columns, which is why the stale exif dimensions
        # copied afterwards have to go: they describe the uncropped jpeg
        "-vf", f"crop=trunc(iw/8)*8:trunc(ih/2)*2:0:0,"
               f"scale=in_range=full:out_range=full:"
               f"in_color_matrix=auto:out_color_matrix=bt709,"
               f"format={pixel_format},hwupload",
        "-c:v", "av1_vaapi",
        "-color_range", "pc",
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-rc_mode", "CQP",
        "-global_quality", str(args.quantiser),
        "-f", "avif", target,
    ]


def encode_avif(source, target, args):
    # Encode aside and swap in, so a failed encode never leaves a partial avif
    # behind for a later run to mistake for a finished conversion
    temp_target = f"{target}.tmp"
    try:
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
            # The crop above narrows the image, so these describe a frame that
            # is not the one in the file. Aves lays out from them before the
            # decode finishes, which is what warps the first view of a photo
            "--ExifImageWidth",
            "--ExifImageHeight",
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
        return

    if action == "encoding":
        encode_avif(source, target, args)

    copy_metadata(source, target)

    if not args.keep:
        os.remove(source)


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} converts every jpeg in a directory "
        "to avif on the gpu's av1 encoder, carrying over all metadata and the "
        "embedded thumbnail, then deletes the jpegs"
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

    jpegs = find_jpegs(args.directory, args.recursive)
    if not jpegs:
        print(f"No jpeg files found in '{args.directory}'")
        return

    converted = 0
    for jpeg in jpegs:
        # A failed conversion keeps its jpeg, so a later run can retry it
        try:
            convert(jpeg, args)
            converted += 1
        except Exception as e:
            print(color_text(f"Warning: {os.path.basename(jpeg)} failed ({e})", ansi_orange))

    print(f"Converted {converted}/{len(jpegs)} jpeg files")
    if converted != len(jpegs):
        exit(1)


if __name__ == "__main__":
    main()