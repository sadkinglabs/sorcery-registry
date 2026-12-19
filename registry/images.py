"""Card images: discovery, download, renditions, upload, verification.

    python -m registry.images list   [--out review/image-listing.json]
    python -m registry.images fetch  [--listing ...] [--limit N] [--work work/images]
                                     [--source-dir /path/to/unzipped/folder]
    python -m registry.images upload [--work work/images] [--bucket ...]
    python -m registry.images verify [--work work/images]

The official API guidance is "host images yourself; download released
card images from the public image folder" - a Google Drive folder whose
files are named by API slug (004-witch-b-s.png; a "-r" suffix is the
reverse of a double-faced card). Everything the registry knows about
images lives in data/images.json, committed like data/overrides.json:
per printing and face, which Drive file (id, MD5, dimensions) the image
came from and the art-version key it was published under. The export
derives image_urls and image_status from that file; the database is not
involved.

list    lists the folder (a plain API key can only read what is public;
        GDRIVE_API_KEY), maps every file to a printing and face through
        every slug ever issued plus data/image-decisions.json, and writes
        a document with the raw listing, the mapping and a summary.
fetch   downloads what changed (a new file, a new MD5, a new recipe),
        sequentially and identified, renders the renditions and records
        the source in data/images.json after each file.
upload  copies the rendered objects into the bucket's images/ prefix.
        Names are content-addressed, so an existing object is never
        overwritten.
verify  every object named in data/images.json answers HEAD 200 through
        the CDN with the size that was rendered.

Renditions follow Scryfall's vocabulary and sizes: small 146x204,
normal 488x680, large 672x936 (WebP, aspect preserved, so a rendition
may be a pixel narrower than nominal), plus the untouched original. The
publisher's files come in two resolutions - 380x531 for the early sets,
744x1039 for the later ones - and the owner's decision is to upscale the
low one so every card has the same renditions, and to say so:
image_status "lowres" when the large rendition needed upscaling.

The art-version key is sha256(original bytes || recipe)[:12]: it changes
when the art changes or the encoding recipe changes, so the bytes at a
published name never change. The API key never appears in output.
"""

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path

from . import IMAGE_BASE, SCHEMA_VERSION, SITE_BASE

DRIVE_FOLDER = "17IrJkRGmIU9fDSTU2JQEU9JlFzb5liLJ"
DRIVE_FILES = "https://www.googleapis.com/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
LIST_FIELDS = ("nextPageToken,files(id,name,mimeType,md5Checksum,size,modifiedTime,"
               "imageMediaMetadata(width,height))")
USER_AGENT = f"sorcery-registry-images/schema{SCHEMA_VERSION} (+{SITE_BASE})"
LISTING_PATH = Path("review") / "image-listing.json"
DECISIONS_PATH = Path("data") / "image-decisions.json"
IMAGES_PATH = Path("data") / "images.json"
WORK_PATH = Path("work") / "images"

# The recipe: everything that determines the rendered bytes. Bump it when
# any of this changes, and every image gets a new key (a new address).
RENDITION_RECIPE = 1
RENDITIONS = (("small", 146, 204), ("normal", 488, 680), ("large", 672, 936))
WEBP_QUALITY = 85
# A source narrower than the large rendition had to be upscaled for it.
LOWRES_BELOW_WIDTH = 672
BACK_SUFFIX = "-r"


# --------------------------------------------------------------------------
# Drive (standard library only; the fetcher is injectable for tests)
# --------------------------------------------------------------------------

def _redact(url):
    return re.sub(r"([?&]key=)[^&]+", r"\1REDACTED", url)


