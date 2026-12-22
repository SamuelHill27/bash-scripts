import argparse
import base64
import ctypes
import fcntl
import http.client
import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor

image_exts = (".avif", ".jpg", ".jpeg", ".webp", ".png", ".heic")

# GeoNames, CC BY 4.0. Every town over a thousand people, plus the names of
# the regions and countries they sit in, is enough to name where a photo was
# taken without sending its coordinates anywhere
geonames_url = "https://download.geonames.org/export/dump/"
geonames_files = ("cities1000.zip", "admin1CodesASCII.txt", "countryInfo.txt")

# A town further than this from the photo is not where it was taken, but it
# still says which region and country it was in, up to the second distance
place_km = 25
region_km = 100

max_keywords = 15

# The model is qwen4 in llama.cpp, through the qwen4 launcher. Nothing keeps it
# loaded between runs, so when no server is answering tagp starts one itself,
# with the vision file and a short context, and shuts it down after the last
# photo. Loaded it holds most of the vram and about 7 GB of ram, which on a
# 14 GB machine is not something to leave sitting there all day
launcher = os.path.expanduser("~/.local/bin/qwen4")
launcher_args = ("--vision", "--no-files", "--no-think", "--ctx", "8192", "--yes")

# Loading reads about 17 GB off the disk, at idle io priority under the timer,
# so it gets a good while before the run gives up on it
start_timeout = 600

# The launcher exits with this when its memory check finds the model won't fit
# next to what's already running, rather than pushing the desktop into swap
memory_check_failed = 3

# A refused or dropped connection means the server has gone, most likely
# killed for memory. One tagp started itself is not coming back, so that ends
# the run at once. One started by hand gets this long to be brought back
# before the run gives up and leaves the rest for the next one
retry_waits = (30, 60, 120)
connection_errors = (urllib.error.URLError, http.client.HTTPException, ConnectionError, TimeoutError)

prompt = (
    "Index this photo for a photo library search. caption: one plain sentence "
    "under 20 words saying what the photo shows. keywords: 8 to 15 lowercase "
    "search terms of one or two words each, covering the main objects, the kind "
    "of place or scene, any activity, notable colours, and any brand names or "
    "legible text. Use British spelling. No sentences, no duplicates, and "
    "nothing that is not visible in the photo. Reply with only a json object "
    'shaped like {"caption": "...", "keywords": ["...", "..."]}'
)

# llama.cpp holds the model to this shape with a grammar, but describe still
# cuts the object out of whatever comes back rather than trusting it to be bare
# json, as qwen3.5 under ollama once wrapped it in a markdown fence
reply_schema = {
    "type": "object",
    "properties": {
        "caption": {"type": "string"},
        "keywords": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["caption", "keywords"],
}

verbose = False
ansi_orange = "38;5;208"
ansi_red = "38;5;196"


def color_text(text, color_code):
    return f"\033[{color_code}m{text}\033[0m"


def get_args(parser):
    parser.add_argument(
        "directory", type=str, nargs="?", help="The directory of images to tag"
    )

    parser.add_argument(
        "-m",
        "--model",
        type=str,
        default="qwen4",
        help="Model name the server answers to (default: qwen4)",
    )

    parser.add_argument(
        "--host",
        type=str,
        default="http://127.0.0.1:8080",
        help="Where llama-server is listening, and where qwen4 is started if "
        "nothing is (default: http://127.0.0.1:8080)",
    )

    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        # The server answers one photo at a time on this gpu, so a second job only
        # overlaps decoding and writing with the model, worth about a tenth.
        # Memory is the thing in short supply here, so one is the default
        default=1,
        help="How many photos to work on at once (default: 1)",
    )

    parser.add_argument(
        "-l",
        "--limit",
        type=int,
        help="Tag at most this many photos, newest first",
    )

    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Tag photos again even if they already have tags, replacing them",
    )

    parser.add_argument(
        "--fetch-places",
        action="store_true",
        help="Download the GeoNames place names that locations are looked up in",
    )

    parser.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="Also tag images in sub directories",
    )

    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Show the tags each photo would get without writing them",
    )

    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Output helpful information during script execution",
    )


