"""DITA parsing: maps, conref, keyref, filters, links. Pure functions over a `read(path) -> bytes` callable."""
from __future__ import annotations

import hashlib
import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from lxml import etree

DOC_TYPES = {"concept", "task", "reference", "troubleshooting", "topic"}
Reader = Callable[[str], bytes]


class DitaError(Exception):
    pass


def parse(data: bytes, path: str) -> etree._Element:
    try:  # no DTD loading, no entities, no network: raw files are untrusted input
        return etree.fromstring(data, etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, remove_comments=True))
    except etree.XMLSyntaxError as e:
        raise DitaError(f"bad XML in {path}: {e.msg}") from e


def norm(base: str, href: str) -> str:
    p = posixpath.normpath(posixpath.join(posixpath.dirname(base), href))
    if p.startswith(("..", "/")):
        raise DitaError(f"link leaves the raw folder: {href}")
    return p


@dataclass
class DitaMap:
    path: str
    title: str
    release: str
    keys: dict[str, dict]
    topics: list[tuple[str, list[str]]]          # (path, breadcrumb)
    related: list[tuple[str, str]]
    filters: list[tuple[str, str]] = field(default_factory=list)


def text_of(el) -> str:
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip() if el is not None else ""


def read_map(path: str, read: Reader) -> DitaMap:
    root = parse(read(path), path)
    rel = root.xpath("string(topicmeta/othermeta[@name='release']/@content)")
    keys, topics, related = {}, [], []
    for k in root.iter("keydef"):
        for name in (k.get("keys") or "").split():
            keys.setdefault(name, {"text": text_of(k.find("topicmeta/keywords/keyword")),
                                   "href": norm(path, k.get("href")) if k.get("href") else None})

    def walk(el, crumb):
        for c in el:
            if c.tag == "topicref" and c.get("href"):
                p = norm(path, c.get("href").split("#")[0])
                topics.append((p, crumb))
                walk(c, crumb + [posixpath.basename(p)])
            elif c.tag in ("topichead", "topicgroup"):
                walk(c, crumb + ([c.get("navtitle")] if c.get("navtitle") else []))

    walk(root, [])
    for row in root.iter("relrow"):
        cells = [[norm(path, t.get("href")) for t in cell.iter("topicref")] for cell in row.iter("relcell")]
        related += [(a, b) for i, x in enumerate(cells) for y in cells[i + 1:] for a in x for b in y]
    return DitaMap(path, text_of(root.find("title")), rel, keys, topics, related)


def read_ditaval(path: str, read: Reader) -> list[tuple[str, str]]:
    return [(p.get("att"), p.get("val")) for p in parse(read(path), path).iter("prop") if p.get("action") == "exclude"]


def resolve(path: str, m: DitaMap, read: Reader) -> tuple[etree._Element, set[str]]:
    """Returns the topic with reuse filled in and filtered content removed, plus every file it depended on."""
    deps = {path}
    root = parse(read(path), path)
    if root.tag not in DOC_TYPES:
        raise DitaError(f"unknown topic type <{root.tag}> in {path}")
    for _ in range(5):  # reused content can itself reuse content
        refs = [e for e in root.iter(etree.Element) if e.get("conref") or e.get("conkeyref")]
        if not refs:
            break
        for e in refs:
            if ck := e.get("conkeyref"):
                key, _, eid = ck.partition("/")
                target = (m.keys.get(key) or {}).get("href")
                if not target:
                    raise DitaError(f"unknown key '{key}' in {path}")
            else:
                href, _, frag = e.get("conref").partition("#")
                target, eid = (norm(path, href) if href else path), frag.split("/")[-1]
            deps.add(target)
            hit = parse(read(target), target).xpath("//*[@id=$i]", i=eid)
            if not hit:
                raise DitaError(f"conref target '{eid}' not found in {target} (from {path})")
            new, tail = hit[0], e.tail
            new.attrib.pop("id", None)
            new.tail = tail
            e.getparent().replace(e, new)
    else:
        raise DitaError(f"conref loop in {path}")
    for e in list(root.iter(etree.Element)):
        if k := e.get("keyref"):
            if k not in m.keys:
                raise DitaError(f"unknown key '{k}' in {path}")
            if not text_of(e):
                e.text = m.keys[k]["text"]
    for att, val in m.filters:
        for e in root.xpath(f"//*[@{att}]"):
            if set((e.get(att) or "").split()) <= {val} and e.getparent() is not None:
                prev, parent = e.getprevious(), e.getparent()
                if e.tail:  # keep the text that follows the removed element
                    if prev is not None:
                        prev.tail = (prev.tail or "") + e.tail
                    else:
                        parent.text = (parent.text or "") + e.tail
                parent.remove(e)
    return root, deps


def blocks(root) -> list[dict]:
    """Flat list of {kind, text}. Steps and tables become single blocks so chunking can keep them whole."""
    out: list[dict] = []

    def add(kind, text):
        if text:
            out.append({"kind": kind, "text": text})

    def visit(el):
        t = el.tag
        if not isinstance(t, str) or t in ("title", "prolog"):
            return
        if t in ("steps", "steps-unordered"):
            add("steps", "\n".join(f"{i}. {text_of(s)}" for i, s in enumerate(el.iter("step"), 1)))
        elif t in ("simpletable", "table"):
            rows = [[text_of(c) for c in r if c.tag in ("stentry", "entry")] for r in el.iter("sthead", "strow", "row")]
            add("table", "\n".join(" | ".join(r) for r in rows))
        elif t in ("ul", "ol"):
            add("list", "\n".join(f"- {text_of(li)}" for li in el.iter("li")))
        elif t == "note":
            add("note", f"Note: {text_of(el)}")
        elif t in ("p", "shortdesc", "codeblock"):
            add("text", text_of(el))
        else:
            if el.find("title") is not None and el is not root:
                add("heading", text_of(el.find("title")))
            for c in el:
                visit(c)

    visit(root)
    return out


def topic_row(root, path: str, m: DitaMap) -> dict:
    meta = {o.get("name"): o.get("content") for o in root.iter("othermeta")}
    deps = [[text_of(c) for c in r] for t in root.iter("simpletable") if t.get("outputclass") == "dependencies" for r in t.iter("strow")]
    b = blocks(root)
    body = f"{root.tag}|{text_of(root.find('title'))}|{b}|{sorted(meta.items())}"
    return {"source": path, "doc_type": "concept" if root.tag == "topic" else root.tag, "title": text_of(root.find("title")), "blocks": b,
            "error_code": meta.get("error-code", ""), "component": meta.get("component", ""), "dependencies": deps,
            "content_hash": hashlib.sha256(body.encode()).hexdigest()[:16]}
