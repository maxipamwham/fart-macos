"""Public GGUF discovery. Downloads use only pinned, server-validated metadata."""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from html import escape
import hashlib
import http.client
import json
import math
import re
import subprocess
import time
from urllib.parse import urlencode
import urllib.request

import model_download as downloads
import managed_engine
import gguf_layers
import context_window

HOST = "https://huggingface.co"
GIB = 1024**3
PAGE = 6
REPO = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,95}/[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,95}")
FILENAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,175}\.gguf", re.I)
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException)


@lru_cache(maxsize=1)
def memory():
    try:
        n = int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"], timeout=3))
        return n if n > 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def estimate(size):
    # Approximate weights, context and runtime. Round up to the next 0.1 GiB.
    return math.ceil((size * 1.3 / GIB + 2) * 10) / 10


def fits(size, ram):
    return bool(ram and estimate(size) + max(4, ram / GIB * .25) <= ram / GIB)


def possible(size, vision, ram):
    """Give unknown models the smallest cache cost and all physical RAM available."""
    if not ram:
        return True
    profile = context_window.Profile(context_window.MINIMUM, context_window.MIN_CACHE_PER_TOKEN, size, vision)
    try:
        context_window.plan(profile, (ram, ram))
    except ValueError:
        return False
    return True


# Exclude explicitly unrelated tasks. Missing or unfamiliar tags stay unverified.
OTHER_TASKS = {"feature-extraction", "sentence-similarity", "text-ranking", "text-classification",
               "token-classification", "text-to-image", "image-to-image", "text-to-video",
               "text-to-speech", "automatic-speech-recognition", "audio-classification",
               "image-classification", "object-detection", "image-segmentation"}


def get_json(path):
    request = urllib.request.Request(HOST + "/api/models" + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read(4_000_000))


def valid_file(file):
    name, size, sha = file
    return (bool(FILENAME.fullmatch(name)) and not re.search(r"-\d+-of-\d+", name, re.I)
            and type(size) is int and 4 <= size <= 1024**4 and re.fullmatch("[0-9a-f]{64}", sha))


def is_projector(name):
    return "mmproj" in name.lower()


def manifest(item):
    return json.dumps([item.repo.removeprefix(HOST + "/"), item.revision, item.files],
                      separators=(",", ":")).encode()


def make_package(repo, revision, files):
    if (not REPO.fullmatch(repo) or ".." in repo or not re.fullmatch("[0-9a-f]{40}", revision)
            or len(files) not in (1, 2) or not all(valid_file(f) for f in files)
            or any(is_projector(f[0]) != bool(i) for i, f in enumerate(files))):
        raise ValueError("Unsupported model or projector.")
    raw = json.dumps([repo, revision, files], separators=(",", ":")).encode()
    key = "hf-" + hashlib.sha256(raw).hexdigest()
    return downloads.Package(repo, "", "", "Unverified", downloads.ROOT.parent / key,
                             HOST + "/" + repo, revision, tuple(map(tuple, files)))


def installed(*, include_incomplete=False):
    for root in downloads.ROOT.parent.glob("hf-*"):
        try:
            info = root / "model.json"
            if root.is_symlink() or info.is_symlink() or info.stat().st_size > 4096:
                continue
            raw = info.read_bytes()
            item = make_package(*json.loads(raw))
            if (item.root == root and raw == manifest(item)
                    and (include_incomplete or item.installed())
                    and not any(path.is_symlink() for path in item.paths)):
                yield root.name, item
        except ERRORS:
            continue


def detail(repo):
    if not REPO.fullmatch(repo) or ".." in repo:
        raise ValueError("Invalid repository.")
    data = get_json("/" + repo + "?blobs=true")
    if data.get("id") != repo or data.get("private") or data.get("gated") or data.get("disabled"):
        raise ValueError("Repository unavailable.")
    revision = data["sha"]
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Missing revision.")
    weights, projectors = [], []
    for record in data["siblings"]:
        lfs = record.get("lfs") or {}
        file = (record["rfilename"], lfs.get("size"), lfs.get("sha256", ""))
        if valid_file(file) and not re.search(r"(?:^|[._-])(?:lora|adapter)(?:[._-]|$)", file[0], re.I):
            if is_projector(file[0]):
                projectors.append(file)
            elif not managed_engine.draft_name(file[0]) and not gguf_layers.head_name(file[0]):
                weights.append(file)
    if data.get("pipeline_tag") in OTHER_TASKS:
        weights = []
    card = data.get("cardData") or {}
    license_name = str(card.get("license") or "Not listed")[:100]
    use = str(data.get("pipeline_tag") or "GGUF").replace("-", " ")
    desc = str(data.get("description") or card.get("description") or "").strip()[:260]
    return revision, weights, projectors, license_name, use, desc, int(data.get("downloads") or 0)