def run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True)


def data_dir():
    return os.path.join(
        os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
        "tagp",
    )


def work_root():
    # Outside the synced folder, so syncthing never sees a half written image,
    # but on the same filesystem so the finished one is renamed into place
    root = os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
        "tagp",
    )
    os.makedirs(root, exist_ok=True)
    return root


def fetch_places():
    directory = data_dir()
    os.makedirs(directory, exist_ok=True)
    for name in geonames_files:
        print(f"downloading {name}")
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as handle:
            temp = handle.name
            try:
                with urllib.request.urlopen(geonames_url + name, timeout=120) as response:
                    shutil.copyfileobj(response, handle)
            except Exception:
                os.remove(temp)
                raise

        if name.endswith(".zip"):
            with zipfile.ZipFile(temp) as archive:
                archive.extract(name.replace(".zip", ".txt"), directory)
            os.remove(temp)
        else:
            os.replace(temp, os.path.join(directory, name))


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 12742 * math.asin(math.sqrt(a))


class Places:
    def __init__(self, directory):
        def rows(name):
            with open(os.path.join(directory, name), encoding="utf-8") as handle:
                for line in handle:
                    if not line.startswith("#"):
                        yield line.rstrip("\n").split("\t")

        self.countries = {row[0]: row[4] for row in rows("countryInfo.txt") if len(row) > 4}
        self.regions = {row[0]: row[1] for row in rows("admin1CodesASCII.txt") if len(row) > 1}

        # Bucketed by whole degree, so a lookup only measures the distance to
        # the towns in the photo's square and the eight around it
        self.grid = {}
        for row in rows("cities1000.txt"):
            lat, lon = float(row[4]), float(row[5])
            self.grid.setdefault((math.floor(lat), math.floor(lon)), []).append(
                (lat, lon, row[1], row[8], row[10])
            )

    def lookup(self, lat, lon):
        best = None
        for dlat in (-1, 0, 1):
            for dlon in (-1, 0, 1):
                cell = (math.floor(lat) + dlat, math.floor(lon) + dlon)
                for town in self.grid.get(cell, ()):
                    distance = distance_km(lat, lon, town[0], town[1])
                    if best is None or distance < best[0]:
                        best = (distance, town)

        if best is None or best[0] > region_km:
            return {}

        distance, (_, _, name, country_code, region_code) = best
        return {
            "city": name if distance <= place_km else None,
            "state": self.regions.get(f"{country_code}.{region_code}"),
            "country": self.countries.get(country_code),
            "country_code": country_code,
        }


def load_places():
    directory = data_dir()
    needed = [name.replace(".zip", ".txt") for name in geonames_files]
    if not all(os.path.isfile(os.path.join(directory, name)) for name in needed):
        return None
    return Places(directory)


def server(path, args, body=None):
    request = urllib.request.Request(
        args.host.rstrip("/") + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=300) as response:
        return json.load(response)


def die_with_parent():
    # Run in the child just before it becomes the launcher. The server ends up
    # in a scope of its own, outside this process's cgroup, so without this a
    # tagp that was killed would leave it behind holding the gpu
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


def memory_shortfall(log_path):
    # The launcher's memory check refused to start, and its log says what was
    # short: the indented lines under "not enough memory", such as
    # "RAM: needs 6.4 GiB, 3.1 GiB free". Put them in the error itself, so the
    # journal says why without opening the log
    try:
        with open(log_path) as log:
            lines = log.read().splitlines()
    except OSError:
        lines = []
    start = next((i for i, line in enumerate(lines) if "not enough memory" in line), None)
    details = []
    if start is not None:
        for line in lines[start + 1:]:
            if not line.startswith("  "):
                break
            line = line.strip()
            if not line.startswith("Close something"):  # advice meant for a terminal
                details.append(line)
    reason = "; ".join(details) or f"see {log_path}"
    return (f"not enough memory to start qwen4 ({reason}). Nothing was tagged; "
            "untagged images are picked up on the next run")


