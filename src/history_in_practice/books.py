"""Book intake pilot: discovery catalogue (leads only) and bounded TXT/EPUB ingestion.

Discovery: catalogue metadata (e.g. jbiaojerry/ebook-treasure-chest docs/books.json) goes into a separate
SQLite file (data/books/discovery.sqlite). Entries are deduplicated by normalised title/author, keep every
provenance row (catalogue, category, link host) and merged tags, and stay `lead`: a catalogue entry is never
evidence and its download links are not followed (third-party hosts, permission unverified).

Ingestion: owner-provided, public-domain or openly licensed files only, acquired with hard caps
(LIMITS). Book content is untrusted data:
* EPUB: ZIP bounds (member count, per-member and total uncompressed size, compression ratio, no absolute or
  `..` names), DRM/encryption refused, XML with DOCTYPE/ENTITY declarations refused (no entity expansion,
  no external retrieval), XHTML read with html.parser (character references only), nothing executed.
* TXT: BOM / UTF-8 / GB18030 / Big5 detection, newline and Unicode normalisation, Project Gutenberg
  header/licence removed, hard-wrapped lines joined into paragraphs.
Locations are stable and never print pages: EPUB {spine, href, para}; TXT {offset, length} into the
normalised text plus its SHA-256. to_source() writes the text into the source cache with a location map so
the existing evidence-pack builder (evidence.build) cuts verbatim excerpts that map back to a book location.
"""
from __future__ import annotations
import hashlib, html, html.parser, json, posixpath, re, resource, sqlite3, statistics, subprocess, tempfile, time, unicodedata, urllib.parse, urllib.request, zipfile, io
from pathlib import Path
from xml.etree import ElementTree as ET
from . import evidence
from .textnorm import t2s

LIMITS = {"max_files": 60, "max_file_bytes": 50 * 2**20, "local_file_bytes": 200 * 2**20, "max_total_bytes": 200 * 2**20,     # 2026-11-09: 60 files (theme variety); byte caps unchanged
          "zip_members": 3000, "zip_member_bytes": 30 * 2**20, "zip_total_bytes": 300 * 2**20, "zip_ratio": 200}
UA = "history-in-practice-books/0.1 (+https://github.com/miraclestar43/history-in-practice)"
BLOCK = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "dd", "dt", "pre", "td", "th", "div", "section", "tr", "table", "ul", "ol"}
HEAD = {"h1", "h2", "h3", "h4"}


class BookError(ValueError):
    pass


# ------------------------------------------------------------------ discovery catalogue (leads)

def _norm_title(t: str) -> tuple[str, list[str]]:
    t = unicodedata.normalize("NFKC", t2s(t or ""))
    notes = re.findall(r"[（(【\[]([^）)】\]]*)[）)】\]]", t)
    key = re.sub(r"[（(【\[][^）)】\]]*[）)】\]]", "", t)
    key = re.sub(r"[\s《》〈〉「」『』“”\"'·・:：,，.。!！?？\-—_]+", "", key).lower()
    return key, [n.strip() for n in notes if n.strip()]


def _norm_author(a: str) -> str:
    a = unicodedata.normalize("NFKC", t2s(a or ""))
    return "/".join(sorted(re.sub(r"[\s·・.]+", "", x).lower() for x in re.split(r"[/、,，;；&]| 等$|等$", a) if x.strip()))


def catalogue_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), isolation_level=None)
    db.executescript("""CREATE TABLE IF NOT EXISTS lead(
        key TEXT PRIMARY KEY, title TEXT, author TEXT, edition_notes TEXT, tags TEXT, languages TEXT, formats TEXT,
        provenance TEXT, status TEXT NOT NULL DEFAULT 'lead', note TEXT);""")
    return db


def import_catalogue(db, items: list[dict], source: str) -> dict:
    """Merge catalogue rows into leads. Returns counts. Never marks anything usable as evidence."""
    n_in, new, merged = 0, 0, 0
    db.execute("BEGIN")                                     # one transaction: ~24k rows on an SD card
    for it in items:
        if not isinstance(it, dict) or not it.get("title"):
            continue
        n_in += 1
        tkey, notes = _norm_title(it["title"]); key = f"{tkey}|{_norm_author(it.get('author', ''))}"
        link = str(it.get("link") or "")
        host = re.sub(r"^https?://([^/]+).*$", r"\1", link) if link.startswith("http") else (link[:40] or "none")
        prov = {"catalogue": source, "category": it.get("category"), "title_as_listed": it["title"], "link_host": host,
                "link_status": "not followed: third-party file host, permission unverified" if link.startswith("http") else "no link"}
        row = db.execute("SELECT tags, languages, formats, provenance, edition_notes FROM lead WHERE key=?", (key,)).fetchone()
        if row:
            tags = sorted(set(json.loads(row[0])) | {it.get("category")} - {None})
            langs = sorted(set(json.loads(row[1])) | {it.get("language")} - {None})
            fmts = sorted(set(json.loads(row[2])) | set(it.get("formats") or []))
            provs = json.loads(row[3]) + [prov]; ed = sorted(set(json.loads(row[4])) | set(notes))
            db.execute("UPDATE lead SET tags=?, languages=?, formats=?, provenance=?, edition_notes=? WHERE key=?",
                       (json.dumps(tags, ensure_ascii=False), json.dumps(langs), json.dumps(fmts), json.dumps(provs, ensure_ascii=False),
                        json.dumps(ed, ensure_ascii=False), key)); merged += 1
        else:
            db.execute("INSERT INTO lead VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (key, it["title"], it.get("author", ""), json.dumps(notes, ensure_ascii=False),
                        json.dumps([it.get("category")] if it.get("category") else [], ensure_ascii=False),
                        json.dumps([it.get("language")] if it.get("language") else []), json.dumps(sorted(it.get("formats") or [])),
                        json.dumps([prov], ensure_ascii=False), "lead", None)); new += 1
    db.execute("COMMIT")
    return {"rows": n_in, "new_leads": new, "merged_duplicates": merged, "leads_total": db.execute("SELECT count(*) FROM lead").fetchone()[0]}


