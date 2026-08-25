import argparse
import os
import re
import struct
import subprocess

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


def gain_map_tags(path):
    result = run(["exiftool", "-s3", "-XMP-hdrgm:Version", "-XMP-GContainer:DirectoryItemSemantic", path])
    return bool(result.stdout.strip())


def orientation(path):
    result = run(["exiftool", "-s3", "-n", "-Orientation", path])
    value = result.stdout.strip()
    return int(value) if value.isdigit() else 1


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
                      "-overwrite_original", temp_target])
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or "exiftool failed")

        os.replace(temp_target, path)
    finally:
        for temp_file in (temp_stream, temp_target):
            if os.path.isfile(temp_file):
                os.remove(temp_file)


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} repairs avif files an earlier convertp left "
        "with a zero channel pixi box or gain map xmp, by re-wrapping the encoded stream "
        "rather than encoding it again"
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

    repaired = 0
    leaning = []
    failed = 0
    for avif in avifs:
        channels = pixi_channels(avif)
        reasons = []
        if channels == 0:
            reasons.append("pixi says zero channels")
        if gain_map_tags(avif):
            reasons.append("gain map xmp")

        # Not repairable without re-encoding: the pixels were coded the way the
        # sensor stored them and only the exif tag says which way is up
        if orientation(avif) != 1:
            leaning.append(avif)

        if not reasons:
            if verbose:
                print(f"{os.path.basename(avif)} (already fine)")
            continue

        before = os.path.getsize(avif)
        print(f"{os.path.basename(avif)} ({', '.join(reasons)})")
        if args.dry_run:
            repaired += 1
            continue

        try:
            repair(avif)
            after = os.path.getsize(avif)
            repaired += 1
            if verbose:
                print(f"  {before} -> {after} bytes")
        except Exception as e:
            failed += 1
            print(color_text(f"Warning: {os.path.basename(avif)} failed ({e})", ansi_orange))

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