def resolve(data):
    # Recheck against the Hub before accepting a download. Never trust browser paths or sizes.
    repo = data["repo"][0]
    try:
        revision, weights, projectors, *_ = detail(repo)
    except ERRORS as exc:
        raise ValueError("Cannot verify this model with Hugging Face. Search again.") from exc
    weight, _, projector = data.get("choice", [""])[0].partition("|")
    if gguf_layers.head_name(weight):
        raise ValueError(gguf_layers.MTP_ERROR)
    if managed_engine.draft_name(weight):
        raise ValueError(managed_engine.DRAFT_ERROR)
    files = [f for f in weights if f[0] == weight]
    if not files:
        raise ValueError("Choose an available main model. Search again before downloading.")
    if projector:
        files.extend(f for f in projectors if f[0] == projector)
    if (revision != data["revision"][0] or len(files) != 1 + bool(projector)
            or bool(projector) != bool(projectors)):
        raise ValueError("The model listing changed. Search again before downloading.")
    item = make_package(repo, revision, files)
    if not possible(item.total, bool(projector), memory()):
        raise ValueError("This download exceeds the built-in engine’s memory budget even at minimum context.")
    for key, known in downloads.catalog().items():
        if known.files == item.files:
            return downloads.Transfer(key)
    return downloads.Transfer(item.root.name, item, manifest(item))


@lru_cache(maxsize=24)
def search(query, page, period):
    params = dict(filter="gguf", sort="downloads", direction=-1, limit=(page+1)*PAGE+1)
    if query:
        params["search"] = query
    hits = get_json("?" + urlencode(params))
    if not isinstance(hits, list):
        raise ValueError("Unexpected search response.")
    repos = [h["id"] for h in hits[page*PAGE:(page+1)*PAGE] if not h.get("gated") and not h.get("private")]
    def read(repo):
        try:
            return repo, detail(repo)
        except ERRORS:
            return repo, None
    with ThreadPoolExecutor(max_workers=4) as pool:
        return list(pool.map(read, repos)), len(hits) > (page+1)*PAGE


