"""NAVA open-audio ingest (run daily by .github/workflows/ingest.yml in nava-audio-1).

Takes up to INGEST_MAX_PER_RUN new tracks (round-robin over the sources whose policy mode is "mirror" in
data/sources.json) until the store holds ingest.totalCap tracks, from public APIs only:
  wikimedia        Commons API (the NAVA catalogue's classics first, then Category:Audio files of music)
  internetarchive  advancedsearch + /metadata, collections netlabels, etree (Live Music Archive), opensource_audio;
                   only items whose metadata licenseurl is a creativecommons.org licence or public-domain mark
  incompetech      pieces.json, CC BY 4.0
  ccmixter         query API; only uploads whose every remix parent is on ccMixter with an allowed CC licence
Gate: licence code from the source metadata, normalised, must be in the source's whitelist (no ARR, no sampling+,
no GFDL-only); data/blocklist.json + nava-music data/blocklist.json (ids, artist/text patterns, Persian script);
30 s to 15 min. Non-ND: ffmpeg -> 64 kbps stereo MP3 (tags + "transcoded to 64 kbps MP3"). ND: byte-identical
copy of an MP3/Ogg file the source itself distributes. Files go to Release ingest-N of this repo; each track gets a
licence/attribution record in data/ingest.json. Cursors + rejections live in data/ingest-state.json.

Env: GH_TOKEN (Actions token, contents:write), GITHUB_REPOSITORY, INGEST_MAX_PER_RUN (25), INGEST_DRY=1 (no upload,
files to ./ingest-out, state not written). Never touches nava-music.
"""
import datetime, hashlib, html, http.client, json, os, re, subprocess, sys, tempfile, time, urllib.parse, urllib.request

OWNER = "alimotaharyn1386-pixel"
REPO = os.environ.get("GITHUB_REPOSITORY", f"{OWNER}/nava-audio-1")
NM_RAW = f"https://raw.githubusercontent.com/{OWNER}/nava-music/main/"
HERE = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA = os.path.join(HERE, "data")
TOKEN = os.environ.get("GH_TOKEN", "")
DRY = os.environ.get("INGEST_DRY") == "1"
UA = f"NAVA-ingest/1.0 (https://github.com/{REPO}; open-licence music player, non-commercial)"
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
MIN_S, MAX_S = 30, 15 * 60
MAX_SRC_BYTES = 120 * 1024 * 1024   # never download more than this for one track
MAX_ND_BYTES = 25 * 1024 * 1024     # ND files are served as-is, so keep them small
NOTE = "transcoded to 64 kbps MP3"
http.client._MAXLINE = 1 << 20  # ccMixter pages send very long header lines


def log(*a):
    print(*a, flush=True)


def fetch(url, data=None, headers=None, method=None, timeout=120, tries=4):
    h = {"User-Agent": UA}
    h.update(headers or {})
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=h, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 410, 422) or i == tries - 1:
                raise
            time.sleep(4 * (i + 1))
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(4 * (i + 1))


def jget(url, **kw):
    return json.loads(fetch(url, **kw))


def gh(method, path, body=None, raw=None, ctype=None, host="https://api.github.com"):
    h = {"Accept": "application/vnd.github+json", "Authorization": "Bearer " + TOKEN}
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    if data is not None:
        h["Content-Type"] = ctype or "application/json"
    out = fetch(host + path, data=data, headers=h, method=method, timeout=600, tries=3)
    return json.loads(out or b"{}")


def load(name, default):
    p = os.path.join(DATA, name)
    return json.load(open(p, encoding="utf-8")) if os.path.exists(p) else default


def strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


# ---------------------------------------------------------------- licences
LIC_RE = re.compile(r"creativecommons\.org/(licenses|publicdomain)/([a-z+-]+)(?:/([\d.]+))?", re.I)
CODE = {"by": "CC BY", "by-sa": "CC BY-SA", "by-nc": "CC BY-NC", "by-nc-sa": "CC BY-NC-SA", "by-nd": "CC BY-ND",
        "by-nc-nd": "CC BY-NC-ND", "by-nd-nc": "CC BY-NC-ND", "zero": "CC0", "mark": "PD"}