def start_server(args):
    if not os.access(launcher, os.X_OK):
        raise RuntimeError(f"there is no {launcher} to start qwen4 with")
    port = urllib.parse.urlsplit(args.host).port or 8080
    log_path = os.path.join(work_root(), "qwen4.log")
    print(f"Starting qwen4 for this run, its output goes to {log_path}")
    with open(log_path, "w") as log:
        process = subprocess.Popen(
            [launcher, *launcher_args, "--port", str(port)],
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            # A session of its own, so a ctrl+c meant for tagp only reaches
            # the server through stop_server
            start_new_session=True,
            preexec_fn=die_with_parent,
        )

    deadline = time.monotonic() + start_timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            if process.returncode == memory_check_failed:
                raise RuntimeError(memory_shortfall(log_path))
            raise RuntimeError(f"qwen4 exited while loading, see {log_path}")
        try:
            if server("/health", args).get("status") == "ok":
                return process
        except connection_errors + (ValueError,):
            # Refused until it is listening, then a 503 while the model loads
            pass
        time.sleep(2)

    stop_server(process)
    raise RuntimeError(f"qwen4 did not finish loading in {start_timeout} seconds")


def stop_server(process):
    # SIGINT to the whole group, just as ctrl+c would send it, so it reaches
    # llama.cpp, which shuts down cleanly on it, and not only the launcher,
    # which waits to drop the model from the page cache after it
    os.killpg(process.pid, signal.SIGINT)
    try:
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def connect(args):
    # Returns the server tagp started, to be stopped once the run is over, or
    # None when one was already running, which is left as it was found
    try:
        server("/props", args)
        started = None
    except connection_errors:
        started = start_server(args)

    try:
        props = server("/props", args)
        if not props.get("modalities", {}).get("vision"):
            raise RuntimeError(
                f"the server at {args.host} cannot see images. Restart it with "
                "qwen4 --vision, or stop it and tagp will start its own")
        models = [model["id"] for model in server("/v1/models", args)["data"]]
        if args.model not in models:
            raise RuntimeError(f"the server at {args.host} has no model called '{args.model}'")
    except BaseException:
        if started is not None:
            stop_server(started)
        raise
    return started


def validate_args(args):
    if args.directory is None:
        if args.fetch_places:
            return
        print(color_text("Error: no directory given", ansi_red))
        exit(1)

    if not os.path.isdir(args.directory):
        print(color_text(f"Error: '{args.directory}' is not a directory", ansi_red))
        exit(1)

    for dependency in ("exiftool", "ffmpeg"):
        if shutil.which(dependency) is None:
            print(color_text(f"Error: {dependency} is not installed", ansi_red))
            exit(1)


def find_images(directory, recursive):
    images = []
    for root, dirs, files in os.walk(directory):
        dirs.sort()
        images += [
            os.path.join(root, file)
            for file in sorted(files)
            if file.lower().endswith(image_exts)
        ]
        if not recursive:
            break
    return images


def read_tags(paths):
    # A few hundred files to each exiftool rather than one exiftool per file,
    # which over the whole library is a minute against an hour
    tags = {}
    for start in range(0, len(paths), 500):
        result = run(
            ["exiftool", "-j", "-n", "-G1", "-fast", "-q", "-q",
             "-XMP-dc:Subject", "-Composite:GPSLatitude", "-Composite:GPSLongitude",
             "-File:FileTypeExtension"]
            + paths[start : start + 500]
        )
        if result.stdout.strip():
            tags.update((entry["SourceFile"], entry) for entry in json.loads(result.stdout))
    return tags


def preview(path, target):
    # The model sees a 1024 pixel copy. That is plenty to read a label, and a
    # full size frame would only cost it time. One decoder thread halves the
    # memory a photosphere takes to decode and is no slower on a single frame
    result = run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", "-i", path,
         "-frames:v", "1",
         "-vf", "scale=1024:1024:force_original_aspect_ratio=decrease:force_divisible_by=2",
         "-q:v", "4", target]
    )
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        raise RuntimeError(lines[0] if lines else "ffmpeg failed")