# ------------------------------------------------------------------ bounded acquisition

def acquire(url: str, dest_dir: Path, manifest_path: Path, meta: dict, *, opener=None) -> dict:
    """Download one file with the pilot caps; records size, SHA-256 and provenance in a local manifest."""
    man = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"files": []}
    fetched = [f for f in man["files"] if not str(f.get("acquired_by", "")).startswith("local import")]   # the owner's own books do not count
    if len(fetched) >= LIMITS["max_files"]:
        raise BookError(f"pilot limit: {LIMITS['max_files']} files already acquired")
    used = sum(f["bytes"] for f in fetched); cap = min(LIMITS["max_file_bytes"], LIMITS["max_total_bytes"] - used)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with (opener or urllib.request.urlopen)(req, timeout=60) as r:
        ctype = r.headers.get("Content-Type", ""); body = r.read(cap + 1)
    if len(body) > cap:
        raise BookError(f"file exceeds the pilot cap ({cap} bytes)")
    if "html" in ctype.lower() and not meta["format"] == "html":
        raise BookError(f"got {ctype!r} instead of a {meta['format']} file (login, challenge or error page)")
    if meta.get("git_blob") and git_blob_sha(body) != meta["git_blob"]:
        raise BookError(f"downloaded bytes are not Git blob {meta['git_blob'][:12]} (LFS pointer, truncated or error body)")
    sha = hashlib.sha256(body).hexdigest(); dest_dir.mkdir(parents=True, exist_ok=True)
    p = dest_dir / f"{meta['book_id']}.{meta['format']}"; p.write_bytes(body)
    rec = dict(meta, url=url, bytes=len(body), file_sha256=sha, content_type=ctype, acquired_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), path=p.name)
    man["files"] = [f for f in man["files"] if f["book_id"] != meta["book_id"]] + [rec]
    manifest_path.write_text(json.dumps(man, ensure_ascii=False, indent=1)); return rec


def git_blob_sha(body: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()


def fork_file(repo: str, ref: str, tree: list[dict], path: str) -> dict:
    """Where one file of a fork's pinned snapshot lives: raw URL at the commit, its Git blob SHA-1 and size (from the tree)."""
    x = next((e for e in tree if e.get("path") == path and e.get("type") == "blob"), None)
    if not x:
        raise BookError(f"{path} is not a blob in {repo}@{ref[:12]}")
    return {"url": f"https://raw.githubusercontent.com/{repo}/{ref}/{urllib.parse.quote(path)}", "git_blob": x["sha"], "git_size": x["size"],
            "repo": repo, "ref": ref, "repo_path": path}


# ------------------------------------------------------------------ TXT

def decode(data: bytes) -> tuple[str, str]:
    for bom, enc in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if data.startswith(bom):
            return data.decode(enc), enc
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    ok = {}
    for enc in ("gb18030", "big5"):                      # Big5 bytes often also "decode" as GB18030 (to nonsense)
        try:
            ok[enc] = data.decode(enc)
        except UnicodeDecodeError:
            continue
    if not ok:
        raise BookError("unknown text encoding (not UTF-8/16, GB18030 or Big5)")
    punct = lambda t: sum(t.count(c) for c in "，。、：；！？「」『』（）《》")   # a correct decode has real CJK punctuation
    enc = max(ok, key=lambda k: (punct(ok[k]), k == "gb18030"))
    return ok[enc], enc


def _strip_gutenberg(lines: list[str]) -> tuple[list[str], bool]:
    s = next((i for i, l in enumerate(lines) if re.match(r"\*\*\*\s*START OF (THE|THIS) PROJECT GUTENBERG", l, re.I)), None)
    e = next((i for i, l in enumerate(lines) if re.match(r"\*\*\*\s*END OF (THE|THIS) PROJECT GUTENBERG", l, re.I)), None)
    if s is None and e is None:
        return lines, False
    return lines[(s + 1 if s is not None else 0):(e if e is not None else len(lines))], True


CHAPTER_RE = re.compile(r"^(CHAPTER|Chapter|BOOK|PART)\b.{0,60}$|^第[一二三四五六七八九十百零〇\d]+[章回节節篇卷].{0,30}$")


def parse_txt(data: bytes) -> dict:
    text, enc = decode(data)
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    lines, stripped = _strip_gutenberg(text.split("\n"))
    norm = "\n".join(l.rstrip() for l in lines).strip("\n") + "\n"
    paras, chapters, off = [], [], 0
    for block in re.split(r"\n\s*\n", norm):
        start = norm.find(block, off); off = start + len(block)
        body = block.strip()
        if not body:
            continue
        joined = re.sub(r"\s*\n\s*", "" if re.search(r"[一-鿿]", body) else " ", body)
        if CHAPTER_RE.match(joined) and len(joined) < 80:
            chapters.append({"title": joined, "first_para": len(paras)})
        paras.append({"loc": {"offset": start, "length": len(block)}, "chapter": max(0, len(chapters) - 1), "text": joined})
    return {"format": "txt", "encoding": enc, "gutenberg_boilerplate_removed": stripped,
            "norm_sha256": hashlib.sha256(norm.encode()).hexdigest(), "norm_text": norm, "chapters": chapters, "paragraphs": paras}


# ------------------------------------------------------------------ EPUB

class _Blocks(html.parser.HTMLParser):
    """Paragraph-level text from XHTML. Character references only; no scripts, no external anything."""
    def __init__(self, img_mark: str | None = None, img_chars: dict | None = None):
        super().__init__(convert_charrefs=True); self.out, self.buf, self.skip, self.tag = [], [], 0, None
        self.img_mark = img_mark                           # opt-in: an inline <img> (a rare character drawn as a picture) leaves this mark
        self.img_chars = img_chars or {}                   # pictures someone has read: image file name -> the character

    def _flush(self):
        t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
        if t:
            self.out.append((self.tag or "p", t))
        self.buf, self.tag = [], None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "title"):
            self.skip += 1
        elif tag in BLOCK:
            self._flush(); self.tag = tag
        elif tag == "br":
            self.buf.append(" ")
        elif tag == "img" and self.img_mark and not self.skip:
            src = posixpath.basename(dict(attrs).get("src") or "")
            self.buf.append(self.img_chars.get(src, self.img_mark))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "title"):
            self.skip = max(0, self.skip - 1)
        elif tag in BLOCK:
            self._flush()

    def handle_data(self, d):
        if not self.skip:
            self.buf.append(d)


