import argparse
import glob
import os
import shutil
import subprocess
import tempfile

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
        # Measured on a pixel 8 jpeg: this lands ~87% under the source at vmaf
        # 88.8, against ~68% at the near-lossless end of the scale. What it
        # gives up at 1:1 is sensor noise rather than detail, and the jpeg is
        # deleted afterwards, so it is deliberately not pushed further
        default=130,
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
            "-vf", "format=p010,hwupload",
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
    # iccdetect turns the jpeg's icc profile into the colour tags avif carries
    # natively, because exiftool cannot write an icc profile into an avif
    return [
        "-vaapi_device", args.device,
        # avif signals rotation with an irot property that ffmpeg does not
        # write, so a file leaning on the exif orientation tag alone comes out
        # upright in viewers that read exif and sideways in those that only
        # read irot. Letting ffmpeg apply the orientation here bakes it into
        # the pixels, and copy_metadata clears the tag so nothing turns it twice
        "-i", source, "-frames:v", "1",
        # The vcn encoder codes width in multiples of 8, and 4:2:0 chroma needs
        # an even height, so anything else gets rounded up and the added pixels
        # filled with zeroed chroma. That is not neutral grey but the furthest
        # green the colour space reaches. The container still declares the true
        # size, so the padding sits outside the image the file claims to be, but
        # every decoder here draws the coded frame instead and shows the bar
        # nv12 rather than p010: the jpeg is 8-bit and so is every viewer that
        # opens the result, and measured against these photos 10-bit cost about
        # 1% more bytes for a marginally worse ssim and reproduced dark and sky
        # gradients to exactly the same number of levels. It also puts the file
        # in the depth android galleries exercise least
        "-vf", "iccdetect,crop=trunc(iw/8)*8:trunc(ih/2)*2:0:0,format=nv12,hwupload",
        "-c:v", "av1_vaapi",
        "-rc_mode", "CQP",
        "-global_quality", str(args.quantiser),
        "-f", "obu", target,
    ]


def remux_args(source, target):
    # ffmpeg fills the avif's pixi box in from the pixel format it can see on
    # the encoder, and a vaapi encoder only ever hands it an opaque hardware
    # format, so muxing straight to avif writes a pixi claiming zero channels.
    # That is invalid, and the strict parsers some android galleries decode
    # with reject the file rather than draw it. Reading the encoded stream back
    # as raw obu makes ffmpeg take the format from the bitstream instead, which
    # fills pixi in correctly and tags the colour the encoder leaves
    # unspecified as the srgb these jpegs already are
    return [
        "-f", "obu", "-i", source,
        "-c", "copy",
        "-f", "avif", target,
    ]


def encode_avif(source, target, args):
    # Runs in the work directory, which convert clears away whether or not this
    # gets as far as the avif
    stream = f"{target}.obu"
    result = run_ffmpeg(encode_args(source, stream, args))

    if result.returncode != 0:
        raise RuntimeError(report_ffmpeg_error(result))

    result = run_ffmpeg(remux_args(stream, target))

    if result.returncode != 0:
        raise RuntimeError(report_ffmpeg_error(result))


def copy_metadata(source, target):
    result = subprocess.run(
        [
            "exiftool",
            # Android's ExifInterface reads an avif as heif, and stores the
            # size it gets from the container before it has read the exif. It
            # encodes that size in big-endian, the byte order it starts with,
            # then decodes it in whatever order the exif turns out to use. A
            # pixel jpeg's exif is little-endian, so the media store recorded
            # 2264x4032 as 55304x49167, and every gallery reading from it
            # showed that. Writing the exif big-endian makes the two orders
            # agree. ExifByteOrder only applies to exif that is being created,
            # so any exif already on a reused avif is cleared first
            "-Exif:All=",
            "-TagsFromFile",
            source,
            # The jpeg's modify date is deliberately left behind. Android's media
            # scanner and aves only re-read a file whose modify date has moved,
            # so stamping every version of the avif with the capture time kept
            # them on whatever dimensions they first indexed. Galleries sort by
            # the exif DateTimeOriginal that -All:All carries over anyway
            "-All:All",
            # The jpeg keeps a gain map as a second image appended after the
            # primary one, and xmp telling an hdr aware viewer to go and find
            # it. Only the primary image comes through the encoder, so in the
            # avif those directives describe something the file does not
            # contain, and aves sizes the image off them rather than drawing
            # it. The hdr+ makernote goes with them, being 77kb spent
            # describing a jpeg this script is about to delete
            "-XMP-hdrgm:all=",
            "-XMP-GContainer:all=",
            "-XMP-GCamera:HdrPlusMakernote=",
            # Cropping to the encoder's alignment leaves the jpeg's own record
            # of its width a few pixels out, so take it from the written avif
            "-TagsFromFile",
            "@",
            "-ExifImageWidth<ImageWidth",
            "-ExifImageHeight<ImageHeight",
            # The encoder already turned the image the right way up, so the
            # copied orientation would turn it a second time
            "-Orientation#=1",
            "-ExifByteOrder=MM",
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


def work_root():
    # Under the home directory rather than /tmp, which is a tmpfs here, so the
    # finished avif can be renamed into the library instead of copied
    root = os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
        "convertp",
    )
    os.makedirs(root, exist_ok=True)
    return root


def convert(source, args):
    target = f"{os.path.splitext(source)[0]}{avif_ext}"
    action = "reusing existing avif" if os.path.isfile(target) else "encoding"

    print(f"{os.path.basename(source)} -> {os.path.basename(target)} ({action})")
    if args.dry_run:
        return

    # The library is synced to the phone, and syncthing will happily send an
    # avif that is still between the encode and exiftool's rewrite. The phone
    # then indexes that version, and aves keeps the dimensions it read off it
    # after the finished file lands. So every step happens on a copy outside
    # the synced folder, and only the finished file is moved in, in one go
    with tempfile.TemporaryDirectory(dir=work_root()) as work_dir:
        work = os.path.join(work_dir, os.path.basename(target))

        if action == "encoding":
            encode_avif(source, work, args)
        else:
            shutil.copy2(target, work)

        copy_metadata(source, work)

        # A rename when the work directory shares the library's filesystem, so
        # syncthing only ever sees the avif complete or not at all
        shutil.move(work, target)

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
