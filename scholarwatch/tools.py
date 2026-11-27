"""Tools the agent can call. Each one checks Policy first and logs to the trace.

Sources: `ArxivSource` (live arXiv API, 3 s between requests per arXiv's terms) and
`FixtureSource` (offline JSON feed + local PDFs, for tests and key-free demos).
"""
from __future__ import annotations

import json
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from .policy import Policy, PolicyViolation

ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
USER_AGENT = "ScholarWatch/0.1 (research-reading agent; hackathon project)"


@dataclass
class Paper:
    arxiv_id: str
    title: str
    abstract: str
    authors: list[str]
    published: str
    pdf_url: str
    doi: str = ""
    withdrawn: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def base_id(self) -> str:
        return re.sub(r"v\d+$", "", self.arxiv_id)


class ToolError(Exception):
    """A tool failed in a way the agent should record and skip, not crash on."""


def _http_get(url: str, policy: Policy, tracer, max_bytes: int, tries: int = 3) -> tuple[bytes, str]:
    policy.check_url(url)
    delay = 3.0
    for attempt in range(1, tries + 1):
        policy.checkpoint()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                ctype = r.headers.get("content-type", "")
                data = r.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise PolicyViolation(f"response larger than {max_bytes} bytes")
                tracer.log("http_get", url=url, status=r.status, bytes=len(data), content_type=ctype)
                return data, ctype
        except urllib.error.HTTPError as e:
            tracer.log("http_error", url=url, status=e.code, attempt=attempt)
            if e.code in (429, 503) and attempt < tries:
                wait = float(e.headers.get("Retry-After") or delay)
                time.sleep(min(wait, 30))
                delay *= 2
                continue
            raise ToolError(f"HTTP {e.code} for {url}") from e
        except urllib.error.URLError as e:
            tracer.log("http_error", url=url, error=str(e.reason), attempt=attempt)
            if attempt < tries:
                time.sleep(delay)
                delay *= 2
                continue
            raise ToolError(f"network error for {url}: {e.reason}") from e
    raise ToolError(f"gave up on {url}")


def parse_atom(xml_bytes: bytes) -> list[Paper]:
    root = ET.fromstring(xml_bytes)
    out = []
    for e in root.findall("a:entry", ATOM):
        raw_id = (e.findtext("a:id", "", ATOM) or "").rsplit("/abs/", 1)[-1]
        if not raw_id:
            continue
        pdf = next((l.get("href") for l in e.findall("a:link", ATOM) if l.get("title") == "pdf"), "")
        comment = e.findtext("arxiv:comment", "", ATOM) or ""
        out.append(Paper(
            arxiv_id=raw_id,
            title=" ".join((e.findtext("a:title", "", ATOM) or "").split()),
            abstract=" ".join((e.findtext("a:summary", "", ATOM) or "").split()),
            authors=[a.findtext("a:name", "", ATOM) for a in e.findall("a:author", ATOM)],
            published=(e.findtext("a:published", "", ATOM) or "")[:10],
            pdf_url=(pdf or f"https://arxiv.org/pdf/{raw_id}").replace("http://", "https://"),
            doi=e.findtext("arxiv:doi", "", ATOM) or "",
            withdrawn=bool(re.search(r"\bwithdrawn\b", comment + " " + (e.findtext("a:summary", "", ATOM) or "")[:200], re.I)),
        ))
    return out


class ArxivSource:
    API = "https://export.arxiv.org/api/query"

    def __init__(self, policy: Policy, tracer):
        self.policy, self.tracer = policy, tracer
        self._last = 0.0

    def _pace(self):
        wait = 3.0 - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def search(self, query: str, max_results: int) -> list[Paper]:
        self._pace()
        qs = urllib.parse.urlencode({"search_query": query, "start": 0, "max_results": max_results,
                                     "sortBy": "submittedDate", "sortOrder": "descending"})
        data, _ = _http_get(f"{self.API}?{qs}", self.policy, self.tracer, 5_000_000)
        try:
            return parse_atom(data)
        except ET.ParseError as e:
            raise ToolError(f"arXiv feed is not valid XML: {e}") from e

    def fetch_pdf(self, paper: Paper) -> bytes:
        self._pace()
        data, ctype = _http_get(paper.pdf_url, self.policy, self.tracer, self.policy.budget.max_pdf_bytes)
        return check_pdf(data, ctype)