def lic_from_url(url):
    """-> (code, version, canonical url) or None. sampling, sampling+, nc-sampling+, devnations etc. -> None."""
    m = LIC_RE.search(url or "")
    if not m:
        return None
    kind, code, ver = m.group(1).lower(), m.group(2).lower(), m.group(3) or ""
    if code not in CODE or (kind == "publicdomain") != (code in ("zero", "mark")):
        return None
    c = CODE[code]
    base = "https://creativecommons.org/publicdomain/" if kind == "publicdomain" else "https://creativecommons.org/licenses/"
    return c, ver, f"{base}{code}/{ver + '/' if ver else ''}"


def lic_from_commons(short, url):
    s = (short or "").strip()
    u = lic_from_url(url)
    if u:
        return u
    if re.fullmatch(r"(?i)public domain|pd(-\S+)?|pdm|public domain mark.*", s):
        return "PD", "", url or None  # Commons states the PD reason on the file page (sourcePage)
    if re.fullmatch(r"(?i)cc0(\s*1\.0)?", s):
        return "CC0", "1.0", "https://creativecommons.org/publicdomain/zero/1.0/"
    m = re.fullmatch(r"(?i)cc[ -](by(?:-sa)?)[ -]?([\d.]+)?(?:\s+\w+)?", s)
    if m:
        code, ver = m.group(1).lower(), m.group(2) or ""
        return CODE[code], ver, f"https://creativecommons.org/licenses/{code}/{ver + '/' if ver else ''}"
    return None


def full_name(code, ver):
    return f"{code} {ver}".strip() if code not in ("PD",) else "Public domain"


# ---------------------------------------------------------------- policy gate
class Gate:
    def __init__(self, block, nm_block):
        self.ids = set(block.get("tracks", [])) | set(nm_block.get("tracks", []))
        self.files = set(block.get("files", []))
        pats = block.get("artistPatterns", []) + [re.escape(a) for a in nm_block.get("artists", [])]
        self.artist = re.compile("|".join(pats), re.I) if pats else None
        tp = block.get("textPatterns", [])
        self.text = re.compile("|".join(tp), re.I) if tp else None
        sc = "".join(block.get("scripts", []))
        self.script = re.compile("[" + sc.encode().decode("unicode_escape") + "]") if sc else None

    def reason(self, tid, *texts):
        if tid in self.ids:
            return "blocklist id"
        t = " | ".join(x for x in texts if x)
        if self.script and self.script.search(t):
            return "blocklist: Persian/Arabic script"
        if self.artist and self.artist.search(t):
            return "blocklist: artist pattern"
        if self.text and self.text.search(t):
            return "blocklist: text pattern"
        return None


# ---------------------------------------------------------------- adapters
# Each adapter yields candidate dicts lazily and keeps its cursor in state[source]. A candidate:
# id, source, sub, title, artist, album, licence(code), licenceVersion, licenceUrl, url (audio to fetch),
# ext, size (if known), duration (if known), page, nd, extra{} ; or {"reject": reason, "id": ...}.