def _xml(raw: bytes):
    head = raw[:4096].decode("utf-8", errors="ignore")
    if "<!ENTITY" in head or "<!DOCTYPE" in head and "[" in head.split("<!DOCTYPE", 1)[1].split(">", 1)[0]:
        raise BookError("XML with an internal DTD/entity declarations refused")
    return ET.fromstring(raw)


def _zip_guard(zf: zipfile.ZipFile):
    infos = zf.infolist()
    if len(infos) > LIMITS["zip_members"]:
        raise BookError("too many ZIP members")
    total = 0
    for i in infos:
        n = i.filename
        if n.startswith("/") or ".." in n.split("/") or "\\" in n or ":" in n.split("/")[0]:
            raise BookError(f"unsafe ZIP member name: {n[:60]}")
        if i.flag_bits & 0x1:
            raise BookError("encrypted ZIP member (DRM) refused")
        if i.file_size > LIMITS["zip_member_bytes"]:
            raise BookError(f"ZIP member too large: {n[:60]}")
        if i.compress_size and i.file_size / i.compress_size > LIMITS["zip_ratio"]:
            raise BookError(f"suspicious compression ratio: {n[:60]}")
        total += i.file_size
    if total > LIMITS["zip_total_bytes"]:
        raise BookError("uncompressed EPUB too large")
    names = {i.filename for i in infos}
    if "META-INF/encryption.xml" in names or "META-INF/rights.xml" in names:
        raise BookError("EPUB declares encryption/rights management (DRM) — refused")


def _read(zf, name) -> bytes:
    with zf.open(name) as f:
        b = f.read(LIMITS["zip_member_bytes"] + 1)          # do not trust the header's size
    if len(b) > LIMITS["zip_member_bytes"]:
        raise BookError(f"ZIP member expands beyond the cap: {name[:60]}")
    return b


BOILERPLATE = re.compile(r"PROJECT GUTENBERG|gutenberg\.org/license|Wikisource|维基文库|維基文庫|ws-export|Creative Commons|CC BY-SA|GNU Free Documentation", re.I)


NAV = re.compile(r"^[\s◄►←→«»<>|]*$|^[◄►←→«»]|[◄►←→«»]$|^第[一二三四五六七八九十百零〇\d]+[章回节節篇卷]$|^序例$|^(上一|下一)")
WIKI_LINKS = re.compile(r"^(姊妹计划|姊妹計劃|参阅维基百科|參閱維基百科|閲文言維基大典|阅文言维基大典|版本$|Sister projects|See also)")


def _header_zone(blocks):
    """Wiki-export chapter headers: arrows, neighbouring-chapter labels and sister-project links before the first
    body block (a p/li/blockquote, or any block of >= 40 characters). Navigation is dropped; the longest header block becomes the chapter title."""
    head = 0
    while head < len(blocks) and head < 8 and len(blocks[head][1]) < 40 and blocks[head][0] not in ("p", "li", "blockquote"):
        head += 1
    zone = [b for b in blocks[:head] if not NAV.search(b[1].strip()) and not WIKI_LINKS.match(b[1].strip())]
    body = [b for b in blocks[head:] if not WIKI_LINKS.match(b[1].strip())]
    heads = [x for t, x in zone if t in HEAD] or [x for _, x in zone]
    title = max(heads, key=len) if heads else (body[0][1][:60] if body else "")
    return zone + body, title