def describe(image, args):
    with open(image, "rb") as handle:
        picture = base64.b64encode(handle.read()).decode()

    reply = server(
        "/v1/chat/completions",
        args,
        {
            "model": args.model,
            "temperature": 0.2,
            # Thinking first costs several seconds a photo and adds nothing
            # to a list of what is in it. Asked for here as well as by the
            # launcher, for a server started by hand with thinking on. Both
            # switches, as qwen4's template refuses reasoning_effort off on a
            # server that has enable_thinking on, and the request's
            # enable_thinking overrides the server's
            "chat_template_kwargs": {"enable_thinking": False, "reasoning_effort": "off"},
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "photo", "schema": reply_schema},
            },
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{picture}"}},
                    {"type": "text", "text": prompt},
                ],
            }],
        },
    )
    text = reply["choices"][0]["message"]["content"]
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise ValueError(f"the model did not answer in json: {text[:80]!r}")
    content = json.loads(text[start : end + 1])
    keywords = content["keywords"]
    if isinstance(keywords, str):
        keywords = keywords.split(",")
    return " ".join(str(content["caption"]).split()), list(keywords)


class ServerDown(Exception):
    pass


def describe_with_retries(image, args):
    waits = list(retry_waits)
    asked_again = False
    while True:
        try:
            return describe(image, args)
        except connection_errors as e:
            gone = args.started is not None and args.started.poll() is not None
            if gone or not waits:
                raise ServerDown(e)
            time.sleep(waits.pop(0))
        except (ValueError, KeyError, TypeError):
            # Usually a quote the model forgot to escape. Asking again gets a
            # different answer, but a photo that trips it twice is left be
            if asked_again:
                raise
            asked_again = True


def clean_keywords(keywords):
    cleaned = []
    for keyword in keywords:
        keyword = " ".join(str(keyword).replace(",", " ").lower().split())
        # Anything longer is a phrase the model slipped in, which nobody would
        # type into a search box
        if keyword and len(keyword) <= 30 and len(keyword.split()) <= 3 and keyword not in cleaned:
            cleaned.append(keyword)
    return cleaned[:max_keywords]


def ascii_text(text):
    # Exif strings are ascii, and android's exif reader drops what is not
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()


def tag_args(caption, subjects, location):
    description = ascii_text(f"{caption} ({', '.join(subjects)})")
    args = [f"-XMP-dc:Subject={subject}" for subject in subjects]
    args += [
        f"-XMP-dc:Description={caption}",
        # Android copies this into the media store's description column, the
        # one place in it any gallery could search the tags from
        f"-EXIF:ImageDescription={description}",
    ]
    for tag, key in (
        ("XMP-photoshop:City", "city"),
        ("XMP-photoshop:State", "state"),
        ("XMP-photoshop:Country", "country"),
        ("XMP-iptcCore:CountryCode", "country_code"),
    ):
        if location.get(key):
            args.append(f"-{tag}={location[key]}")
    return args


def write_tags(path, caption, subjects, location, real_ext, work_dir):
    # Exiftool will not write to a file whose extension says something other
    # than what is inside it, like the jpegs some phones save as .heic, so the
    # copy is named for what it really is and renamed back on the way in
    stem, ext = os.path.splitext(os.path.basename(path))
    work = os.path.join(work_dir, f"{stem}.{real_ext or ext.lstrip('.')}")
    shutil.copy2(path, work)
    result = run(
        ["exiftool", "-overwrite_original",
         # Only applies if the file has no exif yet. Little-endian exif is what
         # had android reading the size of these photos backwards
         "-ExifByteOrder=MM"]
        + tag_args(caption, subjects, location)
        + [work]
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "exiftool failed")

    before = os.stat(path)
    # A rename when the work directory shares the library's filesystem
    shutil.move(work, path)

    # The media scanner and aves only re-read a file whose modify date has
    # moved. A photo with no DateTimeOriginal is dated by its modify date
    # though, so stamping it with the time of tagging would move it to today.
    # One second on is enough to be read again and nowhere near enough to
    # change where it sorts
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))