def wikimedia(pol, st, seeds):
    api = pol["api"]
    allowed = set(pol["licences"])
    fields = "LicenseShortName|LicenseUrl|Artist|ObjectName|ImageDescription|Credit|AttributionRequired|Attribution"

    def info(params):
        q = dict(action="query", format="json", prop="imageinfo", iiprop="url|size|mime|extmetadata",
                 iiextmetadatafilter=fields, **params)
        return jget(api + "?" + urllib.parse.urlencode(q))

    def cand(p, catalogue_id=None):
        ii = (p.get("imageinfo") or [{}])[0]
        em = {k: (v or {}).get("value", "") for k, v in (ii.get("extmetadata") or {}).items()}
        tid = f"wc-{p['pageid']}"
        mime = ii.get("mime", "")
        if not mime.startswith(("audio/", "application/ogg")) or "midi" in mime:
            return {"id": tid, "reject": f"not audio ({mime})"}
        lic = lic_from_commons(em.get("LicenseShortName"), em.get("LicenseUrl"))
        if not lic or lic[0] not in allowed:
            return {"id": tid, "reject": f"licence {em.get('LicenseShortName')!r} not allowed"}
        title = strip_html(em.get("ObjectName")) or re.sub(r"\.\w+$", "", p["title"].split(":", 1)[1])
        artist = strip_html(em.get("Artist")) or "Unknown (Wikimedia Commons)"
        return {"id": tid, "source": "wikimedia", "sub": "commons", "title": title[:200], "artist": artist[:200], "album": "",
                "licence": lic[0], "licenceVersion": lic[1], "licenceUrl": lic[2], "url": ii["url"].split("?")[0],
                "ext": p["title"].rsplit(".", 1)[-1].lower(), "size": ii.get("size"), "duration": ii.get("duration"),
                "page": ii.get("descriptionurl"), "nd": False, "catalogueId": catalogue_id,
                "extra": {"credit": strip_html(em.get("Credit"))[:300], "description": strip_html(em.get("ImageDescription"))[:300]}}

    # 1) the NAVA catalogue's classics (now hot-linked from upload.wikimedia.org) so they become same-origin too
    for cid, page in seeds:
        if cid in st.setdefault("seedsDone", []):
            continue
        d = info({"titles": "File:" + urllib.parse.unquote(page)})
        st["seedsDone"].append(cid)
        for p in d.get("query", {}).get("pages", {}).values():
            if "pageid" in p:
                yield cand(p, cid)
    # 2) the music category, in order, with a saved continue token
    while not st.get("done"):
        params = {"generator": "categorymembers", "gcmtitle": pol.get("category", "Category:Audio files of music"),
                  "gcmtype": "file", "gcmlimit": "50"}
        if st.get("cont"):
            params["gcmcontinue"] = st["cont"]
        d = info(params)
        for p in sorted(d.get("query", {}).get("pages", {}).values(), key=lambda x: x.get("title", "")):
            yield cand(p)
        nxt = d.get("continue", {}).get("gcmcontinue")
        st["cont"] = nxt
        if not nxt:
            st["done"] = True