def render(args, locked):
    ram = memory()
    value = lambda key: args.get(key, [""])[0]
    query = value("q").strip()[:100]
    fit = bool(ram) and (value("search") != "1" or value("fits") == "1")
    kind = value("kind")
    size = value("size")
    page = int(value("page")) if value("page") in list("01234567") else 0
    limit = int(size)*10**9 if size in ("2", "5", "10", "20") else 0
    def options(current, pairs):
        return "".join(f'<option value="{v}"{" selected" if v == current else ""}>{label}</option>'
                       for v, label in pairs)
    kinds = options(kind, [("", "Text and vision models"), ("text", "Text only"), ("vision", "Vision projector included")])
    sizes = options(size, [("", "Any download size")] + [(str(n), f"Up to {n} GB") for n in (2,5,10,20)])
    info = (f"{ram/GIB:g} GiB installed · {max(4, ram/GIB*.25):g} GiB reserved for macOS and other apps."
            if ram else "Memory could not be read. The fit filter is unavailable.")
    form = f"""<section class="panel">
<form action="/models" method="get"><input type="hidden" name="tab" value="browse">
<input type="hidden" name="search" value="1">
<label for="hf-query"><strong>Search public GGUF models</strong></label>
<div class="jobs-top"><input id="hf-query" type="search" name="q" maxlength="100" style="flex:1;min-width:12rem"
 value="{escape(query)}" placeholder="Model, family or publisher">
<select name="kind" aria-label="Model capability">{kinds}</select>
<select name="size" aria-label="Download size">{sizes}</select>
<label><input type="checkbox" name="fits" value="1"{" checked" if fit else ""}{" disabled" if not ram else ""}> Fits my Mac</label>
<button>Search</button></div></form>
<p>{info} Estimated model memory is 1.3 × file size plus 2 GiB for context and runtime. Actual usage varies.</p>
<p>Leave search blank for popular models. Only your query and model requests go to Hugging Face.
Fits my Mac hides files too large to load even at the smallest context. Borderline choices remain available. Standalone MTP prediction heads, known drafts, adapters and unrelated tasks are excluded. Choose trusted publishers. A GGUF file and a memory estimate do not guarantee llama.cpp compatibility.</p></section>"""
    if value("search") != "1":
        return form
    try:
        results, more = search(query, page, int(time.time() // 180))
    except ERRORS:
        return form + '<p role="alert">Hugging Face is unavailable. Check your connection and retry. Installed models remain available offline.</p>'
    cards = []
    known = {p.files: (k, p) for k,p in downloads.catalog().items()}
    present = {p.files for _,p in installed()}
    for key, item in downloads.catalog().items():
        if item.installed() or (key == "vision" and downloads.available_pair()):
            present.add(item.files)
    for repo, result in results:
        if result is None:
            continue
        rev, weights, projectors, license_name, task, desc, count = result
        if kind == "vision" and not projectors or kind == "text" and projectors:
            continue
        rows = []
        if len(weights) * max(1, len(projectors)) > 2000:
            continue
        for weight in sorted(weights, key=lambda f:f[1]):
            for projector in sorted(projectors, key=lambda f:f[1]) or [None]:
                total = weight[1] + (projector[1] if projector else 0)
                loadable = possible(total, bool(projector), ram)
                if fit and not loadable:
                    continue
                ok = fits(total, ram)
                if limit and total > limit:
                    continue
                file = escape(weight[0])
                extra = f' + {escape(projector[0])}' if projector else ''
                if not loadable:
                    badge = "Unavailable · exceeds this Mac’s memory budget even at minimum context"
                elif not ram:
                    badge = "Memory unknown · check available RAM before downloading"
                elif not ok:
                    badge = "Borderline · may need a smaller context window or fewer open apps"
                else:
                    badge = "Fits memory estimate"
                if projector and len(projectors) > 1:
                    badge += " · Check that this vision projector matches the model"
                if loadable and not ok:
                    badge = f"<strong>{badge}</strong>"
                files = (weight, projector) if projector else (weight,)
                status = "Unverified" if files not in known else known[files][1].testing
                exists = files in present
                choice = file + "|" + (escape(projector[0]) if projector else "")
                rank = (not loadable, not ok, exists, total)
                rows.append((rank, f"""<label style="display:block;padding:.7rem 0;border-top:1px solid #d5d9da">
<input type="radio" name="choice" value="{choice}" required{" disabled" if exists or not loadable else ""}>
<strong>{file}{extra}</strong><br>{total/1e9:.2f} GB download · ~{estimate(total):.1f} GiB RAM · {badge}
 · {"Already available in Installed" if exists else escape(status)}</label>"""))
        if rows:
            fields = {"repo": repo, "revision": rev, "fits": str(int(fit)), "manager": "1"}
            hidden = "".join(f'<input type="hidden" name="{k}" value="{escape(v)}">' for k,v in fields.items())
            rows.sort(key=lambda row: row[0])
            cards.append((rows[0][0][:3], f"""<section class="panel"><strong>{"Vision projector available" if projectors else "No vision projector"}</strong>
<h2><a href="{HOST}/{escape(repo)}" target="_blank" rel="noopener noreferrer">{escape(repo)} ↗</a></h2>
<p>{escape(task)} · {count:,} downloads · License {escape(license_name)}</p>
<p>{escape(desc)}</p><details><summary>Choose files · {len(rows)} options</summary>
<form action="/settings/ai-hub" method="post">{hidden}
<div style="max-height:22rem;overflow:auto;margin:.75rem 0">{''.join(row for _, row in rows)}</div>
<p>Review the license and file selection before downloading. Files are verified with SHA-256 and saved under
<code>{escape(str(downloads.ROOT.parent))}</code></p>
<button{" disabled" if locked or all(rank[0] or rank[2] for rank, _ in rows) else ""}>Download selected files</button></form></details></section>"""))
    cards = [card for _, card in sorted(cards, key=lambda pair: pair[0])]
    if not cards:
        cards.append("<p>No matching single-file GGUF downloads on this page. Try another page or broaden your filters.</p>")
    links = []
    for index, label in [(page-1,"Previous"), (page+1,"Next")]:
        if 0 <= index < 8 and (index < page or more):
            params = urlencode(dict(tab="browse", search=1, q=query, page=index, fits=int(fit), size=size, kind=kind))
            links.append(f'<a href="/models?{escape(params)}">{label}</a>')
    failed = sum(result is None for _, result in results)
    note = f" · {failed} listings unavailable" if failed else ""
    return form + f'<p>Page {page+1} · Popular downloads · Estimated fits and new choices first on this page{note}</p>' + "".join(cards) + '<div class="job-tabs">' + "".join(links) + '</div>'