class FixtureSource:
    """Offline source: fixtures/feed.json maps topic slug -> list of papers; PDFs in fixtures/pdfs/."""

    def __init__(self, root: Path, policy: Policy, tracer):
        self.root, self.policy, self.tracer = Path(root), policy, tracer
        self.feed = json.loads((self.root / "feed.json").read_text(encoding="utf-8"))

    def search(self, query: str, max_results: int, slug: str = "") -> list[Paper]:
        self.policy.checkpoint()
        items = self.feed.get(slug, [])
        if isinstance(items, dict) and items.get("error"):
            self.tracer.log("http_error", source="fixture", slug=slug, status=items["error"])
            raise ToolError(f"fixture error {items['error']} for {slug}")
        papers = [Paper(**{k: v for k, v in it.items() if k in Paper.__dataclass_fields__}) for it in items][:max_results]
        self.tracer.log("fixture_search", slug=slug, n=len(papers))
        return papers

    def fetch_pdf(self, paper: Paper) -> bytes:
        self.policy.checkpoint()
        self.policy.check_url(paper.pdf_url)
        name = paper.extra.get("fixture_pdf") or f"{paper.base_id.replace('/', '_')}.pdf"
        path = self.root / "pdfs" / name
        if not path.exists():
            raise ToolError(f"fixture PDF missing: {name}")
        data = path.read_bytes()
        self.policy.check_pdf_size(len(data))
        self.tracer.log("fixture_pdf", name=name, bytes=len(data))
        return check_pdf(data, "application/pdf" if data[:5] == b"%PDF-" else "text/html")


def check_pdf(data: bytes, ctype: str) -> bytes:
    if not data:
        raise ToolError("empty PDF (0 bytes)")
    if not data.startswith(b"%PDF-"):
        raise ToolError(f"not a PDF (content-type {ctype or 'unknown'}, starts {data[:15]!r})")
    return data


def extract_pages(pdf: bytes, max_pages: int = 30) -> list[str]:
    import pymupdf
    try:
        doc = pymupdf.open(stream=pdf, filetype="pdf")
    except Exception as e:
        raise ToolError(f"cannot open PDF: {e}") from e
    pages = [str(doc[i].get_text("text")) for i in range(min(len(doc), max_pages))]
    if not any(p.strip() for p in pages):
        raise ToolError("PDF has no extractable text (scanned?)")
    return pages


class Library:
    """workspace/library/<topic>/<id>/{paper.pdf,note.md,meta.json} + refs.bib + seen.json."""

    def __init__(self, workspace: Path, policy: Policy, tracer):
        self.root = policy.check_write(Path(workspace) / "library")
        self.root.mkdir(parents=True, exist_ok=True)
        self.policy, self.tracer = policy, tracer
        self.seen_path = self.root / "seen.json"
        self.seen = json.loads(self.seen_path.read_text()) if self.seen_path.exists() else {}

    def is_seen(self, p: Paper) -> str:
        key = p.base_id
        if key in self.seen:
            return f"already filed as {self.seen[key]}"
        if p.doi and any(v.get("doi") == p.doi for v in self._metas()):
            return f"same DOI already filed ({p.doi})"
        return ""

    def _metas(self):
        for m in self.root.glob("*/*/meta.json"):
            try:
                yield json.loads(m.read_text())
            except Exception:
                continue

    def file(self, topic: str, p: Paper, pdf: bytes, note_md: str, meta: dict) -> Path:
        self.policy.charge_paper()
        d = self.policy.check_write(self.root / topic / p.base_id.replace("/", "_"))
        d.mkdir(parents=True, exist_ok=True)
        (d / "paper.pdf").write_bytes(pdf)
        (d / "note.md").write_text(note_md, encoding="utf-8")
        (d / "meta.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
        self.seen[p.base_id] = str(d.relative_to(self.root))
        self.seen_path.write_text(json.dumps(self.seen, indent=2))
        with (self.root / "refs.bib").open("a", encoding="utf-8") as f:
            f.write(bibtex(p) + "\n")
        self.tracer.log("filed", topic=topic, arxiv_id=p.arxiv_id, path=str(d.relative_to(self.root)))
        return d

    def move_to_trash(self, path: Path):
        src = self.policy.check_write(path)
        dst = self.policy.check_write(self.root.parent / ".trash" / f"{int(time.time())}_{src.name}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        self.tracer.log("trashed", src=str(src), dst=str(dst))


def bibtex(p: Paper) -> str:
    first = (p.authors[0].split()[-1] if p.authors else "anon").lower()
    first = re.sub(r"[^a-z]", "", first) or "anon"
    key = f"{first}{p.published[:4]}_{p.base_id.replace('.', '').replace('/', '')}"
    title = p.title.replace("{", "").replace("}", "")
    lines = [f"@misc{{{key},", f"  title = {{{title}}},", f"  author = {{{' and '.join(p.authors)}}},",
             f"  year = {{{p.published[:4]}}},", f"  eprint = {{{p.base_id}}},", "  archivePrefix = {arXiv},"]
    if p.doi:
        lines.append(f"  doi = {{{p.doi}}},")
    return "\n".join(lines) + "\n}"