def internetarchive(pol, st, sub):
    allowed = set(pol["licences"])
    st = st.setdefault(sub, {})
    per_item = pol.get("perItem", 2)
    mt = "etree" if sub == "etree" else "audio"
    q = f"collection:{sub} AND mediatype:{mt} AND (licenseurl:*creativecommons.org*)"
    while not st.get("done"):
        page = st.get("page", 1)
        u = ("https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(
            [("q", q), ("fl[]", "identifier"), ("sort[]", "downloads desc"), ("rows", "50"), ("page", page), ("output", "json")]))
        docs = jget(u)["response"]["docs"]
        if not docs:
            st["done"] = True
            break
        for doc in docs:
            ident = doc["identifier"]
            if ident in st.setdefault("items", []):
                continue
            st["items"].append(ident)
            try:
                md = jget(f"https://archive.org/metadata/{urllib.parse.quote(ident)}")
            except Exception as e:
                yield {"id": f"ia-{ident}", "reject": f"metadata error {e}"}
                continue
            m = md.get("metadata", {})
            colls = m.get("collection") or []
            colls = [colls] if isinstance(colls, str) else colls
            if md.get("is_dark") or m.get("access-restricted-item") or "stream_only" in colls or any("stream" in c and "only" in c for c in colls):
                yield {"id": f"ia-{ident}", "reject": "stream-only / restricted item"}
                continue
            creator = m.get("creator")
            if sub == "opensource_audio" and (not creator or not m.get("title") or str(m.get("title")).strip() in (ident, m.get("description"))):
                # community uploads: require a named creator and a real title (anonymous uploads are too risky)
                yield {"id": f"ia-{ident}", "reject": "community upload without creator/title"}
                continue
            lu = m.get("licenseurl") or ""
            lic = lic_from_url(lu if isinstance(lu, str) else lu[0])
            if not lic or lic[0] not in allowed:
                yield {"id": f"ia-{ident}", "reject": f"licence {lu!r} not allowed"}
                continue
            nd = "ND" in lic[0]
            files = md.get("files", [])
            originals = [f for f in files if f.get("source") == "original" and f.get("format") in
                         ("VBR MP3", "MP3", "128Kbps MP3", "64Kbps MP3", "Ogg Vorbis", "Flac", "24bit Flac", "WAVE")]
            if nd:  # ND: the file the archive serves, byte for byte; MP3/Ogg only (browser-playable)
                pool = [f for f in files if f.get("format") in ("VBR MP3", "MP3", "128Kbps MP3", "Ogg Vorbis")
                        and f.get("source") in ("original", "derivative")]
                # one entry per track: prefer the original, else the archive's own VBR MP3 derivative
                byt = {}
                for f in pool:
                    key = re.sub(r"\.\w+$", "", f["name"])
                    if key not in byt or f.get("source") == "original":
                        byt[key] = f
                pool = list(byt.values())
            else:
                pool = originals or [f for f in files if f.get("format") == "VBR MP3"]
            pool = sorted(pool, key=lambda f: f["name"])[:per_item]
            if not pool:
                yield {"id": f"ia-{ident}", "reject": "no usable audio file"}
            for f in pool:
                stem = re.sub(r"\.\w+$", "", f["name"])
                fid = re.sub(r"[^A-Za-z0-9._-]+", "_", ident + "--" + stem)[:150]
                title = (f.get("title") or re.sub(r"^\d+[-_. ]*", "", stem.split("/")[-1]).replace("_", " ")).strip()
                if not title:
                    title = f"{m.get('title') or ident} (track {stem.split('/')[-1]})"
                artist = f.get("artist") or f.get("creator") or (m.get("creator") if isinstance(m.get("creator"), str) else ", ".join(m.get("creator") or [])) or "Unknown"
                try:
                    dur = float(f.get("length") or 0) or None
                except ValueError:
                    dur = None
                if dur is None and ":" in str(f.get("length") or ""):
                    parts = [float(x) for x in str(f["length"]).split(":")]
                    dur = sum(v * 60 ** i for i, v in enumerate(reversed(parts)))
                yield {"id": f"ia-{fid}", "source": "internetarchive", "sub": sub, "title": str(title)[:200], "artist": str(artist)[:200],
                       "album": str(m.get("title") or "")[:200], "licence": lic[0], "licenceVersion": lic[1], "licenceUrl": lic[2],
                       "url": f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(f['name'])}",
                       "ext": f["name"].rsplit(".", 1)[-1].lower(), "size": int(f.get("size") or 0) or None, "duration": dur,
                       "page": f"https://archive.org/details/{ident}", "nd": nd,
                       "extra": {"collection": sub, "iaFile": f["name"], "iaFileSource": f.get("source"), "iaFormat": f.get("format"),
                                 "description": strip_html(m.get("description") if isinstance(m.get("description"), str) else "")[:300]}}
        st["page"] = page + 1


def incompetech(pol, st):
    pieces = jget(pol["api"])
    pieces.sort(key=lambda p: (p.get("uploaded") or "", p.get("title") or ""), reverse=True)
    lic = ("CC BY", pol.get("licenceVersion", "4.0"), "https://creativecommons.org/licenses/by/4.0/")
    done = set(st.setdefault("done", []))
    for p in pieces:
        fn = p.get("filename") or ""
        key = p.get("isrc") or fn
        if not fn or key in done:
            continue
        st["done"].append(key)
        ln = [int(x) for x in re.findall(r"\d+", p.get("length") or "")]
        dur = sum(v * 60 ** i for i, v in enumerate(reversed(ln))) if ln else None
        slug = re.sub(r"[^a-z0-9]+", "-", p["title"].lower()).strip("-")
        yield {"id": f"im-{slug}", "source": "incompetech", "sub": "pieces", "title": p["title"], "artist": "Kevin MacLeod", "album": "",
               "licence": lic[0], "licenceVersion": lic[1], "licenceUrl": lic[2],
               "url": "https://incompetech.com/music/royalty-free/mp3-royaltyfree/" + urllib.parse.quote(fn),
               "ext": "mp3", "size": None, "duration": dur, "nd": False,
               "page": "https://incompetech.com/music/royalty-free/index.html?isrc=" + urllib.parse.quote(p.get("isrc") or ""),
               "extra": {"isrc": p.get("isrc"), "genre": p.get("genre"), "feel": p.get("feel"), "instruments": p.get("instruments"),
                         "description": (p.get("description") or "")[:300],
                         "attributionText": f"\"{p['title']}\" Kevin MacLeod (incompetech.com) Licensed under Creative Commons: By Attribution 4.0 License http://creativecommons.org/licenses/by/4.0/"}}