def parse_epub(data: bytes, img_mark: str | None = None, img_chars: dict | None = None) -> dict:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise BookError(f"not an EPUB/ZIP: {e}")
    _zip_guard(zf)
    if "mimetype" not in zf.namelist() or _read(zf, "mimetype").strip() != b"application/epub+zip":
        raise BookError("missing or wrong EPUB mimetype")
    cont = _xml(_read(zf, "META-INF/container.xml"))
    rootfile = next((e.get("full-path") for e in cont.iter() if e.tag.endswith("rootfile")), None)
    if not rootfile:
        raise BookError("container.xml has no rootfile")
    opf = _xml(_read(zf, rootfile)); base = posixpath.dirname(rootfile)
    ns = lambda e: e.tag.split("}")[-1]
    meta = {ns(e): (e.text or "").strip() for e in opf.iter() if ns(e) in ("title", "creator", "language", "identifier", "date", "publisher", "rights")}
    items = {e.get("id"): e for e in opf.iter() if ns(e) == "item"}
    spine = [e.get("idref") for e in opf.iter() if ns(e) == "itemref"]
    paras, chapters, skipped = [], [], []
    for si, idref in enumerate(spine):
        it = items.get(idref)
        if it is None or "html" not in (it.get("media-type") or ""):
            continue
        href = posixpath.normpath(posixpath.join(base, it.get("href")))
        if href.startswith("..") or href not in zf.namelist():
            raise BookError(f"spine item outside the package or missing: {href[:60]}")
        raw = _read(zf, href)
        if b"<!ENTITY" in raw[:4096]:
            raise BookError(f"entity declarations in {href[:60]} refused")
        p = _Blocks(img_mark, img_chars); p.feed(raw.decode("utf-8", errors="replace")); p.close(); p._flush()
        blocks = [(t, x) for t, x in p.out]
        text = " ".join(x for _, x in blocks)
        edge = si < 2 or si >= len(spine) - 3                # licence/credits/about pages sit at the ends
        if not blocks or (edge and len(text) < 6000 and BOILERPLATE.search(text)):
            skipped.append({"spine": si, "href": href, "chars": len(text), "why": "empty" if not blocks else "boilerplate (licence/credits/about)"}); continue
        blocks, title = _header_zone(blocks)
        chapters.append({"spine": si, "href": href, "title": title[:120], "first_para": len(paras)})
        for j, (t, x) in enumerate(blocks):
            paras.append({"loc": {"spine": si, "href": href, "para": j}, "chapter": len(chapters) - 1, "text": unicodedata.normalize("NFC", x)})
    st = next((i for i, p in enumerate(paras) if re.search(r"\*\*\*\s*START OF (THE|THIS) PROJECT GUTENBERG", p["text"], re.I)), None)
    en = next((i for i, p in enumerate(paras) if re.search(r"\*\*\*\s*END OF (THE|THIS) PROJECT GUTENBERG", p["text"], re.I)), None)
    if st is not None or en is not None:                        # Gutenberg header/licence inside the spine
        paras = paras[(st + 1 if st is not None else 0):(en if en is not None else len(paras))]
        chapters = [c for c in chapters if any(p["chapter"] == chapters.index(c) for p in paras)]
    if not paras:
        raise BookError("no readable text in the spine")
    norm = "\n\n".join(p["text"] for p in paras)
    return {"format": "epub", "metadata": meta, "spine_items": len(spine), "skipped": skipped, "chapters": chapters, "paragraphs": paras,
            "norm_sha256": hashlib.sha256(norm.encode()).hexdigest()}


# ------------------------------------------------------------------ Markdown (chaptered books, e.g. mdBook src/SUMMARY.md)

MD = {"max_chapter_bytes": 2 * 2**20, "max_book_bytes": 20 * 2**20}
_SUMMARY_LINK = re.compile(r"^\s*(?:[-*+]\s+)?\[([^\]]+)\]\(([^)\s]+\.md)\)\s*$")


def summary_order(summary: str) -> list[dict]:
    """mdBook SUMMARY.md -> [{title, path, part}] in reading order (part = the latest '# ' heading). Never filesystem order."""
    out, part = [], None
    for line in summary.splitlines():
        if line.startswith("# ") and line.strip() != "# Summary":
            part = line[2:].strip(); continue
        m = _SUMMARY_LINK.match(line)
        if m:
            out.append({"title": m.group(1).strip(), "path": urllib.parse.unquote(m.group(2)), "part": part})
    return out


def md_text(md: str) -> list[tuple[str, str]]:
    """Untrusted Markdown/HTML -> [(kind, text)] with kind 'h' (heading) or 'p'. Strips code fences, HTML tags/comments,
    images, link targets, emphasis and list/quote markers; keeps the visible words. Nothing is executed or fetched."""
    md = re.sub(r"<!--.*?-->", "", md, flags=re.S)
    md = re.sub(r"```.*?```", "", md, flags=re.S)
    out, buf = [], []
    def flush():
        txt = " ".join(buf).strip(); buf.clear()
        if txt:
            out.append(("p", txt))
    for raw in md.splitlines():
        line = raw.strip()
        if not line or re.fullmatch(r"[-*_]{3,}", line):
            flush(); continue
        h = re.match(r"^#{1,6}\s+(.*)$", line)
        line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)                    # images
        line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)                # links -> text
        line = re.sub(r"<[^>]+>", "", line)                                      # inline HTML
        line = re.sub(r"^\s*(?:[-*+]|\d+\.|>)\s+", "", line)
        line = re.sub(r"(\*\*|__|\*|_|`)", "", line).strip()
        line = html.unescape(line)
        if h:
            flush()
            if line.lstrip("#").strip():
                out.append(("h", line.lstrip("#").strip()))
            continue
        if line:
            buf.append(line)
    flush()
    joined = []
    for kind, txt in out:                                       # CJK lines in one paragraph join without spaces
        joined.append((kind, re.sub(r"(?<=[一-鿿，。；：！？、“”「」])\s+(?=[一-鿿，。；：！？、“”「」])", "", txt)))
    return joined


def parse_md_book(chapters: list[dict]) -> dict:
    """chapters: [{path, title, part, text}] in SUMMARY order -> book with locations {file, chapter, para}."""
    paras, heads = [], []
    for ch in chapters:
        heads.append({"title": f"{ch.get('part') or ''} {ch['title']}".strip(), "file": ch["path"], "first_para": len(paras)})
        k = 0
        for kind, txt in md_text(ch["text"]):
            paras.append({"loc": {"file": ch["path"], "chapter": ch["title"], "para": k}, "chapter": len(heads) - 1, "text": txt, "kind": kind}); k += 1
    norm = "\n\n".join(p["text"] for p in paras)
    return {"format": "markdown", "chapters": heads, "paragraphs": paras, "norm_sha256": hashlib.sha256(norm.encode()).hexdigest()}