def tag(path, tags, places, args):
    location = {}
    lat, lon = tags.get("Composite:GPSLatitude"), tags.get("Composite:GPSLongitude")
    # Some phones write 0,0 when they never got a fix
    if places is not None and isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
        location = places.lookup(lat, lon)

    with tempfile.TemporaryDirectory(dir=work_root()) as work_dir:
        image = os.path.join(work_dir, "preview.jpg")
        preview(path, image)
        caption, keywords = describe_with_retries(image, args)

        subjects = clean_keywords(keywords)
        for key in ("city", "state", "country"):
            if location.get(key) and location[key] not in subjects:
                subjects.append(location[key])

        if not subjects:
            raise RuntimeError("the model gave no keywords")

        if not args.dry_run:
            real_ext = str(tags.get("File:FileTypeExtension") or "").lower()
            write_tags(path, caption, subjects, location, real_ext, work_dir)

    return caption, subjects


def main():
    parser = argparse.ArgumentParser(
        description=f"{os.path.basename(__file__)} tags every untagged photo in a "
        "directory with what a local vision model sees in it and where it was "
        "taken, as xmp keywords and an exif description, so galleries can search "
        "for them"
    )

    get_args(parser)
    args, unknown_args = parser.parse_known_args()

    global verbose
    verbose = args.verbose
    if verbose:
        if unknown_args != []:
            print(color_text(f"Warning: Unknown args: {unknown_args}", ansi_orange))
        print(", ".join(f"{key}: {value}" for key, value in args.__dict__.items()))

    if args.fetch_places:
        fetch_places()
        if args.directory is None:
            return

    validate_args(args)

    # The timer and a backlog run by hand would otherwise tag the same photos
    # twice over, on the one gpu
    lock = open(os.path.join(work_root(), "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another tagp is already running")
        return

    places = load_places()
    if places is None:
        print(color_text(
            "Warning: no place names to look locations up in, run with "
            "--fetch-places to get them. Tagging without locations", ansi_orange))

    images = find_images(args.directory, args.recursive)
    # An empty file has nothing to tag and would fail every night, failing the
    # whole service with it, so it is named once a run and otherwise left alone
    empty = [image for image in images if os.path.getsize(image) == 0]
    for image in empty:
        print(color_text(f"Warning: skipping {os.path.basename(image)}, the file is empty", ansi_orange))
    images = [image for image in images if image not in empty]
    tags = read_tags(images)
    todo = [
        image for image in images
        if args.force or "XMP-dc:Subject" not in tags.get(image, {})
    ]
    # Newest first, so a long backlog makes recent photos searchable soonest
    todo.sort(key=os.path.getmtime, reverse=True)
    if args.limit is not None:
        todo = todo[: args.limit]

    if not todo:
        print(f"No untagged images in '{args.directory}'")
        return
    print(f"Tagging {len(todo)} of {len(images)} images")

    # Only now, so a run with nothing to tag never loads the model at all
    try:
        args.started = connect(args)
    except Exception as e:
        print(color_text(f"Error: {e}", ansi_red))
        exit(1)

    # Once the server is gone for good there is no point failing every photo
    # left one after another, so the rest are skipped and wait for the next run
    stop = threading.Event()

    def attempt(image):
        if stop.is_set():
            return image, None, None
        try:
            return image, tag(image, tags.get(image, {}), places, args), None
        except ServerDown as e:
            stop.set()
            return image, None, e
        except Exception as e:
            return image, None, e

    tagged = 0
    skipped = 0
    try:
        with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
            for image, result, error in pool.map(attempt, todo):
                name = os.path.basename(image)
                if isinstance(error, ServerDown):
                    print(color_text(f"Error: qwen4 stopped answering ({error})", ansi_red))
                elif error is not None:
                    print(color_text(f"Warning: {name} failed ({error})", ansi_orange))
                elif result is None:
                    skipped += 1
                else:
                    tagged += 1
                    caption, subjects = result
                    print(f"{name}: {', '.join(subjects)}")
                    if verbose:
                        print(f"  {caption}")
    finally:
        if args.started is not None:
            print("Stopping qwen4")
            stop_server(args.started)

    print(f"Tagged {tagged}/{len(todo)} images")
    if skipped:
        print(color_text(f"Stopped early, {skipped} left for the next run", ansi_orange))
    if tagged != len(todo):
        exit(1)


if __name__ == "__main__":
    main()