def ccmixter(pol, st):
    allowed = set(pol["licences"])
    api = pol.get("api", "https://ccmixter.org/api/query")
    while not st.get("done"):
        off = st.get("offset", 0)
        ups = jget(f"{api}?f=json&sort=rank&limit=30&offset={off}")
        if not ups:
            st["done"] = True
            break
        for u in ups:
            tid = f"ccm-{u['upload_id']}"
            lic = lic_from_url(u.get("license_url"))
            if not lic or lic[0] not in allowed:
                yield {"id": tid, "reject": f"licence {u.get('license_url')!r} not allowed"}
                continue
            mp3 = [f for f in u.get("files", []) if (f.get("file_format_info") or {}).get("mime_type") == "audio/mpeg"
                   and not f.get("file_is_remote")]
            if not mp3:
                yield {"id": tid, "reject": "no local MP3"}
                continue
            # remix parents: every source on the file page must be a ccMixter upload the API lists, with an allowed licence
            try:
                parents = jget(f"{api}?f=json&sources={u['upload_id']}")
                page = fetch(u["file_page_url"]).decode("utf-8", "replace")
            except Exception as e:
                yield {"id": tid, "reject": f"parent lookup failed: {e}"}
                continue
            box = page.split("Uses samples from:", 1)[1].split("</div>\n        </div>", 1)[0] if "Uses samples from:" in page else ""
            links = re.findall(r'rel="dc:source"\s+href="([^"]+)"', box)
            ext_links = [l for l in links if not re.match(r"https?://ccmixter\.org/files/", l)]
            pids = {str(p["upload_id"]) for p in parents}
            page_ids = {l.rstrip("/").rsplit("/", 1)[-1] for l in links if l not in ext_links}
            plics = [lic_from_url(p.get("license_url")) for p in parents]
            if ext_links:
                yield {"id": tid, "reject": "remix parent outside ccMixter (licence unverifiable)"}
                continue
            if page_ids - pids:
                yield {"id": tid, "reject": "remix parent not returned by the API"}
                continue
            if any(not pl or pl[0] not in allowed for pl in plics):
                yield {"id": tid, "reject": "remix parent not under an allowed CC licence"}
                continue
            if any("NC" in pl[0] for pl in plics) and "NC" not in lic[0]:
                yield {"id": tid, "reject": "parent NC but remix not NC"}
                continue
            if any("SA" in pl[0] for pl in plics) and "SA" not in lic[0]:
                yield {"id": tid, "reject": "parent SA but remix not SA"}
                continue
            f = mp3[0]
            ps = (f.get("file_format_info") or {}).get("ps") or ""
            ln = [int(x) for x in re.findall(r"\d+", ps)]
            dur = sum(v * 60 ** i for i, v in enumerate(reversed(ln))) if ln else None
            yield {"id": tid, "source": "ccmixter", "sub": "query", "title": u["upload_name"][:200],
                   "artist": (u.get("user_real_name") or u["user_name"])[:200], "album": "",
                   "licence": lic[0], "licenceVersion": lic[1], "licenceUrl": lic[2], "url": f["download_url"], "ext": "mp3",
                   "size": f.get("file_rawsize"), "duration": dur, "page": u["file_page_url"], "nd": False,
                   "referer": u["file_page_url"],  # ccMixter serves files only with its own page as Referer (as a browser download does)
                   "extra": {"featuring": (u.get("upload_extra") or {}).get("featuring"),
                             "remixParents": [{"id": p["upload_id"], "title": p["upload_name"], "artist": p.get("user_real_name") or p["user_name"],
                                               "licence": full_name(*pl[:2]), "page": p["file_page_url"]} for p, pl in zip(parents, plics)],
                             "tags": (u.get("upload_extra") or {}).get("usertags")}}
        st["offset"] = off + len(ups)


