import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"

avif_ext = ".avif"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "path", type=str, help="An avif file, or a directory of avif files, to repair"
    )
    parser.add_argument(
        "-r", "--recursive", action="store_true", help="Also repair avifs in sub directories"
    )
    parser.add_argument(
        "-n", "--dry-run", action="store_true", help="Show what would be repaired without writing"
    )
    parser.add_argument(
        "-j", "--jobs", type=int, default=os.cpu_count() or 1,
        help="How many files to repair at once (default: one per cpu)"
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Output helpful information")


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def pixi_channels(path):
    # The one defect that has to be read out of the container rather than asked
    # for, since exiftool reports the frame's real depth either way
    with open(path, "rb") as handle:
        data = handle.read(65536)
    match = re.search(b"pixi", data)
    if match is None:
        return None
    start = match.start() - 4
    size = struct.unpack(">I", data[start : start + 4])[0]
    if size < 13:
        return None
    return data[start + 12]


def read_tags(paths):
    # A few hundred files to each exiftool rather than one exiftool per file
    # per check, which over the whole library is a minute against an hour
    tags = {}
    for start in range(0, len(paths), 500):
        result = run(
            ["exiftool", "-j", "-n", "-G1", "-fast", "-q", "-q",
             "-XMP-hdrgm:Version", "-XMP-GContainer:DirectoryItemSemantic",
             "-IFD0:Orientation", "-ExifByteOrder"]
            + paths[start : start + 500]
        )
        if result.stdout.strip():
            tags.update((entry["SourceFile"], entry) for entry in json.loads(result.stdout))
    return tags


def gain_map_tags(tags):
    return "XMP-hdrgm:Version" in tags or "XMP-GContainer:DirectoryItemSemantic" in tags


def orientation(tags):
    value = tags.get("IFD0:Orientation")
    return value if isinstance(value, int) else 1


def little_endian_exif(tags):
    # Android's ExifInterface reads an avif as heif, and stores the size it gets
    # from the container in big-endian before it has read the exif, then decodes
    # it in the exif's own byte order. Little-endian exif, which is what a pixel
    # writes, turns 2264x4032 into 55304x49167 in the media store
    return tags.get("File:ExifByteOrder") == "II"


def work_root():
    # Outside the synced folder, so syncthing never sees a half written avif,
    # but on the same filesystem so the finished one is renamed into place
    root = os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
        "convertp-repair",
    )
    os.makedirs(root, exist_ok=True)
    return root


def find_avifs(directory, recursive):
    avifs = []
    for root, dirs, files in os.walk(directory):
        dirs.sort()
        avifs += [
            os.path.join(root, file) for file in sorted(files) if file.lower().endswith(avif_ext)
        ]
        if not recursive:
            break
    return avifs


def repair(path):
    # The av1 stream is lifted out and re-wrapped rather than re-encoded, so the
    # picture is the same bytes it was and only the container around it changes
    temp_stream = f"{path}.obu.tmp"
    temp_target = f"{path}.tmp"
    try:
        result = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", path,
                      "-c", "copy", "-f", "obu", temp_stream])
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip().splitlines()[0] if result.stderr.strip() else "ffmpeg failed")

        result = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "obu",
                      "-i", temp_stream, "-c", "copy", "-f", "avif", temp_target])
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip().splitlines()[0] if result.stderr.strip() else "ffmpeg failed")

        result = run(["exiftool", "-TagsFromFile", path, "-All:All", "-FileModifyDate",
                      "-XMP-hdrgm:all=", "-XMP-GContainer:all=", "-XMP-GCamera:HdrPlusMakernote=",
                      "-TagsFromFile", "@", "-ExifImageWidth<ImageWidth", "-ExifImageHeight<ImageHeight",
                      "-ExifByteOrder=MM", "-overwrite_original", temp_target])
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "exiftool failed")

        os.replace(temp_target, path)
    finally:
        for temp_file in (temp_stream, temp_target):
            if os.path.isfile(temp_file):
                os.remove(temp_file)