def _get_json(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                   "Accept": "application/json",
                                                   **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        body = error.read()[:300].decode("utf-8", "replace")
        raise RuntimeError(f"Drive API {error.code} for {_redact(url)}: {body}") from None


class DriveError(RuntimeError):
    """An HTTP failure from Drive, with the reason Google gives (e.g.
    userRateLimitExceeded, downloadQuotaExceeded) when the body is JSON.
    Google's HTML "Sorry..." page - shown when it decides an address is
    sending automated traffic - is reported as reason "blocked"."""

    def __init__(self, code, url, body=b""):
        self.code = code
        self.reason = None
        text = body[:600].decode("utf-8", "replace")
        try:
            errors = json.loads(text).get("error", {}).get("errors", [])
            self.reason = errors[0].get("reason") if errors else None
        except (ValueError, AttributeError):
            if "<html" in text.lower() and code in (403, 429):
                self.reason = "blocked"
        detail = "" if self.reason == "blocked" else f": {text[:200]!r}"
        super().__init__(f"Drive API {code} ({self.reason or 'no reason given'}) for "
                         f"{_redact(url)}{detail}")


# Google throttles anonymous downloads; these come back on a good day
# after a pause. Anything else is a real answer.
RETRIABLE_REASONS = {"userRateLimitExceeded", "rateLimitExceeded", "quotaExceeded",
                     "backendError", "internalError"}
# The block page lasts longer than a throttle: one long wait, then give
# the file up so the run can decide to stop (see fetch_many).
BLOCK_WAIT_SECONDS = 90
# After this many files in a row refused, the address is blocked for the
# day: stop fetching and let the run publish what it has.
MAX_CONSECUTIVE_FAILURES = 5


def _get_bytes(url, headers=None):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise DriveError(error.code, url, error.read() or b"") from None


def retriable(error):
    if isinstance(error, DriveError):
        return error.code == 429 or error.code >= 500 or (
            error.code == 403 and error.reason in RETRIABLE_REASONS)
    return isinstance(error, (urllib.error.URLError, TimeoutError, ConnectionError))


def get_with_retry(url, get_bytes=_get_bytes, attempts=6, sleep=time.sleep, log=print):
    """Fetch, backing off 2, 4, 8, 16, 32 seconds on throttling and
    transient failures; one long wait on Google's block page; anything
    else is raised at once."""
    for attempt in range(1, attempts + 1):
        try:
            return get_bytes(url)
        except Exception as error:
            if isinstance(error, DriveError) and error.reason == "blocked":
                if attempt > 1:
                    raise
                log(f"  blocked by Google; waiting {BLOCK_WAIT_SECONDS}s once: {error}", flush=True)
                sleep(BLOCK_WAIT_SECONDS)
                continue
            if not retriable(error) or attempt == attempts:
                raise
            delay = 2 ** attempt
            log(f"  retry {attempt}/{attempts - 1} in {delay}s: {error}", flush=True)
            sleep(delay)


DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.readonly"


def service_account_credentials(raw_json):
    """Credentials for a service account from its JSON key (the text of
    the file Google Cloud hands out). google-auth is imported here, not
    at module level: it is only needed when a service account is used."""
    from google.oauth2 import service_account
    return service_account.Credentials.from_service_account_info(
        json.loads(raw_json), scopes=[DRIVE_SCOPE])


def bearer_token(credentials, request_factory=None):
    """The current access token, refreshed when missing or about to
    expire (google-auth treats a token as expired a few minutes early)."""
    if not credentials.valid:
        if request_factory is None:
            import google.auth.transport.requests
            request_factory = google.auth.transport.requests.Request
        credentials.refresh(request_factory())
    return credentials.token


class DriveAuth:
    """How this client identifies itself to Drive.

    A service account (a robot identity in the owner's Google Cloud
    project; secret GDRIVE_SERVICE_ACCOUNT holds its JSON key) signs
    every request with a bearer token, so downloads are counted against
    the project's quota instead of Google's abuse filter for anonymous
    traffic from cloud addresses - the filter that blocks a GitHub runner
    after roughly 1,600 files. A plain API key (GDRIVE_API_KEY) is the
    anonymous fallback. Either identity can only read what is already
    public; nothing about the publisher's folder changes."""

    def __init__(self, api_key=None, credentials=None):
        if not api_key and credentials is None:
            raise ValueError("neither GDRIVE_SERVICE_ACCOUNT nor GDRIVE_API_KEY is set")
        self.api_key = api_key
        self.credentials = credentials

    @classmethod
    def from_env(cls, environ=os.environ):
        raw = environ.get("GDRIVE_SERVICE_ACCOUNT")
        return cls(api_key=environ.get("GDRIVE_API_KEY"),
                   credentials=service_account_credentials(raw) if raw else None)

    @property
    def authenticated(self):
        return self.credentials is not None

    def describe(self):
        return "service account (bearer token)" if self.authenticated else "API key (anonymous)"

    def params(self):
        """Query parameters that identify the client: the key, when anonymous."""
        return {} if self.authenticated else {"key": self.api_key}

    def headers(self):
        """Request headers that identify the client: the bearer token, when signed."""
        return {"Authorization": f"Bearer {bearer_token(self.credentials)}"} if self.authenticated else {}

    def download_url(self, file_id):
        url = f"{DRIVE_FILES}/{urllib.parse.quote(file_id)}?alt=media"
        return url if self.authenticated else f"{url}&key={urllib.parse.quote(self.api_key)}"

    def fetch(self, get_bytes):
        """`get_bytes` with this identity attached: the anonymous fetcher is
        returned as is (its key is in the URL), the signed one is wrapped so
        every call carries a fresh bearer token."""
        if not self.authenticated:
            return get_bytes
        return lambda url: get_bytes(url, headers=self.headers())


def _auth(api_key_or_auth):
    """The older entry points took an API key; accept either."""
    if isinstance(api_key_or_auth, DriveAuth):
        return api_key_or_auth
    return DriveAuth(api_key=api_key_or_auth)


def download_url(file_id, api_key):
    return _auth(api_key).download_url(file_id)


def list_folder(folder_id, api_key, get=_get_json, pause=0.2):
    """Every file under the folder, subfolders included, each with the
    folder path it sits in (relative to the root). Sequential, paged.
    `api_key` is a key or a DriveAuth."""
    auth = _auth(api_key)
    files = []
    pending = [(folder_id, "")]
    while pending:
        current, path = pending.pop(0)
        token = None
        while True:
            params = {
                "q": f"'{current}' in parents and trashed = false",
                "fields": LIST_FIELDS,
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                **auth.params(),
            }
            if token:
                params["pageToken"] = token
            url = f"{DRIVE_FILES}?{urllib.parse.urlencode(params)}"
            page = get(url, headers=auth.headers()) if auth.authenticated else get(url)
            for entry in page.get("files", []):
                if entry.get("mimeType") == FOLDER_MIME:
                    pending.append((entry["id"], f"{path}{entry['name']}/"))
                    continue
                meta = entry.get("imageMediaMetadata") or {}
                files.append({
                    "id": entry["id"],
                    "name": entry["name"],
                    "path": path,
                    "mime_type": entry.get("mimeType"),
                    "size": int(entry["size"]) if entry.get("size") is not None else None,
                    "md5": entry.get("md5Checksum"),
                    "modified": entry.get("modifiedTime"),
                    "width": meta.get("width"),
                    "height": meta.get("height"),
                })
            token = page.get("nextPageToken")
            if not token:
                break
            time.sleep(pause)
    files.sort(key=lambda f: (f["path"], f["name"]))
    return files


# --------------------------------------------------------------------------
# Mapping and summary (pure)
# --------------------------------------------------------------------------

def slug_owners(export):
    """slug -> printing_id for every slug that has ever existed, plus
    which slug is current for each printing."""
    owners = {}
    for row in export["slug_history"]:
        owners[row["slug"]] = row["printing_id"]
    current = {}
    for printing in export["printings"]:
        owners.setdefault(printing["slug"], printing["printing_id"])
        current[printing["printing_id"]] = printing["slug"]
    return owners, current


def file_key(name):
    """The part of a filename that should be a slug: the stem, lower-cased.
    Everything else about the naming is a finding, not an assumption."""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return stem.strip().lower()


def load_decisions(path=DECISIONS_PATH):
    path = Path(path)
    if not path.exists():
        return {"assign": {}, "ignore": {}, "share": {}, "replace": {}}
    doc = json.loads(path.read_text(encoding="utf-8"))
    for name, entry in doc.get("assign", {}).items():
        if entry.get("face") not in ("front", "back") or not entry.get("printing_id") \
                or not entry.get("reason"):
            raise ValueError(f"image decision for {name!r} needs printing_id, face and reason")
    for printing_id, entry in doc.get("share", {}).items():
        if entry.get("face") not in ("front", "back") or not entry.get("file") \
                or not entry.get("reason"):
            raise ValueError(f"image share for {printing_id!r} needs file, face and reason")
    for printing_id, entry in doc.get("replace", {}).items():
        md5s = entry.get("publisher_md5")
        if not isinstance(md5s, dict) or not md5s or set(md5s) - {"front", "back"} \
                or not all(isinstance(v, str) and v for v in md5s.values()) or not entry.get("reason"):
            raise ValueError(f"image replacement for {printing_id!r} needs publisher_md5 (the MD5 of "
                             f"the publisher's file it replaces, per face: front, back) and a reason")
    return {"assign": doc.get("assign", {}), "ignore": doc.get("ignore", {}),
            "share": doc.get("share", {}), "replace": doc.get("replace", {})}


def replaced_faces(decisions):
    """{(printing id, face)} whose image is the owner's art by decision
    (data/image-decisions.json, "replace"), in place of the publisher's."""
    return {(printing_id, face) for printing_id, entry in (decisions or {}).get("replace", {}).items()
            for face in entry["publisher_md5"]}


def map_listing(files, export, decisions=None):
    """Attach a printing and a face to every file the rules can place:
    a stem that is a slug the registry has ever issued is that printing's
    front; the same stem with "-r" is its back, when the printing has one;
    data/image-decisions.json assigns or ignores the rest by hand. What is
    left is reported, never guessed at.

    A share (data/image-decisions.json, keyed by the printing that
    receives) gives a printing the publisher has no file for the file of
    another printing with the same art: the file keeps its own printing
    and is mapped a second time. A share yields the moment the publisher
    serves a file of the printing's own, and one that cannot be applied
    (no such printing, no such file) is reported, never dropped quietly.

    A replacement (data/image-decisions.json, "replace", keyed by the
    printing) says the image of an official printing's face is the owner's
    art in art/, because the publisher's file does not show the card as it
    was printed. The publisher's file for that face is then left where it
    is: listed under "replaced", never fetched, so a sync cannot put it
    back. The decision records the MD5 of the file it replaces; when the
    folder serves different bytes, the listing says so, because the
    publisher may have corrected the image and the replacement may be due
    for removal."""
    decisions = {"assign": {}, "ignore": {}, "share": {}, "replace": {}, **(decisions or {})}
    replacing = replaced_faces(decisions)
    owners, current = slug_owners(export)
    has_back = {p["printing_id"]: p.get("back") is not None for p in export["printings"]}
    mapped, unmapped, ignored, replaced = [], [], [], []
    claims = {}
    for entry in files:
        record = dict(entry)
        name = entry["name"]
        if name in decisions["ignore"]:
            record["reason"] = decisions["ignore"][name]
            ignored.append(record)
            continue
        key = file_key(name)
        face = "front"
        if name in decisions["assign"]:
            decision = decisions["assign"][name]
            printing_id, face = decision["printing_id"], decision["face"]
            record["decided"] = decision["reason"]
            slug = current.get(printing_id)
        else:
            printing_id = owners.get(key)
            slug = key
            if printing_id is None and key.endswith(BACK_SUFFIX):
                front_key = key[:-len(BACK_SUFFIX)]
                if owners.get(front_key) is not None and has_back.get(owners[front_key]):
                    printing_id, face, slug = owners[front_key], "back", front_key
        if printing_id is None:
            unmapped.append(record)
            continue
        record["printing_id"] = printing_id
        record["face"] = face
        record["slug"] = slug
        record["slug_is_current"] = current.get(printing_id) == slug
        if (printing_id, face) in replacing:
            decision = decisions["replace"][printing_id]
            record["decided"] = decision["reason"]
            record["changed"] = entry.get("md5") != decision["publisher_md5"][face]
            replaced.append(record)
            claims.setdefault((printing_id, face), []).append(name)
            continue
        mapped.append(record)
        claims.setdefault((printing_id, face), []).append(name)
    by_name = {entry["name"]: entry for entry in files}
    shares_superseded, shares_unapplied = [], []
    for printing_id, share in sorted(decisions["share"].items()):
        name, face = share["file"], share["face"]
        if printing_id not in current:
            shares_unapplied.append({"printing_id": printing_id, "file": name,
                                     "why": "no such printing"})
        elif (printing_id, face) in claims:
            shares_superseded.append({"printing_id": printing_id, "file": name,
                                      "own_file": claims[(printing_id, face)][0]})
        elif name not in by_name or name in decisions["ignore"]:
            shares_unapplied.append({"printing_id": printing_id, "file": name,
                                     "why": "the file is not in the folder, or is ignored"})
        else:
            record = dict(by_name[name])
            record.update({"printing_id": printing_id, "face": face,
                           "slug": current[printing_id], "slug_is_current": True,
                           "decided": share["reason"], "shared": True})
            mapped.append(record)
            claims[(printing_id, face)] = [name]
    duplicates = {f"{pid}/{face}": names for (pid, face), names in sorted(claims.items())
                  if len(names) > 1}
    covered = {pid for pid, face in claims if face == "front"}
    missing = sorted(pid for pid in current if pid not in covered)
    backs_missing = sorted(pid for pid, back in has_back.items()
                           if back and (pid, "back") not in claims)
    return {"mapped": mapped, "unmapped": unmapped, "ignored": ignored, "replaced": replaced,
            "duplicates": duplicates, "printings_without_file": missing,
            "backs_without_file": backs_missing,
            "shares_superseded": shares_superseded, "shares_unapplied": shares_unapplied}


def summarize(files, mapping):
    ext = Counter((f["name"].rsplit(".", 1)[-1].lower() if "." in f["name"] else "")
                  for f in files)
    dims = Counter(f"{f['width']}x{f['height']}" for f in files
                   if f.get("width") and f.get("height"))
    folders = Counter(f["path"] or "/" for f in files)
    sizes = [f["size"] for f in files if f.get("size") is not None]
    return {
        "files": len(files),
        "folders": dict(sorted(folders.items())),
        "extensions": dict(ext.most_common()),
        "mime_types": dict(Counter(f["mime_type"] for f in files).most_common()),
        "dimensions": dict(dims.most_common(12)),
        "bytes_total": sum(sizes),
        "bytes_largest": max(sizes) if sizes else 0,
        "mapped": len(mapping["mapped"]),
        "mapped_to_superseded_slug": sum(1 for m in mapping["mapped"] if not m["slug_is_current"]),
        "unmapped": len(mapping["unmapped"]),
        "faces_claimed_twice": len(mapping["duplicates"]),
        "printings_without_file": len(mapping["printings_without_file"]),
        "backs_without_file": len(mapping.get("backs_without_file", [])),
        "ignored": len(mapping.get("ignored", [])),
        "shared": sum(1 for m in mapping["mapped"] if m.get("shared")),
        "replaced": len(mapping.get("replaced", [])),
        "replaced_changed": [f"{r['printing_id']} {r['face']} ({r['name']})"
                             for r in mapping.get("replaced", []) if r.get("changed")],
        "shares_superseded": [f"{s['printing_id']} (the folder now has {s['own_file']})"
                              for s in mapping.get("shares_superseded", [])],
        "shares_unapplied": [f"{s['printing_id']} <- {s['file']}: {s['why']}"
                             for s in mapping.get("shares_unapplied", [])],
        "unmapped_examples": [f["path"] + f["name"] for f in mapping["unmapped"][:25]],
    }


def listing_warnings(summary):
    """What a maintainer must look at after a listing: the folder holds
    files the naming rule cannot place, or names two files for one face,
    or the publisher's naming has drifted so far that mapped files are
    reached through superseded slugs. Each is a GitHub annotation, so the
    weekly run shows it on the run page without anyone opening a log."""
    warnings = []
    if summary["unmapped"]:
        warnings.append(f"{summary['unmapped']} file(s) in the folder map to no printing; "
                        f"decide them in data/image-decisions.json (assign or ignore, with a reason)")
    if summary["faces_claimed_twice"]:
        warnings.append(f"{summary['faces_claimed_twice']} face(s) are claimed by two files; "
                        f"decide which one in data/image-decisions.json")
    if summary.get("shares_superseded"):
        warnings.append("the folder now has a file of its own for a printing that shares another's "
                        "image; remove the share from data/image-decisions.json: "
                        + ", ".join(summary["shares_superseded"]))
    if summary.get("shares_unapplied"):
        warnings.append("an image share in data/image-decisions.json cannot be applied: "
                        + "; ".join(summary["shares_unapplied"]))
    if summary.get("replaced_changed"):
        warnings.append("the publisher's file changed for a face whose image is replaced by the "
                        "owner's art; look at it, and if it now shows the printed card, remove the "
                        "replacement from data/image-decisions.json and the file from art/: "
                        + ", ".join(summary["replaced_changed"]))
    if summary["mapped_to_superseded_slug"]:
        warnings.append(f"{summary['mapped_to_superseded_slug']} file(s) are named by a slug the "
                        f"API no longer uses; the folder lags the API (harmless, resolved through slug_history)")
    return warnings


def render_summary(summary):
    lines = [f"files: {summary['files']} in {len(summary['folders'])} folder(s), "
             f"{summary['bytes_total'] / 1e6:.0f} MB total, largest {summary['bytes_largest'] / 1e6:.1f} MB"]
    for name, count in summary["folders"].items():
        lines.append(f"  folder {name!r}: {count}")
    lines.append("extensions: " + ", ".join(f"{k or '(none)'}={v}" for k, v in summary["extensions"].items()))
    lines.append("dimensions: " + ", ".join(f"{k}={v}" for k, v in summary["dimensions"].items()))
    lines.append(f"mapped to a printing: {summary['mapped']} "
                 f"({summary['mapped_to_superseded_slug']} via a superseded slug); "
                 f"unmapped: {summary['unmapped']}; ignored by decision: {summary['ignored']}; "
                 f"replaced by the owner's art: {summary.get('replaced', 0)}; "
                 f"faces claimed twice: {summary['faces_claimed_twice']}; printings without "
                 f"a file: {summary['printings_without_file']}; back faces without a file: "
                 f"{summary['backs_without_file']}")
    for example in summary["unmapped_examples"]:
        lines.append(f"  unmapped: {example}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Renditions and the art-version key (pure)
# --------------------------------------------------------------------------

def art_key(original_bytes, recipe=RENDITION_RECIPE):
    """First 12 hex of sha256(original || recipe). New art or a new recipe
    is a new key, so the bytes behind a published name never change."""
    digest = hashlib.sha256()
    digest.update(original_bytes)
    digest.update(f"\nrecipe={recipe}\n".encode())
    return digest.hexdigest()[:12]


def render(original_bytes):
    """The renditions of one original: {name: (bytes, width, height)} plus
    the source's own size. Aspect preserved: the image is scaled to fit the
    nominal box (Lanczos), never distorted, upscaled when the source is
    smaller - the owner's decision, flagged through `lowres`."""
    from PIL import Image
    with Image.open(io.BytesIO(original_bytes)) as image:
        image.load()
        source = image.convert("RGBA") if image.mode not in ("RGB", "RGBA") else image.copy()
    width, height = source.size
    out = {}
    for name, box_w, box_h in RENDITIONS:
        scale = min(box_w / width, box_h / height)
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        resized = source.resize(size, Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        resized.save(buffer, format="WEBP", quality=WEBP_QUALITY, method=6)
        out[name] = (buffer.getvalue(), size[0], size[1])
    return out, (width, height)


def is_lowres(width):
    return width < LOWRES_BELOW_WIDTH


def object_name(printing_id, key, face, rendition, ext):
    back = ".back" if face == "back" else ""
    return f"{printing_id}.{key}{back}.{rendition}.{ext}"


def original_extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else "png"


# --------------------------------------------------------------------------
# data/images.json: what the registry holds
# --------------------------------------------------------------------------

def load_images(path=IMAGES_PATH):
    path = Path(path)
    if not path.exists():
        return {"recipe": RENDITION_RECIPE, "printings": {}}
    return json.loads(path.read_text(encoding="utf-8"))


def save_images(state, path=IMAGES_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = {"recipe": state["recipe"],
               "printings": {pid: {face: state["printings"][pid][face]
                                   for face in ("front", "back") if face in state["printings"][pid]}
                             for pid in sorted(state["printings"])}}
    path.write_text(json.dumps(ordered, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8", newline="\n")


def plan_fetch(mapping, state):
    """The mapped files whose image the registry does not hold yet: never
    fetched, a different MD5 upstream, or rendered under an older recipe."""
    todo = []
    for entry in mapping["mapped"]:
        held = state["printings"].get(entry["printing_id"], {}).get(entry["face"])
        if held and held.get("md5") == entry.get("md5") and held.get("recipe") == state.get("recipe"):
            continue
        todo.append(entry)
    return todo


def image_objects(state):
    """Every object name data/images.json implies, with the size rendered."""
    objects = []
    for pid, faces in state["printings"].items():
        for face, held in faces.items():
            for rendition, size in held["objects"].items():
                ext = held["original_ext"] if rendition == "original" else "webp"
                objects.append((object_name(pid, held["key"], face, rendition, ext), size))
    return objects


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def _need_key():
    try:
        auth = DriveAuth.from_env()
    except ValueError as error:
        print(f"::error::{error}")
        sys.exit(1)
    print(f"Drive identity: {auth.describe()}", flush=True)
    return auth


def cmd_list(args):
    api_key = _need_key()
    export = json.loads(Path(args.export).read_text(encoding="utf-8"))
    files = list_folder(args.folder, api_key)
    mapping = map_listing(files, export, load_decisions(args.decisions))
    summary = summarize(files, mapping)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"folder": args.folder, "summary": summary,
                               "mapping": mapping, "files": files},
                              indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8", newline="\n")
    print(render_summary(summary))
    for warning in listing_warnings(summary):
        print(f"::warning::{warning}", flush=True)
    step_summary("### Folder listing\n\n```\n" + render_summary(summary) + "\n```\n")
    print(f"wrote {out}")
    return 0


def local_source(source_dir):
    """A get_bytes for a folder downloaded whole from Drive (the web UI's
    zip): files are found by name, anywhere under the directory."""
    index = {}
    for path in Path(source_dir).rglob("*"):
        if path.is_file():
            index.setdefault(path.name, path)

    def read(name):
        path = index.get(name)
        if path is None:
            raise FileNotFoundError(f"{name} is not under {source_dir}")
        return path.read_bytes()
    return read


def fetch_one(entry, api_key, work, state, get_bytes=_get_bytes, today=None, sleep=time.sleep,
              log=print, local=None):
    """Download one mapped file (or read it from a local copy of the
    folder), render it, write the objects under `work` and record the
    source in `state` (not yet saved)."""
    if local is not None:
        original = local(entry["name"])
    else:
        auth = _auth(api_key)
        original = get_with_retry(auth.download_url(entry["id"]), auth.fetch(get_bytes),
                                  sleep=sleep, log=log)
    md5 = hashlib.md5(original).hexdigest()
    if entry.get("md5") and md5 != entry["md5"]:
        raise RuntimeError(f"{entry['name']}: downloaded MD5 {md5} differs from the listing's "
                           f"{entry['md5']}; the folder changed under us, list again")
    key = art_key(original, state["recipe"])
    renditions, (width, height) = render(original)
    ext = original_extension(entry["name"])
    pid, face = entry["printing_id"], entry["face"]
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    objects = {}
    (work / object_name(pid, key, face, "original", ext)).write_bytes(original)
    objects["original"] = len(original)
    for rendition, (data, _, _) in renditions.items():
        (work / object_name(pid, key, face, rendition, "webp")).write_bytes(data)
        objects[rendition] = len(data)
    state["printings"].setdefault(pid, {})[face] = {
        "key": key,
        "recipe": state["recipe"],
        "source": entry["name"],
        "drive_id": entry["id"],
        "md5": md5,
        "width": width,
        "height": height,
        "lowres": is_lowres(width),
        "original_ext": ext,
        "objects": objects,
        "fetched": today or datetime.date.today().isoformat(),
    }
    return key


PROGRESS_EVERY = 100


def progress_line(done, total, failed, elapsed):
    """One line a reader can act on: how far, how fast, how much longer."""
    rate = done / elapsed if elapsed > 0 else 0.0
    left = (total - done) / rate if rate > 0 else 0.0
    return (f"progress: {done}/{total} handled, {done - failed} fetched, {failed} failed, "
            f"{elapsed / 60:.1f} min elapsed, {rate * 60:.0f}/min, about {left / 60:.0f} min left")


def fetch_many(todo, api_key, work, state, images_path, get_bytes=_get_bytes,
               pause=0.5, sleep=time.sleep, log=print,
               max_consecutive_failures=MAX_CONSECUTIVE_FAILURES, local=None,
               clock=time.monotonic, progress_every=PROGRESS_EVERY, budget_seconds=None):
    """Fetch every entry in turn. A file that fails after its retries is
    recorded and skipped - the run goes on, the state holds only what
    succeeded, and the next run tries the failure again - because one
    bad answer from Google must not discard hundreds of good ones. When
    several files in a row are refused, the address is blocked for the
    day: the loop stops early and leaves the rest for the next run. A
    time budget does the same on purpose: a GitHub job dies at six hours
    with everything on its disk, so the fetch must stop while there is
    still time to upload, verify and open the pull request."""
    failures = []
    consecutive = 0
    started = clock()
    for index, entry in enumerate(todo, 1):
        if budget_seconds is not None and clock() - started >= budget_seconds:
            remaining = len(todo) - index + 1
            log(f"::notice::time budget of {budget_seconds / 60:.0f} min spent after {index - 1} files; "
                f"stopping with {remaining} left for the next run", flush=True)
            break
        try:
            key = fetch_one(entry, api_key, work, state, get_bytes=get_bytes, sleep=sleep, log=log,
                            local=local)
        except Exception as error:  # noqa: BLE001 - recorded, not swallowed
            failures.append({"name": entry["name"], "printing_id": entry["printing_id"],
                             "face": entry["face"], "error": str(error)})
            log(f"[{index}/{len(todo)}] FAILED {entry['name']}: {error}", flush=True)
            consecutive += 1
            if consecutive >= max_consecutive_failures:
                remaining = len(todo) - index
                log(f"::warning::{consecutive} files refused in a row; Google is refusing this "
                    f"address. Stopping with {remaining} left for the next run.", flush=True)
                break
        else:
            consecutive = 0
            save_images(state, images_path)  # progress survives an interrupted run
            log(f"[{index}/{len(todo)}] {entry['printing_id']} {entry['face']} <- {entry['name']} -> {key}",
                flush=True)
        if progress_every and (index % progress_every == 0 or index == len(todo)):
            log(progress_line(index, len(todo), len(failures), clock() - started), flush=True)
        sleep(pause)
    return failures


def step_summary(markdown):
    """Append to the GitHub Actions step summary when running there, so the
    run page answers "how many?" without opening a log. A no-op elsewhere."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(markdown)


def cmd_fetch(args):
    local = local_source(args.source_dir) if args.source_dir else None
    api_key = DriveAuth(api_key="unused") if local else _need_key()
    listing = json.loads(Path(args.listing).read_text(encoding="utf-8"))
    state = load_images(args.images)
    if state.get("recipe") != RENDITION_RECIPE:
        print(f"recipe changed {state.get('recipe')} -> {RENDITION_RECIPE}: every image is re-rendered")
        state["recipe"] = RENDITION_RECIPE
    todo = plan_fetch(listing["mapping"], state)
    if args.only:
        todo = [e for e in todo if e["printing_id"] in args.only]
    limit = args.limit
    if limit is None:
        # Anonymous downloads are refused after ~1,600 a day per address;
        # a signed run (or a local copy) has no such ceiling.
        limit = 0 if local or api_key.authenticated else 1500
    if limit:
        todo = todo[:limit]
    print(f"{len(todo)} image(s) to fetch" + (f" from {args.source_dir}" if local else ""), flush=True)
    if limit and len(todo) == limit:
        print(f"(capped at {limit} this run; the next run continues where data/images.json says)", flush=True)
    # No courtesy pause when reading a local copy or signed in: a signed
    # request is metered by quota, and the download itself takes seconds.
    failures = fetch_many(todo, api_key, args.work, state, args.images,
                          pause=0 if (local or api_key.authenticated) else args.pause, local=local,
                          budget_seconds=args.budget_minutes * 60 if args.budget_minutes else None)
    fetched = len(todo) - len(failures)
    print(f"fetched {fetched}, failed {len(failures)}", flush=True)
    held = sum(len(faces) for faces in state["printings"].values())
    step_summary(f"### Images\n\n{len(todo)} to fetch, **{fetched} fetched**, {len(failures)} failed; "
                 f"{held} face(s) now held in `{args.images}`.\n")
    if failures:
        report = Path(args.failures)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(failures, indent=2) + "\n", encoding="utf-8")
        reasons = Counter(f["error"].split(" for ")[0] for f in failures)
        print("failures by kind: " + "; ".join(f"{k}: {n}" for k, n in reasons.most_common()))
        print(f"::warning::{len(failures)} image(s) could not be fetched this run (see {report}); "
              f"they are retried on the next run")
        if args.strict or fetched == 0:
            return 1
    return 0


def cmd_upload(args):
    """aws s3 sync of the work directory into images/: objects are
    content-addressed, so an existing name is the same bytes and sync
    (by size) leaves it alone. The aws CLI is only the S3 client for R2."""
    work = Path(args.work)
    if not work.exists() or not any(work.iterdir()):
        print("nothing to upload")
        return 0
    command = ["aws", "s3", "sync", str(work), f"s3://{args.bucket}/images/", "--no-progress",
               "--size-only", "--cache-control", "public, max-age=31536000, immutable"]
    print(" ".join(command))
    return subprocess.call(command)


# --------------------------------------------------------------------------
# Adopting what the bucket already holds
# --------------------------------------------------------------------------

OBJECT_NAME = re.compile(r"^(?P<pid>P\d{6})\.(?P<key>[0-9a-f]{12})(?P<back>\.back)?"
                         r"\.(?P<rendition>small|normal|large|original)\.(?P<ext>[a-z0-9]+)$")
RENDITION_NAMES = tuple(name for name, _, _ in RENDITIONS) + ("original",)


def list_bucket_objects(bucket, prefix="images/", run=subprocess.run):
    """Every object under the prefix: (name without the prefix, size, upload
    time). The aws CLI pages through the listing itself."""
    result = run(["aws", "s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix,
                  "--output", "json", "--query", "Contents[].[Key,Size,LastModified]"],
                 capture_output=True, text=True, check=True)
    rows = json.loads(result.stdout or "null") or []
    return [(key[len(prefix):], int(size), uploaded) for key, size, uploaded in rows
            if key.startswith(prefix)]


def bucket_index(objects):
    """{(printing_id, face): {key: {rendition: (ext, size, uploaded)}}} from
    the object names; anything not in our naming scheme is ignored."""
    index = {}
    for name, size, uploaded in objects:
        match = OBJECT_NAME.match(name)
        if not match:
            continue
        face = "back" if match.group("back") else "front"
        index.setdefault((match.group("pid"), face), {}).setdefault(match.group("key"), {})[
            match.group("rendition")] = (match.group("ext"), size, uploaded)
    return index


def _instant(text):
    """ISO 8601 from Drive ("...Z") or the aws CLI ("...+00:00") as a datetime."""
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def adopt(mapping, state, index, today=None):
    """Record, without downloading, every file the registry would fetch
    whose renditions already sit in the bucket: a run killed after its
    upload but before its pull request leaves them there, content-
    addressed, and the folder listing supplies everything else the state
    records. Adopted only when the evidence is unambiguous - exactly one
    complete set of renditions for that face, every object uploaded after
    the source file was last modified, the original the same size and
    extension as the file - and only while the recipe in force is the one
    the state was last rendered with (after a recipe bump, the bucket's
    keys belong to the old recipe and must be re-rendered). Returns the
    adopted entries and a Counter of why the rest were left to the fetch."""
    adopted, skipped = [], Counter()
    if state.get("recipe") != RENDITION_RECIPE:
        skipped["recipe changed: the bucket holds the old recipe"] += len(plan_fetch(mapping, state))
        return adopted, skipped
    for entry in plan_fetch(mapping, state):
        keys = index.get((entry["printing_id"], entry["face"]), {})
        complete = {key: r for key, r in keys.items() if set(r) == set(RENDITION_NAMES)}
        if not complete:
            skipped["not in the bucket"] += 1
            continue
        if len(complete) > 1:
            skipped["several complete keys in the bucket"] += 1
            continue
        key, renditions = next(iter(complete.items()))
        ext, original_size, _ = renditions["original"]
        if ext != original_extension(entry["name"]) or (
                entry.get("size") is not None and original_size != entry["size"]):
            skipped["original differs from the file"] += 1
            continue
        if entry.get("modified") and any(_instant(uploaded) < _instant(entry["modified"])
                                         for _, _, uploaded in renditions.values()):
            skipped["uploaded before the file last changed"] += 1
            continue
        if not entry.get("width") or not entry.get("height"):
            skipped["no dimensions in the listing"] += 1
            continue
        state["printings"].setdefault(entry["printing_id"], {})[entry["face"]] = {
            "key": key,
            "recipe": state["recipe"],
            "source": entry["name"],
            "drive_id": entry["id"],
            "md5": entry["md5"],
            "width": entry["width"],
            "height": entry["height"],
            "lowres": is_lowres(entry["width"]),
            "original_ext": ext,
            "objects": {rendition: renditions[rendition][1] for rendition in RENDITION_NAMES},
            "fetched": today or datetime.date.today().isoformat(),
        }
        adopted.append(entry)
    return adopted, skipped


def cmd_adopt(args):
    listing = json.loads(Path(args.listing).read_text(encoding="utf-8"))
    state = load_images(args.images)
    if not plan_fetch(listing["mapping"], state):
        print("nothing to fetch, nothing to adopt")
        return 0
    objects = list_bucket_objects(args.bucket)
    adopted, skipped = adopt(listing["mapping"], state, bucket_index(objects))
    for entry in adopted:
        held = state["printings"][entry["printing_id"]][entry["face"]]
        print(f"adopted {entry['printing_id']} {entry['face']} <- {entry['name']} -> {held['key']}")
    if adopted:
        save_images(state, args.images)
    print(f"adopted {len(adopted)} face(s) from {len(objects)} objects in the bucket; "
          + "; ".join(f"{n} left to fetch: {why}" for why, n in skipped.most_common()), flush=True)
    step_summary(f"### Adopted from the bucket\n\n{len(adopted)} face(s) already rendered and uploaded "
                 f"by an earlier run were recorded without downloading.\n")
    return 0


VERIFY_WORKERS = 8
# The zone's own rate rule refuses an address above 200 requests per 10
# seconds (a tripwire against crawlers, see CONTRIBUTING). Verification
# is a crawler by design, so it paces itself well under that.
VERIFY_PER_SECOND = 15
RATE_LIMITED_WAIT = 11  # the rule blocks for 10 seconds


class Pacer:
    """Spaces calls evenly at a global rate across threads."""

    def __init__(self, per_second, clock=time.monotonic, sleep=time.sleep):
        import threading
        self.interval = 1.0 / per_second
        self.clock, self.sleep = clock, sleep
        self.lock = threading.Lock()
        self.next_slot = 0.0

    def wait(self):
        with self.lock:
            now = self.clock()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.interval
        if slot > now:
            self.sleep(slot - now)


def verify_objects(objects, status=None, workers=VERIFY_WORKERS, per_second=VERIFY_PER_SECOND,
                   sleep=time.sleep, clock=time.monotonic, attempts=3):
    """HEAD every object through the CDN, a few at a time and paced under
    the edge's rate rule (these are our own addresses; tens of thousands
    one by one would not fit a job, and a burst gets the address blocked
    for ten seconds). A 429 is waited out and retried. Returns the
    problems, in object order."""
    from concurrent.futures import ThreadPoolExecutor
    if status is None:
        from .hosted import _status
        # Attribute scheduled image verification separately from releases.
        def status(url):
            return _status(url, headers={"User-Agent": USER_AGENT})
    pacer = Pacer(per_second, clock=clock, sleep=sleep)

    def check(item):
        name, size = item
        url = f"{IMAGE_BASE}/{name}"
        for attempt in range(1, attempts + 1):
            pacer.wait()
            code, headers = status(url)
            if code == 429 and attempt < attempts:
                sleep(RATE_LIMITED_WAIT)
                continue
            break
        if code != 200:
            return f"{code} {url}"
        if headers.get("content-length") and int(headers["content-length"]) != size:
            return f"{url}: served {headers['content-length']} bytes, rendered {size}"
        return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [problem for problem in pool.map(check, objects) if problem]


def cmd_verify(args):
    state = load_images(args.images)
    objects = image_objects(state)
    if args.work:
        # Only what this run rendered: the rest was verified when it was
        # uploaded, and the release checks every address new since the last.
        rendered = {path.name for path in Path(args.work).glob("*")} if Path(args.work).exists() else set()
        objects = [(name, size) for name, size in objects if name in rendered]
    problems = verify_objects(objects)
    checked = len(objects)
    if problems:
        print("::error::objects named in data/images.json are not served as rendered:")
        print("\n".join(problems[:50]))
        return 1
    print(f"verified {checked} image objects through the CDN")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("list", help="list the public folder and map files to printings")
    p.add_argument("--folder", default=DRIVE_FOLDER)
    p.add_argument("--export", default="export/registry.json")
    p.add_argument("--decisions", default=str(DECISIONS_PATH))
    p.add_argument("--out", default=str(LISTING_PATH))
    p.set_defaults(run=cmd_list)

    p = sub.add_parser("fetch", help="download what changed and render the renditions")
    p.add_argument("--listing", default=str(LISTING_PATH))
    p.add_argument("--images", default=str(IMAGES_PATH))
    p.add_argument("--work", default=str(WORK_PATH))
    p.add_argument("--limit", type=int, default=None,
                   help="at most N images this run (0: all). Google refuses an address after "
                        "roughly 1,600 anonymous downloads; the default stays under it")
    p.add_argument("--only", nargs="*", default=None, help="printing ids to restrict to")
    p.add_argument("--pause", type=float, default=0.5)
    p.add_argument("--source-dir", default=None,
                   help="read originals from a local copy of the folder (the Drive web UI's zip, "
                        "unpacked) instead of downloading; no API key needed")
    p.add_argument("--failures", default="review/image-failures.json")
    p.add_argument("--strict", action="store_true", help="exit 1 if any file failed")
    p.add_argument("--budget-minutes", type=float, default=None,
                   help="stop fetching after this long so the run can still upload, verify and open "
                        "its PR; the next run continues where data/images.json says")
    p.set_defaults(run=cmd_fetch)

    p = sub.add_parser("adopt", help="record renditions the bucket already holds, without downloading")
    p.add_argument("--listing", default=str(LISTING_PATH))
    p.add_argument("--images", default=str(IMAGES_PATH))
    p.add_argument("--bucket", default=os.environ.get("R2_BUCKET", ""))
    p.set_defaults(run=cmd_adopt)

    p = sub.add_parser("upload", help="copy the rendered objects into the bucket")
    p.add_argument("--work", default=str(WORK_PATH))
    p.add_argument("--bucket", default=os.environ.get("R2_BUCKET", ""))
    p.set_defaults(run=cmd_upload)

    p = sub.add_parser("verify", help="every object in data/images.json is served")
    p.add_argument("--images", default=str(IMAGES_PATH))
    p.add_argument("--work", default=None,
                   help="verify only the objects rendered into this directory by this run")
    p.set_defaults(run=cmd_verify)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