# ---------------------------------------------------------------- audio
def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration,format_name:stream=codec_type,codec_name",
                          "-of", "json", path], capture_output=True, text=True)
    d = json.loads(out.stdout or "{}")
    streams = [s for s in d.get("streams", []) if s.get("codec_type") == "audio"]
    return float(d.get("format", {}).get("duration") or 0), (streams[0]["codec_name"] if streams else None)


def transcode(src, dst, c):
    tags = {"title": c["title"], "artist": c["artist"], "album": c.get("album") or "", "copyright": attribution(c),
            "comment": f"{full_name(c['licence'], c['licenceVersion'])} {c.get('licenceUrl') or ''} - {NOTE} - source {c['page']}"}
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-vn", "-map_metadata", "-1", "-ac", "2", "-ar", "44100",
           "-codec:a", "libmp3lame", "-b:a", "64k", "-id3v2_version", "3"]
    for k, v in tags.items():
        cmd += ["-metadata", f"{k}={v}"]
    subprocess.run(cmd + [dst], check=True, timeout=900)


def attribution(c):
    if c.get("extra", {}).get("attributionText"):
        return c["extra"]["attributionText"]
    lic = full_name(c["licence"], c["licenceVersion"])
    base = f"\"{c['title']}\" by {c['artist']}"
    lu = f" ({c['licenceUrl']})" if c.get("licenceUrl") else ""
    return f"{base}, {lic}{lu}, via {c['sourceName']} ({c['page']})"


# ---------------------------------------------------------------- release store
class Store:
    def __init__(self, n_existing):
        self.cache = {}
        self.n = n_existing

    def tag(self):
        return f"ingest-{self.n // 900 + 1}"

    def release(self):
        t = self.tag()
        if t in self.cache:
            return self.cache[t]
        try:
            r = gh("GET", f"/repos/{REPO}/releases/tags/{t}")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            r = gh("POST", f"/repos/{REPO}/releases", {"tag_name": t, "name": f"Ingested open-licence audio ({t})", "target_commitish": "main",
                                                      "body": "Open-licence tracks added by ingest.yml. Licence and attribution per file: data/ingest.json. "
                                                              "Not for direct use: NAVA serves these from GitHub Pages (deploy.yml)."})
        r["names"] = {a["name"]: a for a in r.get("assets", [])}
        self.cache[t] = r
        return r

    def put(self, name, path):
        r = self.release()
        if name in r["names"]:  # left from a run whose record was never committed: reuse the uploaded file
            a = r["names"][name]
            data = fetch(a["browser_download_url"], timeout=300)
            return r["tag_name"], len(data), hashlib.sha256(data).hexdigest(), a["browser_download_url"]
        up = r["upload_url"].split("{")[0] + "?name=" + urllib.parse.quote(name)
        a = gh("POST", "", raw=open(path, "rb").read(), ctype="audio/mpeg" if name.endswith(".mp3") else "audio/ogg", host=up)
        r["names"][name] = a
        self.n += 1
        data = open(path, "rb").read()
        return r["tag_name"], len(data), hashlib.sha256(data).hexdigest(), a["browser_download_url"]


# ---------------------------------------------------------------- main
def classic_seeds():
    try:
        js = fetch(NM_RAW + "js/data.js").decode()
    except Exception as e:
        log("::warning::cannot read nava-music js/data.js:", e)
        return []
    out = []
    for m in re.finditer(r'C\("(c\d+)",(.*?)\),\s*$', js, re.M):
        strs = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(2))
        for i, x in enumerate(strs[:-1]):
            if re.match(r"(transcoded/)?[0-9a-f]/[0-9a-f]{2}/", x):
                out.append((m.group(1), strs[i + 1]))  # the Commons File: page name follows the upload path
                break
    return out