def rewrite_exif(path):
    # Only the exif changes, so the av1 stream stays where it is. ExifByteOrder
    # only applies to exif that is being created, hence clearing it first, and
    # IFD1 is named because Exif:All alone leaves the thumbnail's orientation
    # behind
    with tempfile.TemporaryDirectory(dir=work_root()) as work_dir:
        work = os.path.join(work_dir, os.path.basename(path))
        shutil.copy2(path, work)
        result = run(["exiftool", "-Exif:All=", "-TagsFromFile", "@", "-Exif:All", "-IFD1:All",
                      "-ExifByteOrder=MM", "-overwrite_original", work])
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "exiftool failed")
        # A rename when the work directory shares the library's filesystem
        shutil.move(work, path)


def fix(path, reasons):
    before = os.stat(path)
    if reasons == ["little-endian exif"]:
        rewrite_exif(path)
    else:
        repair(path)

    # The media scanner and aves only re-read a file whose modify date has
    # moved. A photo with no DateTimeOriginal is dated by its modify date
    # though, so stamping it with the time of the repair would move it to
    # today. One second on is enough to be read again and nowhere near enough
    # to change where it sorts
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    return before.st_size, os.path.getsize(path)


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} repairs avif files an earlier convertp left "
        "with a zero channel pixi box, gain map xmp or little-endian exif, by re-wrapping "
        "the encoded stream or rewriting the exif rather than encoding it again"
    )
    get_args(parser)
    args, unknown_args = parser.parse_known_args()

    global verbose
    verbose = args.verbose

    if os.path.isfile(args.path):
        if not args.path.lower().endswith(avif_ext):
            print(color_text(f"Error: '{args.path}' is not an avif file", ansi_red))
            exit(1)
        avifs = [args.path]
    elif os.path.isdir(args.path):
        avifs = find_avifs(args.path, args.recursive)
        if not avifs:
            print(f"No avif files found in '{args.path}'")
            return
    else:
        print(color_text(f"Error: '{args.path}' is not a file or directory", ansi_red))
        exit(1)

    all_tags = read_tags(avifs)
    leaning = []
    broken = []
    for avif in avifs:
        tags = all_tags.get(avif, {})
        reasons = []
        if pixi_channels(avif) == 0:
            reasons.append("pixi says zero channels")
        if gain_map_tags(tags):
            reasons.append("gain map xmp")
        if little_endian_exif(tags):
            reasons.append("little-endian exif")

        # Not repairable without re-encoding: the pixels were coded the way the
        # sensor stored them and only the exif tag says which way is up
        if orientation(tags) != 1:
            leaning.append(avif)

        if not reasons:
            if verbose:
                print(f"{os.path.basename(avif)} (already fine)")
            continue

        print(f"{os.path.basename(avif)} ({', '.join(reasons)})")
        broken.append((avif, reasons))

    repaired = 0
    failed = 0
    if args.dry_run:
        repaired = len(broken)
    else:
        def attempt(item):
            try:
                return item[0], fix(*item), None
            except Exception as e:
                return item[0], None, e

        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            for avif, sizes, error in pool.map(attempt, broken):
                if error is None:
                    repaired += 1
                    if verbose:
                        print(f"  {os.path.basename(avif)}: {sizes[0]} -> {sizes[1]} bytes")
                else:
                    failed += 1
                    print(color_text(f"Warning: {os.path.basename(avif)} failed ({error})", ansi_orange))

    print(f"Repaired {repaired}/{len(avifs)} avif files")
    if leaning:
        print(color_text(
            f"{len(leaning)} file(s) rely on an exif orientation tag and cannot be "
            "straightened without re-encoding:", ansi_orange))
        for path in leaning[:10]:
            print(f"  {os.path.basename(path)}")
    if failed:
        exit(1)


if __name__ == "__main__":
    main()