def fetch_md_book(repo: str, commit: str, tree: list[dict], summary_path: str, want, dest: Path, *, opener=None) -> dict:
    """SUMMARY.md + the chapters `want(entry)` selects, each from the pinned commit and verified against its Git blob hash.
    Writes dest/<path> and dest/manifest.json (repo, commit, path, blob, bytes, sha256). Bounded by MD caps."""
    op = opener or urllib.request.urlopen; dest = Path(dest); dest.mkdir(parents=True, exist_ok=True); man = {"repo": repo, "commit": commit, "files": []}
    base = posixpath.dirname(summary_path)
    def get(path):
        x = next((e for e in tree if e.get("path") == path and e.get("type") == "blob"), None)
        if not x:
            raise BookError(f"{path} is not a blob in {repo}@{commit[:12]}")
        if x["size"] > MD["max_chapter_bytes"] or sum(f["bytes"] for f in man["files"]) + x["size"] > MD["max_book_bytes"]:
            raise BookError(f"{path}: Markdown size caps exceeded")
        with op(urllib.request.Request(f"https://raw.githubusercontent.com/{repo}/{commit}/{urllib.parse.quote(path)}", headers={"User-Agent": UA}), timeout=60) as r:
            body = r.read(x["size"] + 1)
        if git_blob_sha(body) != x["sha"]:
            raise BookError(f"{path}: bytes are not Git blob {x['sha'][:12]}")
        f = dest / path; f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(body)
        man["files"].append({"path": path, "git_blob": x["sha"], "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})
        return body.decode("utf-8")
    order = summary_order(get(summary_path))
    picked = [e for e in order if want(e)]
    for e in picked:
        e["path"] = posixpath.normpath(posixpath.join(base, e["path"]))
        if e["path"].startswith(".."):
            raise BookError(f"chapter path escapes the book: {e['path']}")
        e["text"] = get(e["path"])
    man["order"] = [{k: e[k] for k in ("title", "path", "part")} for e in picked]
    (dest / "manifest.json").write_text(json.dumps(man, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"manifest": man, "chapters": picked}


# ------------------------------------------------------------------ PDF (text layer only; scanned files are flagged, not OCRed)

PDF = {"max_pages": 2000, "timeout_s": 180, "mem_bytes": 1536 * 2**20, "cpu_s": 300, "min_page_chars": 30, "text_page_share": 0.6}
_JUNK = re.compile(r"[\ufffd\ue000-\uf8ff]")


def _limited():
    resource.setrlimit(resource.RLIMIT_AS, (PDF["mem_bytes"], PDF["mem_bytes"]))
    resource.setrlimit(resource.RLIMIT_CPU, (PDF["cpu_s"], PDF["cpu_s"]))


def _run(args) -> str:
    r = subprocess.run(args, capture_output=True, timeout=PDF["timeout_s"], preexec_fn=_limited)
    if r.returncode != 0:
        raise BookError(f"{args[0]} failed (rc {r.returncode}): {r.stderr.decode('utf-8', 'replace')[:200]}")
    return r.stdout.decode("utf-8", "replace")


def pdf_paragraphs(pages: list[str]) -> tuple[list[dict], list[dict], dict]:
    """Pure: pdftotext pages -> paragraphs with {page (1-based), para} locations. Drops page numbers and running
    headers/footers (a line repeated on >30% of pages); joins hard-wrapped lines (no space for CJK); a paragraph ends
    at a blank line, or at sentence-final punctuation on a line clearly shorter than the page's typical line."""
    lines = [[l.strip() for l in pg.split("\n")] for pg in pages]
    key = lambda l: re.sub(r"\d+", "#", l)
    freq = {}
    for pg in lines:
        for k in {key(l) for l in pg if l}:
            freq[k] = freq.get(k, 0) + 1
    rep = {k for k, n in freq.items() if len(pages) >= 5 and n > 0.3 * len(pages)}
    paras, chapters, dropped = [], [], {"page_numbers": 0, "running_lines": 0}
    for i, pg in enumerate(lines, 1):
        body = []
        for l in pg:
            if l and re.fullmatch(r"[-–—\s]*[\dⅰ-ⅿⅠ-ⅯivxlcIVXLC]{1,6}[-–—\s]*", l):        # blank lines stay (paragraph breaks)
                dropped["page_numbers"] += 1; continue
            if l and key(l) in rep:
                dropped["running_lines"] += 1; continue
            body.append(l)
        lens = sorted(len(l) for l in body if l) or [0]
        typical = lens[int(0.8 * (len(lens) - 1))]             # ~ a full line (short last lines would drag a median down)
        buf, k = [], 0
        def flush():
            nonlocal buf, k
            text = "".join(buf) if re.search(r"[一-鿿]", "".join(buf)) else " ".join(buf)
            text = re.sub(r"\s+", " ", text).strip()
            buf = []
            if text:
                if (CHAPTER_RE.match(text) or re.fullmatch(r"第[一二三四五六七八九十百零〇\d]+[章讲講篇部分卷].{0,30}", text)) and len(text) < 60:
                    chapters.append({"title": text, "page": i, "first_para": len(paras)})
                paras.append({"loc": {"page": i, "para": k}, "chapter": max(0, len(chapters) - 1), "text": text}); k += 1
        heading = lambda l: len(l) < 40 and bool(CHAPTER_RE.match(l) or re.fullmatch(r"第[一二三四五六七八九十百零〇\d]+[章讲講篇部分卷节節][\s：:]?.{0,30}", l))
        for l in body:
            if not l:
                flush(); continue
            if heading(l):                             # pdftotext emits no blank line around headings: a heading is its own paragraph
                flush(); buf.append(l); flush(); continue
            if buf and not re.search(r"[一-鿿]", l) and buf[-1].endswith("-"):
                buf[-1] = buf[-1][:-1] + l.lstrip(); continue
            buf.append(l)
            if re.search(r"[。！？!?」』”\"）)]$", l) and len(l) < 0.8 * typical:
                flush()
        flush()
    return paras, chapters, dropped


def parse_pdf(data: bytes) -> dict:
    """Text-layer PDF -> paragraphs with page locations, inside a bounded subprocess (time, memory, CPU). Quality is
    measured, not assumed: pages with text, characters per page, CJK share, junk characters. Too few text pages ->
    needs_ocr (scanned); too much junk -> garbled. Either way the book is NOT usable as evidence (to_source refuses)."""
    with tempfile.TemporaryDirectory() as td:
        f = Path(td) / "in.pdf"; f.write_bytes(data)
        info = dict(re.findall(r"^([A-Za-z ]+):\s*(.*)$", _run(["pdfinfo", str(f)]), re.M))
        n = int(info.get("Pages", "0") or 0)
        if info.get("Encrypted", "no").startswith("yes") and "copy:no" in info.get("Encrypted", "").replace(" ", ""):
            raise BookError("PDF is encrypted against text extraction (DRM): not processed")
        if not 0 < n <= PDF["max_pages"]:
            raise BookError(f"PDF has {n} pages (limit {PDF['max_pages']})")
        raw = _run(["pdftotext", "-enc", "UTF-8", "-eol", "unix", str(f), "-"])
    pages = raw.split("\f")[:n] + [""] * max(0, n - len(raw.split("\f")))
    raw_text = unicodedata.normalize("NFC", "".join(pages))
    chars = [len(re.sub(r"\s", "", p)) for p in pages]
    text_pages = sum(c >= PDF["min_page_chars"] for c in chars)
    nonspace = re.sub(r"\s", "", raw_text)
    junk = len(_JUNK.findall(nonspace)) / max(1, len(nonspace))
    cjk = len(re.findall(r"[一-鿿]", nonspace)) / max(1, len(nonspace))
    status = "needs_ocr" if text_pages < PDF["text_page_share"] * n else "garbled" if junk > 0.02 else "text"
    paras, chapters, dropped = pdf_paragraphs([unicodedata.normalize("NFC", p) for p in pages]) if status == "text" else ([], [], {})
    norm = "\n\n".join(p["text"] for p in paras)
    return {"format": "pdf", "pdf_text_status": status, "pdf_info": {k: info.get(k) for k in ("Title", "Author", "Creator", "Producer", "CreationDate", "Pages", "Encrypted", "Page size")},
            "quality": {"pages": n, "pages_with_text": text_pages, "median_chars_per_page": statistics.median(chars) if chars else 0,
                        "cjk_share": round(cjk, 3), "junk_share": round(junk, 4), "dropped": dropped},
            "norm_sha256": hashlib.sha256(norm.encode()).hexdigest(), "chapters": chapters, "paragraphs": paras}


def parse(path: Path, *, img_mark: str | None = None, img_chars: dict | None = None) -> dict:
    data = Path(path).read_bytes(); suf = Path(path).suffix.lower()
    b = parse_epub(data, img_mark, img_chars) if suf == ".epub" else parse_pdf(data) if suf == ".pdf" else parse_txt(data)
    b["file_sha256"] = hashlib.sha256(data).hexdigest(); b["bytes"] = len(data)
    return b


def apply_headings(b: dict, headings: list[str] | None) -> dict:
    """Chapter starts for a plain-text book whose headings CHAPTER_RE cannot see ('THE SOUTH-SEA BUBBLE.', 'LECTURE I.'):
    the LAST paragraph whose whole text is a listed heading (earlier ones are table-of-contents lines). The list is
    written by someone who read the book, in the body's exact spelling. Paragraphs are untouched; only b['chapters']
    gains entries, so recorded paragraph numbers stay valid."""
    if not headings or b.get("format") != "txt":
        return b
    ps = b["paragraphs"]
    have = {c["first_para"] for c in b.get("chapters") or []}
    last = {p["text"]: k for k, p in enumerate(ps) if p["text"] in set(headings)}
    for t, k in last.items():
        if k not in have:
            b["chapters"].append({"title": t, "first_para": k})
    b["chapters"].sort(key=lambda c: c["first_para"])
    return b


def select_sections(b: dict, sections: dict | None) -> dict:
    """Keep only the labelled sections of each chapter, e.g. the human translation (【译文】) of an edition that prints
    original text, notes and translation (【原文】/【注释】/【译文】). Inside a chapter, a paragraph whose whole text is a
    `keep` label opens a kept section and one that is a `drop` label closes it; the labels themselves are not kept, and
    the chapter's title paragraph stays. A spine file that opens on a label (an EPUB chapter split across files) continues
    the chapter before it. Chapters left with only a title (contents pages, volume covers) are removed.
    The words of the kept paragraphs are untouched; paragraph numbers are those of the selected view."""
    if not sections:
        return b
    keep, drop = set(sections.get("keep") or []), set(sections.get("drop") or [])
    ps, chs = b["paragraphs"], b.get("chapters") or []
    starts = {c["first_para"]: c for c in chs}
    groups, on = [], False                                  # [(chapter, [paragraphs], kept body count)]
    for k, p in enumerate(ps):
        t = p["text"].strip()
        cont = k in starts and starts[k].get("title", "").strip() in keep | drop    # a split file that opens on a label continues its chapter
        if (k in starts and not cont) or not groups:
            c = starts.get(k) or {"title": ""}
            groups.append([c, [], 0]); on = False
            if t and t == c.get("title", "").strip():
                groups[-1][1].append(p); continue
        if t in keep:
            on = True
        elif t in drop:
            on = False
        elif on:
            groups[-1][1].append(p); groups[-1][2] += 1
    out, chapters = [], []
    for c, kept, body in groups:
        if not body:
            continue
        chapters.append(dict(c, first_para=len(out)))
        out += [dict(p, chapter=len(chapters) - 1) for p in kept]
    b["chapters"], b["paragraphs"] = chapters, out
    b["sections"] = {"keep": sorted(keep), "drop": sorted(drop), "paragraphs_before": len(ps), "paragraphs_kept": len(out)}
    return b


def load(path: Path, e: dict | None = None) -> dict:
    """A library book as the column reads it: the file parsed, then the library entry's view applied (picture-character
    mark, kept sections, plain-text headings). Every reader of a library book goes through here so paragraph numbers agree."""
    v = (e or {}).get("view") or {}
    b = parse(path, img_mark=v.get("img_mark"), img_chars=v.get("img_chars"))
    b["img_mark"] = v.get("img_mark")
    select_sections(b, v.get("sections"))
    return apply_headings(b, (e or {}).get("headings"))


# ------------------------------------------------------------------ local inbox (files the owner downloaded by hand)

BOOK_EXT = (".epub", ".pdf", ".txt", ".mobi", ".azw3")
ARCHIVE_EXT = (".zip", ".7z", ".rar")


def _norm(t: str) -> str:
    return re.sub(r"[\s\W_]+", "", t2s(t or "")).lower()


def file_meta(path: Path) -> dict:
    """Title/author/publisher as the file states them (EPUB OPF, PDF info). Data, not a verified edition."""
    suf = path.suffix.lower()
    try:
        if suf == ".epub":
            zf = zipfile.ZipFile(path); _zip_guard(zf)
            cont = _xml(_read(zf, "META-INF/container.xml"))
            rootfile = next((e.get("full-path") for e in cont.iter() if e.tag.endswith("rootfile")), None)
            opf = _xml(_read(zf, rootfile)); ns = lambda e: e.tag.split("}")[-1]
            m = {}
            for e in opf.iter():
                if ns(e) in ("title", "creator", "publisher", "date", "language") and (e.text or "").strip():
                    m.setdefault(ns(e), (e.text or "").strip())
            return m
        if suf == ".pdf":
            out = _run(["pdfinfo", str(path)])
            return {k.lower(): v.strip() for k, v in (l.split(":", 1) for l in out.splitlines() if ":" in l) if k in ("Title", "Author", "Producer", "Pages")}
    except Exception as x:
        return {"error": f"{type(x).__name__}: {x}"[:200]}
    return {}


def _extract_archive(path: Path, dest: Path) -> list[Path]:
    """Book files out of one archive, size-capped and path-checked; the archive itself is left where it is."""
    dest.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() == ".zip":
        zf = zipfile.ZipFile(path); _zip_guard(zf)
        got = []
        for i in zf.infolist():
            if i.is_dir() or not i.filename.lower().endswith(BOOK_EXT):
                continue
            q = dest / Path(i.filename).name
            q.write_bytes(_read(zf, i.filename)); got.append(q)
        return got
    listing = _run(["7z", "l", "-slt", "-ba", str(path)])                  # .7z / .rar: list first, check names and sizes
    names, total = [], 0
    for block in listing.split("\n\n"):
        f = dict(l.split(" = ", 1) for l in block.splitlines() if " = " in l)
        n = f.get("Path", "")
        if not n or f.get("Folder") == "+":
            continue
        if n.startswith("/") or ".." in n.replace("\\", "/").split("/"):
            raise BookError(f"unsafe archive member name: {n[:60]}")
        if f.get("Encrypted") == "+":
            raise BookError("encrypted archive member (password needed)")
        size = int(f.get("Size") or 0); total += size
        if size > LIMITS["zip_member_bytes"] or total > LIMITS["zip_total_bytes"]:
            raise BookError("archive expands beyond the caps")
        if n.lower().endswith(BOOK_EXT):
            names.append(n)
    if names:
        _run(["7z", "e", "-y", f"-o{dest}", str(path)] + names)
    return [dest / Path(n).name for n in names if (dest / Path(n).name).exists()]


def scan_inbox(folder: Path, work: Path, manifest_path: Path, library: list[dict]) -> list[dict]:
    """What is in the owner's download folder: each book file (archives are listed, then their book files extracted into
    `work`; originals untouched), its SHA-256, what the file says about itself, and whether the library already has it
    (same bytes = acquired; same normalised title = possible duplicate, to be checked by reading)."""
    man = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"files": []}
    by_sha = {f["file_sha256"]: f["book_id"] for f in man["files"] if f.get("file_sha256")}
    by_title = {}
    for e in library:
        by_title.setdefault(_norm(e.get("title", "")), []).append(e["book_id"])
    rows = []
    for x in sorted(Path(folder).iterdir()):
        if not x.is_file():
            continue
        files, origin = [], None
        if x.suffix.lower() in ARCHIVE_EXT:
            try:
                files = _extract_archive(x, work / hashlib.sha256(x.read_bytes()).hexdigest()[:12]); origin = x.name
            except Exception as err:
                rows.append({"file": x.name, "status": "archive_error", "reason": f"{type(err).__name__}: {err}"[:200]}); continue
            if not files:
                rows.append({"file": x.name, "status": "archive_without_books"}); continue
        elif x.suffix.lower() in BOOK_EXT:
            files = [x]
        else:
            continue
        for f in files:
            data = f.read_bytes(); sha = hashlib.sha256(data).hexdigest(); m = file_meta(f)
            title = re.split(r"[（(【\[]", m.get("title") or f.stem)[0]
            dup = [b for t, ids in by_title.items() if t and (t in _norm(title) or _norm(title) in t) for b in ids] if _norm(title) else []
            rows.append({"file": f.name, "path": str(f), "from_archive": origin, "bytes": len(data), "sha256": sha, "format": f.suffix.lower().lstrip("."),
                         "file_says": m, "status": "acquired" if sha in by_sha else "possible_duplicate" if dup else "new",
                         "book_id": by_sha.get(sha), "same_title_in_library": sorted(set(dup))})
    return rows


def import_local(path: Path, dest_dir: Path, manifest_path: Path, meta: dict) -> dict:
    """A file the owner downloaded by hand -> the book store, under the same caps and manifest as downloads."""
    man = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"files": []}
    data = Path(path).read_bytes(); sha = hashlib.sha256(data).hexdigest()
    other = next((f for f in man["files"] if f.get("file_sha256") == sha and f["book_id"] != meta["book_id"]), None)
    if other:
        raise BookError(f"the same file is already acquired as {other['book_id']}")
    if len(data) > LIMITS["local_file_bytes"]:            # the owner's own files (2026-11-10): image-heavy multi-volume EPUBs run 50-100 MB
        raise BookError("file exceeds the per-file cap for local imports")
    fmt = Path(path).suffix.lower().lstrip("."); dest_dir.mkdir(parents=True, exist_ok=True)
    p = dest_dir / f"{meta['book_id']}.{fmt}"; p.write_bytes(data)
    rec = dict(meta, format=fmt, bytes=len(data), file_sha256=sha, original_name=Path(path).name, acquired_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               path=p.name, acquired_by="local import (owner download)")
    man["files"] = [f for f in man["files"] if f["book_id"] != meta["book_id"]] + [rec]
    manifest_path.write_text(json.dumps(man, ensure_ascii=False, indent=1)); return rec


# ------------------------------------------------------------------ book -> evidence source

def locator(book: dict, loc: dict) -> str:
    if "spine" in loc:
        ch = next((c for c in reversed(book["chapters"]) if c["spine"] <= loc["spine"]), None)
        return f"EPUB spine {loc['spine']} ({loc['href']}{', ' + ch['title'][:40] if ch else ''}), paragraph {loc['para']}"
    if "file" in loc:
        return f"Markdown {loc['file']} (chapter {loc['chapter']}), paragraph {loc['para']}"
    if "page" in loc:
        ch = next((c for c in reversed(book["chapters"]) if c["first_para"] <= next((k for k, p in enumerate(book["paragraphs"]) if p["loc"] == loc), 0)), None)
        return f"PDF page {loc['page']} (1-based file page index; printed page labels not verified), paragraph {loc['para']}" + (f", {ch['title'][:40]}" if ch else "")
    return f"TXT offset {loc['offset']}+{loc['length']} (normalised text sha256 {book['norm_sha256'][:12]})"


def to_source(book: dict, sid: str, cache: Path, src_meta: dict, *, cjk: bool) -> dict:
    """Write the book text as a cache source + a location map. Status becomes evidence_usable only when the caller
    has verified the edition (src_meta['verified'] is True) and every must_contain marker is present."""
    paras = [evidence.clean(p["text"]).strip() for p in book["paragraphs"]]
    text = "\n\n".join(paras); sep = 0 if cjk else 1
    lmap, off = [], 0
    for p, t in zip(book["paragraphs"], paras):
        n = len(evidence.normalise(t, cjk))
        lmap.append({"start": off, "end": off + n, "loc": p["loc"]}); off += n + sep
    assert len(evidence.normalise(text, cjk)) == max(0, off - sep), "location map out of step with the normalised text"
    missing = [m for m in src_meta.get("must_contain", []) if m not in re.sub(r"\s+", " ", text)]
    status = "evidence_usable" if src_meta.get("verified") and not missing else ("extractable" if missing else "unverified")
    if book.get("format") == "pdf" and book.get("pdf_text_status") != "text":
        status = book.get("pdf_text_status") or "needs_ocr"                  # scanned/garbled PDFs are never evidence
    sha = hashlib.sha256(text.encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"{sid}.txt").write_text(text, encoding="utf-8")
    meta = {k: v for k, v in src_meta.items() if k != "verified"} | {
        "source_id": sid, "status": status, "missing_markers": missing, "text_sha256": sha, "cjk": cjk, "adapter": "book_file",
        "file_sha256": book["file_sha256"], "format": book["format"], "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    (cache / f"{sid}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    (cache / f"{sid}.locmap.json").write_text(json.dumps({"text_sha256": sha, "cjk": cjk, "map": lmap}, ensure_ascii=False), encoding="utf-8")
    return meta


def book_location(cache: Path, sid: str, offset: int) -> dict | None:
    """Map an evidence offset (normalised text) back to the book location."""
    m = json.loads((cache / f"{sid}.locmap.json").read_text(encoding="utf-8"))
    return next((x["loc"] for x in m["map"] if x["start"] <= offset < x["end"]), None)