def main():
    pol = load("sources.json", None)
    srcs = pol["sources"]
    cfg = pol.get("ingest", {})
    per_run = int(os.environ.get("INGEST_MAX_PER_RUN") or cfg.get("maxPerRun", 25))
    cap = int(cfg.get("totalCap", 200))
    ing = load("ingest.json", {"tracks": []})
    state = load("ingest-state.json", {"sources": {}, "rejected": {}, "runs": []})
    block = load("blocklist.json", {})
    try:
        nm_block = jget(NM_RAW + "data/blocklist.json")
    except Exception:
        nm_block = {}
    gate = Gate(block, nm_block)
    have = {t["id"] for t in ing["tracks"]}
    room = max(0, min(per_run, cap - len(ing["tracks"])))
    log(f"policy v{pol.get('version')}; {len(ing['tracks'])} ingested so far; cap {cap}; this run up to {room}")
    if room == 0:
        log("total cap reached; nothing to do (raise sources.json ingest.totalCap to grow the store)")
        return 0

    ss = state["sources"]
    gens = []
    for key in cfg.get("order", ["wikimedia", "internetarchive", "incompetech", "ccmixter"]):
        sp = srcs.get(key, {})
        if sp.get("mode") != "mirror":
            log(f"skip {key}: mode {sp.get('mode')}")
            continue
        s = ss.setdefault(key, {})
        if key == "wikimedia":
            gens.append((key, "commons", wikimedia(sp, s, classic_seeds())))
        elif key == "internetarchive":
            for sub in sp.get("collections", []):
                gens.append((key, sub, internetarchive(sp, s, sub)))
        elif key == "incompetech":
            gens.append((key, "pieces", incompetech(sp, s)))
        elif key == "ccmixter":
            gens.append((key, "query", ccmixter(sp, s)))
        else:
            log(f"::warning::no adapter for {key}")

    store = None if DRY else Store(len(ing["tracks"]))
    outdir = os.path.join(os.getcwd(), "ingest-out") if DRY else tempfile.mkdtemp()
    os.makedirs(outdir, exist_ok=True)
    added, rejected, fails = [], {}, {}
    looked = 0
    live = list(gens)
    while live and len(added) < room and looked < 400:
        for g in list(live):
            if len(added) >= room:
                break
            key, sub, it = g
            got = False
            while not got:
                try:
                    c = next(it)
                except StopIteration:
                    live.remove(g)
                    break
                except Exception as e:
                    log(f"::warning::{key}/{sub} adapter error: {e}")
                    live.remove(g)
                    break
                looked += 1
                if c is None:
                    continue
                tid = c["id"]
                if tid in have or tid in state["rejected"]:
                    continue
                why = c.get("reject") or gate.reason(tid, c.get("artist"), c.get("title"), c.get("album"),
                                                       (c.get("extra") or {}).get("description"))
                if not why and c.get("duration") and not (MIN_S <= c["duration"] <= MAX_S):
                    why = f"duration {int(c['duration'])} s outside {MIN_S}-{MAX_S} s"
                if not why and c.get("size") and c["size"] > (MAX_ND_BYTES if c["nd"] else MAX_SRC_BYTES):
                    why = f"source file too large ({c['size'] // 1048576} MB)"
                if not why and c["nd"] and c["ext"] not in ("mp3", "ogg", "oga"):
                    why = "ND and not MP3/Ogg (cannot change format)"
                if why:
                    state["rejected"][tid] = why[:120]
                    rejected[f"{key}:{why.split(' (')[0][:60]}"] = rejected.get(f"{key}:{why.split(' (')[0][:60]}", 0) + 1
                    continue
                c["sourceName"] = srcs[key]["name"]
                try:
                    rec = process(c, outdir, store)
                except Exception as e:
                    log(f"  ! {tid}: {e}")
                    state["rejected"][tid] = f"processing failed: {e}"[:120]
                    rejected[f"{key}:processing failed"] = rejected.get(f"{key}:processing failed", 0) + 1
                    fails[sub] = fails.get(sub, 0) + 1
                    if fails[sub] >= 3:  # same failure three times in a row: stop this source for this run
                        state["rejected"].pop(tid, None)
                        log(f"::warning::{key}/{sub}: 3 failures in a row, skipping it this run")
                        live.remove(g)
                        break
                    continue
                fails[sub] = 0
                ing["tracks"].append(rec)
                have.add(tid)
                added.append(rec)
                got = True
                log(f"  + {tid} [{rec['licence']}] {rec['artist']} - {rec['title']} ({rec['size'] // 1024} KB{', ND byte copy' if rec['nd'] else ''})")
    counts = {}
    for r in added:
        k = r["source"] + ("/" + r["sub"] if r["source"] == "internetarchive" else "")
        counts[k] = counts.get(k, 0) + 1
    run = {"at": NOW, "added": len(added), "bySource": counts, "rejected": rejected, "looked": looked}
    state["runs"] = (state.get("runs", []) + [run])[-60:]
    log(json.dumps(run, indent=1))
    if DRY:
        json.dump(ing, open(os.path.join(outdir, "ingest.json"), "w"), indent=1, ensure_ascii=False)
        json.dump(state, open(os.path.join(outdir, "ingest-state.json"), "w"), indent=1, ensure_ascii=False)
    else:
        json.dump(ing, open(os.path.join(DATA, "ingest.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
        json.dump(state, open(os.path.join(DATA, "ingest-state.json"), "w", encoding="utf-8"), indent=1, ensure_ascii=False)
    with open(os.environ.get("GITHUB_STEP_SUMMARY", os.devnull), "a") as f:
        f.write(f"### NAVA ingest\n\nAdded {len(added)} (total {len(ing['tracks'])} / cap {cap}). By source: {counts}. "
                f"Rejected this run: {sum(rejected.values())} {rejected}\n")
    return 0


def process(c, outdir, store):
    tid = c["id"]
    with tempfile.TemporaryDirectory() as td:
        src = os.path.join(td, "src." + re.sub(r"[^a-z0-9]", "", c["ext"])[:5])
        data = fetch(c["url"], timeout=600, headers={"Referer": c["referer"]} if c.get("referer") else None)
        if len(data) > (MAX_ND_BYTES if c["nd"] else MAX_SRC_BYTES):
            raise RuntimeError("source too large")
        open(src, "wb").write(data)
        dur, codec = probe(src)
        if not codec:
            raise RuntimeError("no audio stream")
        if not (MIN_S <= dur <= MAX_S):
            raise RuntimeError(f"duration {int(dur)} s outside range")
        if c["nd"]:
            ext = "ogg" if c["ext"] in ("ogg", "oga") else "mp3"
            if (ext == "mp3") != (codec == "mp3"):
                raise RuntimeError(f"ND file codec {codec} does not match .{ext}")
            name = f"{tid}.{ext}"
            out = os.path.join(outdir, name)
            open(out, "wb").write(data)  # byte-identical
            modified = None
        else:
            name = f"{tid}.mp3"
            out = os.path.join(outdir, name)
            transcode(src, out, c)
            modified = NOTE
        src_sha = hashlib.sha256(data).hexdigest()
    if store:
        tag, size, sha, url = store.put(name, out)
        os.remove(out)
    else:
        tag, size, sha, url = "ingest-dry", os.path.getsize(out), hashlib.sha256(open(out, "rb").read()).hexdigest(), out
    nc = "NC" in c["licence"]
    rec = {"id": tid, "source": c["source"], "sub": c["sub"], "file": name, "releaseTag": tag, "title": c["title"], "artist": c["artist"],
           "album": c.get("album") or None, "licence": c["licence"], "licenceVersion": c["licenceVersion"] or None,
           "licenceName": full_name(c["licence"], c["licenceVersion"]), "licenceUrl": c["licenceUrl"],
           "nc": nc, "nd": c["nd"], "sa": "SA" in c["licence"], "attribution": attribution(c), "modified": modified,
           "sourcePage": c["page"], "originalUrl": c["url"], "originalFormat": c["ext"], "originalSha256": src_sha,
           "durationSec": round(dur, 1), "size": size, "sha256": sha, "fetchedAt": NOW,
           "termsChecked": "2026-12-14", "offline": True, "catalogueId": c.get("catalogueId"), "extra": c.get("extra") or {}}
    if nc:
        rec["ncNote"] = "NonCommercial: usable while NAVA stays non-commercial (no ads, no paid tier)."
    if c["nd"]:
        rec["ndNote"] = "NoDerivatives: byte-for-byte copy of the file the source distributes" + (
            " (the Internet Archive's own MP3 derivative)" if (c.get("extra") or {}).get("iaFileSource") == "derivative" else "") + "."
    return rec


if __name__ == "__main__":
    sys.exit(main())
