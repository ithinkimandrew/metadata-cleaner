"""Office document cleaners.

* OOXML (Word/Excel/PowerPoint, incl. macro-enabled & templates) and
  OpenDocument: direct ZIP + XML byte-level manipulation. Untouched parts are
  copied byte-for-byte, so formatting, macros and embedded objects survive.
* Legacy OLE2 (.doc/.xls/.ppt): property-set streams are overwritten in place
  with a valid, empty property set of identical size.
"""

from __future__ import annotations

import io
import os
import posixpath
import re
import struct
import uuid
import xml.etree.ElementTree as ET
import zipfile
from urllib.parse import unquote

from .base import CleanOptions, SkipFile, ValidationError, atomic_replace_with, atomic_write_bytes, read_bytes
from .media_and_other import strip_image_bytes

OOXML_EXTS = {".docx", ".xlsx", ".pptx", ".docm", ".xlsm", ".pptm", ".dotx", ".xltx", ".potx",
              ".dotm", ".xltm", ".potm", ".ppsx", ".ppsm", ".xlam", ".vsdx"}
ODF_EXTS = {".odt", ".ods", ".odp", ".odg", ".ott", ".ots", ".otp"}
OLE_EXTS = {".doc", ".xls", ".ppt", ".dot", ".xlt", ".pot", ".pps", ".msg", ".vsd", ".pub"}

ZIP_EPOCH = (2000, 1, 1, 0, 0, 0)
REL_NS = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NEUTRAL_DT = b"2000-01-01T00:00:00.00"

CORE_XML = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
            b'<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            b'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            b'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
            b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"></cp:coreProperties>')
APP_XML = (b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
           b'<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
           b'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"></Properties>')

_ATTR_VAL = rb'\s*=\s*(?:"[^"]*"|\'[^\']*\')'
_RE_TAG = re.compile(rb"<(?:[^>\"']|\"[^\"]*\"|'[^']*')*>")
_RE_COMMENT = re.compile(rb"<!--.*?-->", re.S)
# processing instructions other than the XML declaration / mso-application hint
_RE_PI = re.compile(rb"<\?(?!xml[\s?]|mso-application\b)[\w.:-]+(?:\s(?:(?!\?>).)*)?\?>", re.S)
_TAGBODY = rb"(?:[^>\"']|\"[^\"]*\"|'[^']*')*"

W_NS = b"http://schemas.openxmlformats.org/wordprocessingml/2006/main"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _xml_ok(data: bytes) -> bool:
    try:
        ET.fromstring(data)
        return True
    except Exception:
        return False


def _prefix_for(data: bytes, ns: bytes) -> bytes | None:
    m = re.search(rb'xmlns:([\w.-]+)\s*=\s*["\']' + re.escape(ns) + rb'["\']', data[:8192] if len(data) > 8192 else data)
    if m is None:
        m = re.search(rb'xmlns:([\w.-]+)\s*=\s*["\']' + re.escape(ns) + rb'["\']', data)
    return m.group(1) if m else None


def _sub_in_tags_multi(data: bytes, attr_regexes: list[tuple[re.Pattern, bytes]]) -> tuple[bytes, list[int]]:
    """Apply attribute substitutions only inside start tags (single pass).

    Returns the new data and a per-regex substitution count.
    """
    counts = [0] * len(attr_regexes)
    # fast path: skip the tag walk if none of the patterns can match anywhere
    if not any(rx.search(data) for rx, _ in attr_regexes):
        return data, counts

    def fix(m: re.Match) -> bytes:
        tag = m.group(0)
        if tag.startswith((b"<?", b"<!")) or b"=" not in tag:
            return tag
        for idx, (rx, rep) in enumerate(attr_regexes):
            tag, k = rx.subn(rep, tag)
            counts[idx] += k
        return tag
    return _RE_TAG.sub(fix, data), counts


def _sub_in_tags(data: bytes, attr_regexes: list[tuple[re.Pattern, bytes]]) -> tuple[bytes, int]:
    data, counts = _sub_in_tags_multi(data, attr_regexes)
    return data, sum(counts)


def _remove_elements(data: bytes, qname: bytes) -> tuple[bytes, int]:
    q = re.escape(qname)
    data, a = re.subn(rb"<" + q + rb"\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>", b"", data)
    data, b = re.subn(rb"<" + q + rb"\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?(?<!/)>.*?</" + q + rb"\s*>", b"", data, flags=re.S)
    return data, a + b


def _resolve_target(rels_name: str, target: str) -> str:
    """Resolve a relationship target to a zip part name."""
    target = target.split("#", 1)[0]
    if target.startswith("/"):
        return target.lstrip("/")
    # foo/_rels/bar.xml.rels -> source dir foo/
    src_dir = posixpath.dirname(posixpath.dirname(rels_name))
    if not target:
        return ""
    return posixpath.normpath(posixpath.join(src_dir, target)).lstrip("/")


def _norm(name: str) -> str:
    return name.lower()


# --------------------------------------------------------------------------
# OOXML
# --------------------------------------------------------------------------

_OOXML_REMOVE_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^docprops/custom\.xml$"), "Custom document properties (docProps/custom.xml)"),
    (re.compile(r"^docprops/thumbnail\.[^/]+$"), "Document thumbnail preview"),
    (re.compile(r"^word/people\.xml$"), "Word author/co-author identities (people.xml)"),
    (re.compile(r"^customxml/"), "Custom XML data parts (customXml: SharePoint/3rd-party/AI metadata)"),
    (re.compile(r"^docmetadata/"), "Sensitivity label / tenant metadata (docMetadata)"),
    (re.compile(r"^ppt/revisioninfo\.xml$"), "PowerPoint revision/client info (revisionInfo.xml)"),
    (re.compile(r"^ppt/changesinfos/"), "PowerPoint change tracking history (changesInfos)"),
    (re.compile(r"^_xmlsignatures/"), "Digital signatures (invalidated by cleaning)"),
    (re.compile(r"^\[trash\]/"), "Deleted-part residue ([trash])"),
    (re.compile(r"^xl/revisions/"), "Excel shared-workbook revision log"),
    (re.compile(r"^word/glossary/people\.xml$"), "Word author identities (glossary people.xml)"),
    (re.compile(r"^xl/calcchain\.xml$"), "Excel calculation chain (calcChain.xml)"),
    (re.compile(r"^(?:xl|word|ppt)/printersettings/"), "Printer settings (printer name, driver, user setup)"),
    (re.compile(r"^(?:xl|word|ppt)/webextensions/"), "Web add-in / Copilot task-pane residues (webextensions)"),
    (re.compile(r"^xl/(?:revisions/)?(?:revisionheaders|revisionlog[^/]*|usernames)\.xml$"),
     "Excel revision headers / user names"),
    (re.compile(r"^xl/(?:customproperties/)?customproperty[^/]*\.bin$"), "Excel worksheet custom properties (customProperty*.bin)"),
]


def _ooxml_plan_removals(names: list[str], options: CleanOptions) -> tuple[set[str], list[str]]:
    lower = {_norm(unquote(n)): n for n in names}
    to_remove: set[str] = set()
    labels: list[str] = []
    has_threaded = any(n.startswith("xl/threadedcomments/") for n in lower)
    has_modern_ppt = any(re.match(r"ppt/comments/modernComment", n, re.I) for n in names)
    for ln, real in lower.items():
        for rx, label in _OOXML_REMOVE_RULES:
            if rx.search(ln):
                to_remove.add(real)
                if label not in labels:
                    labels.append(label)
                break
        else:
            if ln.startswith("xl/persons/") and not has_threaded:
                to_remove.add(real)
                if "Excel person identities (xl/persons)" not in labels:
                    labels.append("Excel person identities (xl/persons)")
            elif ln == "ppt/authors.xml" and not has_modern_ppt:
                to_remove.add(real)
                labels.append("PowerPoint author identities (authors.xml)")
    # also drop .rels belonging to removed parts
    for real in list(to_remove):
        d, b = posixpath.split(real)
        rels = posixpath.join(d, "_rels", b + ".rels")
        if _norm(rels) in lower:
            to_remove.add(lower[_norm(rels)])
    return to_remove, labels


def _clean_content_types(data: bytes, removed: set[str]) -> bytes:
    removed_l = {"/" + _norm(unquote(r)) for r in removed}

    def drop(m: re.Match) -> bytes:
        pm = re.search(rb'PartName\s*=\s*["\']([^"\']+)["\']', m.group(0))
        if pm and unquote(pm.group(1).decode("utf-8", "replace")).lower() in removed_l:
            return b""
        return m.group(0)
    return re.sub(rb"<Override\b[^>]*?/>|<Override\b[^>]*?(?<!/)>.*?</Override\s*>", drop, data, flags=re.S)


def _rels_source(rels_name: str) -> str:
    """'word/_rels/settings.xml.rels' -> 'word/settings.xml' ('' for package root)."""
    d, b = posixpath.split(rels_name)
    src_dir = posixpath.dirname(d)
    base = b[:-5] if b.lower().endswith(".rels") else b
    return posixpath.join(src_dir, base) if base else ""


def _clean_rels(name: str, data: bytes, removed: set[str], deep: bool) -> tuple[bytes, list[str], set[bytes]]:
    """Drop relationships to removed parts (and attached-template links).

    Returns new data, notes and the set of relationship Ids removed, so the
    source part can drop its now-dangling r:id references.
    """
    removed_l = {_norm(unquote(r)) for r in removed}
    notes: list[str] = []
    ids: set[bytes] = set()

    def fix(m: re.Match) -> bytes:
        rel = m.group(0)
        tm = re.search(rb'\sTarget\s*=\s*"([^"]*)"|\sTarget\s*=\s*\'([^\']*)\'', rel)
        im = re.search(rb'\sId\s*=\s*["\']([^"\']+)["\']', rel)
        if not tm or not im:
            return rel
        target = (tm.group(1) or tm.group(2) or b"").decode("utf-8", "replace")
        external = re.search(rb'TargetMode\s*=\s*["\']External["\']', rel) is not None
        if deep and re.search(rb"/attachedTemplate[\"']", rel):
            notes.append("Attached template path/link (w:attachedTemplate)")
            ids.add(im.group(1))
            return b""
        if not external and unquote(_resolve_target(name, target)).lower() in removed_l:
            ids.add(im.group(1))
            return b""
        return rel
    out = re.sub(rb"<Relationship\b(?:[^>\"']|\"[^\"]*\"|'[^']*')*?/>|<Relationship\b[^>]*?(?<!/)>.*?</Relationship\s*>",
                 fix, data, flags=re.S)
    return out, notes, ids


# elements whose r:id is mandatory -> delete the whole element when its target goes
_RID_DELETE_ELEMS = {b"printerSettings", b"attachedTemplate", b"customPr", b"webExtension", b"taskpane"}


def _drop_rid_refs(data: bytes, ids: set[bytes]) -> tuple[bytes, int]:
    """Remove references to relationship Ids that no longer exist."""
    rp = _prefix_for(data, REL_NS)
    if not rp or not ids:
        return data, 0
    alt = b"|".join(re.escape(i) for i in sorted(ids))
    attr_rx = re.compile(rb"\s+" + re.escape(rp) + rb":id\s*=\s*(?:\"(?:" + alt + rb")\"|'(?:" + alt + rb")')")
    if not attr_rx.search(data):
        return data, 0
    count = 0

    def fix(m: re.Match) -> bytes:
        nonlocal count
        tag = m.group(0)
        if tag.startswith((b"<?", b"<!", b"</")) or not attr_rx.search(tag):
            return tag
        count += 1
        nm = re.match(rb"<(?:[\w.-]+:)?([\w.-]+)", tag)
        if nm and nm.group(1) in _RID_DELETE_ELEMS and tag.endswith(b"/>"):
            return b""
        return attr_rx.sub(b"", tag)
    data = _RE_TAG.sub(fix, data)
    # an emptied <customProperties> container is invalid -> drop it
    data = re.sub(rb"<((?:[\w.-]+:)?)customProperties\b" + _TAGBODY + rb"?(?:/>|(?<!/)>\s*</\1customProperties\s*>)", b"", data)
    return data, count


def _clean_word_part(name: str, data: bytes) -> tuple[bytes, list[str]]:
    notes: list[str] = []
    w = _prefix_for(data, W_NS)
    lname = name.lower()
    rx: list[tuple[re.Pattern, bytes]] = []
    labels: list[str] = []
    if w:
        wq = re.escape(w)
        rx.append((re.compile(rb"\s+" + wq + rb":rsid\w*" + _ATTR_VAL), b""))
        labels.append("Word editing-session IDs (rsid)")
        # w:author is a *required* attribute on revisions/comments -> anonymise, don't delete
        rx.append((re.compile(rb"(\s" + wq + rb":author)\s*=\s*(?:\"(?!Author\")[^\"]*\"|'[^']*')"), rb'\1="Author"'))
        labels.append("Revision/comment author names")
        rx.append((re.compile(rb"\s+" + wq + rb":(?:date|initials)" + _ATTR_VAL), b""))
        labels.append("Revision/comment dates & initials")
    rx.append((re.compile(rb"\s+w16du:dateUtc" + _ATTR_VAL), b""))
    labels.append("Revision/comment dates & initials")
    # durable IDs (commentsIds.xml keeps them: that is the part's whole content)
    if not lname.startswith("word/commentsids"):
        rx.append((re.compile(rb"\s+w16cid:\w+" + _ATTR_VAL), b""))
        labels.append("Durable object IDs (w16cid)")
    # paragraph identity IDs (comments*.xml keep theirs: commentsExtended/Ids reference them)
    if not lname.startswith("word/comments"):
        rx.append((re.compile(rb"\s+w14:(?:paraId|textId)" + _ATTR_VAL), b""))
        labels.append("Paragraph identity IDs (w14:paraId/textId)")
    data, counts = _sub_in_tags_multi(data, rx)
    for label, k in zip(labels, counts):
        if k and label not in notes:
            notes.append(label)
    if w and lname.endswith("settings.xml"):
        data, k = _remove_elements(data, w + b":rsids")
        if k:
            notes.append("Word editing timeline (w:rsids)")
    if lname.endswith("settings.xml"):
        for q in (b"w14:docId", b"w15:docId"):
            data, k = _remove_elements(data, q)
            if k and "Document instance IDs (docId)" not in notes:
                notes.append("Document instance IDs (docId)")
    return data, notes


def _clean_excel_part(name: str, data: bytes) -> tuple[bytes, list[str]]:
    notes: list[str] = []
    lname = name.lower()
    if lname == "xl/workbook.xml":
        data, k = _sub_in_tags(data, [(re.compile(rb"\s+(?:lastEdited|lowestEdited|rupBuild)" + _ATTR_VAL), b"")])
        if k:
            notes.append("Excel last-edited application build info")
        data, k = _remove_elements(data, b"xr:revisionPtr")
        if k:
            notes.append("Excel document/revision GUIDs (xr:revisionPtr)")
        n0 = len(data)
        data = re.sub(rb"<mc:AlternateContent\b[^>]*>(?:(?!</mc:AlternateContent>).)*?x15ac:absPath(?:(?!</mc:AlternateContent>).)*?</mc:AlternateContent>",
                      b"", data, flags=re.S)
        if len(data) != n0:
            notes.append("Excel absolute save path (x15ac:absPath)")
        data, k1 = _remove_elements(data, b"fileVersion")
        if k1:
            notes.append("Excel application version stamp (fileVersion)")
        data, k2 = _remove_elements(data, b"fileRecoveryPr")
        if k2:
            notes.append("Excel file-recovery properties (fileRecoveryPr)")
        data, k3 = re.subn(rb"(<calcPr\b" + _TAGBODY + rb"?)\s+calcId" + _ATTR_VAL, rb"\1", data)
        if k3:
            notes.append("Excel calculation engine build (calcId)")
    data, k = _sub_in_tags(data, [(re.compile(rb"\s+xr\d*:\w+" + _ATTR_VAL), b"")])
    if k:
        notes.append("Excel revision/object GUIDs (xr:uid, xr:*)")
    if lname == "xl/workbook.xml":
        # tracking extensions; functional ones (x14 slicers, xcalcf, ...) stay
        n0 = len(data)
        data = re.sub(rb"<ext\b" + _TAGBODY + rb"?(?<!/)>(?:(?!</ext>|<ext\b).)*?"
                      rb"(?:chartTrackingRefBase|<mx:ArchID\b|<xr\d*:)(?:(?!</ext>).)*?</ext\s*>", b"", data, flags=re.S)
        data = re.sub(rb"<extLst>\s*</extLst>", b"", data)
        if len(data) != n0:
            notes.append("Excel tracking extensions (chartTrackingRefBase, ArchID, xr)")
    if lname.startswith("xl/threadedcomments/"):
        data, k = _sub_in_tags(data, [(re.compile(rb"(\sdT)\s*=\s*(?:\"(?!" + re.escape(NEUTRAL_DT) + rb"\")[^\"]*\"|'[^']*')"),
                                       rb'\1="' + NEUTRAL_DT + b'"')])
        if k:
            notes.append("Threaded-comment timestamps (neutralised)")
    if re.match(r"xl/comments\d*\.xml$", lname):
        n0 = data
        data = re.sub(rb"(<author>)[^<]*(</author>)", rb"\1Author\2", data)
        if data != n0:
            notes.append("Excel comment author names")
    if lname.startswith("xl/persons/"):
        data, k = _sub_in_tags(data, [
            (re.compile(rb'(\sdisplayName)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="Author"'),
            (re.compile(rb'(\suserId)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="Author"'),
            (re.compile(rb'(\sproviderId)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="None"'),
        ])
        if k:
            notes.append("Excel threaded-comment person identities (anonymised)")
    return data, notes


def _clean_ppt_part(name: str, data: bytes) -> tuple[bytes, list[str]]:
    notes: list[str] = []
    lname = name.lower()
    if lname in ("ppt/authors.xml", "ppt/commentauthors.xml"):
        data, k = _sub_in_tags(data, [
            (re.compile(rb'(\sname)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="Author"'),
            (re.compile(rb'(\sinitials)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="A"'),
            (re.compile(rb'(\suserId)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="Author"'),
            (re.compile(rb'(\sproviderId)\s*=\s*(?:"[^"]*"|\'[^\']*\')'), rb'\1="None"'),
        ])
        if k:
            notes.append("PowerPoint comment author identities (anonymised)")
    # slide creation IDs / tracking extensions inside p:extLst
    n0 = len(data)
    data = re.sub(rb"<p:ext\b" + _TAGBODY + rb"?(?<!/)>(?:(?!</p:ext>|<p:ext\b).)*?(?:p14:creationId|p1510:revInfo)(?:(?!</p:ext>).)*?</p:ext>",
                  b"", data, flags=re.S)
    data = re.sub(rb"<p:extLst>\s*</p:extLst>", b"", data)
    if len(data) != n0:
        notes.append("PowerPoint editing-history extensions (p:extLst)")
    return data, notes


def _clean_drawing_ids(data: bytes) -> tuple[bytes, bool]:
    """Remove DrawingML a16:creationId tracking extensions (Word/Excel/PPT)."""
    if b"a16:creationId" not in data:
        return data, False
    n0 = len(data)
    # the tempered pattern never crosses another <a:ext ...> (e.g. self-closing xfrm <a:ext cx cy/>)
    data = re.sub(rb"<a:ext\b" + _TAGBODY + rb"?(?<!/)>(?:(?!</a:ext>|<a:ext\b).)*?<a16:creationId\b(?:(?!</a:ext>|<a:ext\b).)*?</a:ext\s*>",
                  b"", data, flags=re.S)
    data = re.sub(rb"<a:extLst>\s*</a:extLst>", b"", data)
    return data, len(data) != n0


_AI_ATTR = re.compile(rb"\s+(?:[\w.-]+:)?(?:aiGenerated|ai_generated|copilot[\w.-]*|generatedBy|aiSource|msip_label[\w.-]*)" + _ATTR_VAL, re.I)


def _clean_ooxml_xml(name: str, data: bytes, deep: bool) -> tuple[bytes, list[str]]:
    notes: list[str] = []
    if b"<!--" in data:
        n0 = len(data)
        data = _RE_COMMENT.sub(b"", data)
        if len(data) != n0:
            notes.append("XML comments")
    if b"<?" in data:
        n0 = len(data)
        data = _RE_PI.sub(b"", data)
        if len(data) != n0:
            notes.append("XML generator processing instructions")
    if not deep:
        return data, notes
    lname = name.lower()
    data, did = _clean_drawing_ids(data)
    if did:
        notes.append("Drawing object creation IDs (a16:creationId)")
    if lname.startswith("word/"):
        data, n = _clean_word_part(name, data)
        notes += n
    elif lname.startswith("xl/"):
        data, n = _clean_excel_part(name, data)
        notes += n
    elif lname.startswith("ppt/"):
        data, n = _clean_ppt_part(name, data)
        notes += n
    data, k = _sub_in_tags(data, [(_AI_ATTR, b"")])
    if k:
        notes.append("AI/Copilot/label markers")
    return data, notes


def _zip_entries(z: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    seen = set()
    out = []
    for info in z.infolist():
        if info.filename in seen:
            raise SkipFile("ZIP contains duplicate entry names")
        seen.add(info.filename)
        if info.flag_bits & 0x1:
            raise SkipFile("ZIP entries are encrypted")
        out.append(info)
    return out


def _write_zip(entries: list[tuple[zipfile.ZipInfo, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", allowZip64=True) as out:
        for info, data in entries:
            zi = zipfile.ZipInfo(info.filename, ZIP_EPOCH)
            zi.compress_type = info.compress_type if info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) \
                else zipfile.ZIP_DEFLATED
            zi.external_attr = info.external_attr
            zi.create_system = 0
            out.writestr(zi, data)
    return buf.getvalue()


def _validate_zip_bytes(new: bytes, expected_names: list[str], xml_parts: set[str]) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(new)) as z:
            bad = z.testzip()
            if bad is not None:
                raise ValidationError(f"CRC mismatch in {bad}")
            if z.namelist() != expected_names:
                raise ValidationError("unexpected ZIP entry list")
            for n in xml_parts:
                if not _xml_ok(z.read(n)):
                    raise ValidationError(f"{n} is not well-formed XML after cleaning")
    except zipfile.BadZipFile as exc:
        raise ValidationError(f"output ZIP unreadable: {exc}") from exc


def _clean_embedded_media(name: str, data: bytes) -> tuple[bytes, bool]:
    ext = posixpath.splitext(name)[1].lower()
    try:
        try:
            from .media_and_other import clean_image_bytes  # type: ignore[attr-defined]
        except ImportError:
            clean_image_bytes = None
        if clean_image_bytes is not None:
            new, removed = clean_image_bytes(data, ext)
            if new and removed and new != data:
                return new, True
            return data, False
        res = strip_image_bytes(data)
    except Exception:
        return data, False
    if res is None or not res[1]:
        return data, False
    return res[0], True


_MEDIA_DIRS = ("word/media/", "xl/media/", "ppt/media/", "pictures/", "media/")


def clean_ooxml(path: str, options: CleanOptions, data: bytes | None = None) -> list[str]:
    data = read_bytes(path) if data is None else data
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkipFile(f"not a valid Office Open XML package: {exc}") from exc
    with z:
        infos = _zip_entries(z)
        names = [i.filename for i in infos]
        lower = {n.lower(): n for n in names}
        if "[content_types].xml" not in lower:
            raise SkipFile("missing [Content_Types].xml (not an OOXML package)")
        to_remove, labels = _ooxml_plan_removals(names, options)
        if options.deep_clean_ai and "xl/metadata.xml" in lower:
            meta_name = lower["xl/metadata.xml"]
            meta = z.read(meta_name)
            functional = re.search(rb"XLDAPR|XLRICHVALUE|<(?:\w+:)?(?:rvb|dynamicArrayProperties)\b", meta) is not None
            if not functional:
                rx_cm = re.compile(rb"<(?:\w+:)?c\b" + _TAGBODY + rb"?\s(?:cm|vm)\s*=")
                functional = any(rx_cm.search(z.read(lower[n])) for n in lower
                                 if n.startswith(("xl/worksheets/", "xl/chartsheets/")) and n.endswith(".xml"))
            if not functional:
                to_remove.add(meta_name)
                labels.append("Excel cell/value metadata part not used by any cell (xl/metadata.xml)")
                if "xl/_rels/metadata.xml.rels" in lower:
                    to_remove.add(lower["xl/_rels/metadata.xml.rels"])
        removed_items: list[str] = list(labels)
        entries: list[tuple[zipfile.ZipInfo, bytes]] = []
        modified_xml: set[str] = set()
        media_cleaned = 0
        changed = bool(to_remove)
        # pre-pass: relationships first, so source parts can drop dangling r:id refs
        rels_new: dict[str, tuple[bytes, list[str]]] = {}
        ids_by_src: dict[str, set[bytes]] = {}
        for info in infos:
            if info.filename in to_remove or not info.filename.lower().endswith(".rels"):
                continue
            rnew, rnotes, rids = _clean_rels(info.filename, z.read(info), to_remove, options.deep_clean_ai)
            rels_new[info.filename] = (rnew, rnotes)
            if rids:
                ids_by_src.setdefault(_rels_source(info.filename).lower(), set()).update(rids)
        for info in infos:
            name = info.filename
            if name in to_remove:
                continue
            raw = z.read(info)
            new = raw
            ln = name.lower()
            if ln == "docprops/core.xml":
                if raw != CORE_XML:
                    new = CORE_XML
                    if re.search(rb"<(?:dc|cp|dcterms):\w+", raw):
                        removed_items.append("Core properties (author, last modified by, created/modified dates, title, revision…)")
            elif ln == "docprops/app.xml":
                if raw != APP_XML:
                    new = APP_XML
                    if re.search(rb"<\w+>", raw):
                        removed_items.append("Extended properties (application, version, company, manager, total edit time, template)")
            elif ln == "[content_types].xml":
                new = _clean_content_types(raw, to_remove)
            elif ln.endswith(".rels"):
                new, notes = rels_new.get(name, (raw, []))
                removed_items += notes
            elif ln.endswith(".xml"):
                rids = ids_by_src.get(ln)
                cand, notes = _clean_ooxml_xml(name, raw, options.deep_clean_ai)
                if rids:
                    cand, _ = _drop_rid_refs(cand, rids)
                # only accept a part rewrite that is still well-formed XML
                if cand != raw and _xml_ok(cand):
                    new = cand
                    removed_items += notes
                elif rids:
                    # must still drop dangling refs; fall back to the minimal edit
                    cand, k = _drop_rid_refs(raw, rids)
                    if k and not _xml_ok(cand):
                        raise ValidationError(f"could not safely update references in {name}")
                    new = cand
                if rids:
                    modified_xml.add(name)
            elif options.deep_clean_ai and ln.startswith(_MEDIA_DIRS):
                new, did = _clean_embedded_media(name, raw)
                media_cleaned += did
            if new != raw:
                changed = True
                if ln.endswith(".rels") or ln in ("[content_types].xml", "docprops/core.xml", "docprops/app.xml"):
                    modified_xml.add(name)
            entries.append((info, new))
        if media_cleaned:
            removed_items.append(f"EXIF/XMP/text metadata from {media_cleaned} embedded image(s)")
        # zip-level residue: comments, extra timestamps, real dates
        if z.comment or any(i.comment or i.extra or i.date_time != ZIP_EPOCH or i.create_system != 0 for i in infos):
            changed = True
            removed_items.append("ZIP entry timestamps/comments")
    if not changed:
        return []
    new_zip = _write_zip(entries)
    expected = [i.filename for i, _ in entries]
    _validate_zip_bytes(new_zip, expected, modified_xml)
    atomic_write_bytes(path, new_zip, None, options)
    return _dedupe(removed_items)


# --------------------------------------------------------------------------
# OpenDocument
# --------------------------------------------------------------------------

def _odf_meta(version: bytes | None) -> bytes:
    v = b' office:version="' + version + b'"' if version else b""
    return (b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
            b'xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" '
            b'xmlns:dc="http://purl.org/dc/elements/1.1/"' + v + b'><office:meta/></office:document-meta>')


def _clean_manifest(data: bytes, removed: set[str]) -> bytes:
    def drop(m: re.Match) -> bytes:
        pm = re.search(rb'manifest:full-path\s*=\s*["\']([^"\']+)["\']', m.group(0))
        if pm and pm.group(1).decode("utf-8", "replace") in removed:
            return b""
        return m.group(0)
    return re.sub(rb"<manifest:file-entry\b[^>]*?/>|<manifest:file-entry\b[^>]*?(?<!/)>.*?</manifest:file-entry\s*>",
                  drop, data, flags=re.S)


def clean_odf(path: str, options: CleanOptions, data: bytes | None = None) -> list[str]:
    data = read_bytes(path) if data is None else data
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkipFile(f"not a valid OpenDocument package: {exc}") from exc
    with z:
        infos = _zip_entries(z)
        names = [i.filename for i in infos]
        if "META-INF/manifest.xml" not in names:
            raise SkipFile("missing META-INF/manifest.xml (not an OpenDocument package)")
        manifest = z.read("META-INF/manifest.xml")
        encrypted = b"manifest:encryption-data" in manifest
        to_remove = {n for n in names if n.startswith("Thumbnails/")}
        removed_items: list[str] = ["Document thumbnail preview (Thumbnails/)"] if to_remove else []
        manifest_removed = set(to_remove) | ({"Thumbnails/"} if to_remove else set())
        entries: list[tuple[zipfile.ZipInfo, bytes]] = []
        modified_xml: set[str] = set()
        changed = bool(to_remove)
        version = None
        vm = re.search(rb'office:version\s*=\s*["\']([\d.]+)["\']', manifest)
        if vm:
            version = vm.group(1)
        for info in infos:
            name = info.filename
            if name in to_remove:
                continue
            raw = z.read(info)
            new = raw
            if name == "meta.xml" and _xml_ok(raw):
                mv = re.search(rb'office:version\s*=\s*["\']([\d.]+)["\']', raw)
                new = _odf_meta(mv.group(1) if mv else version)
                if new != raw:
                    removed_items.append("Document meta (creator, initial creator, dates, editing cycles/duration, generator, statistics, user fields)")
            elif name == "META-INF/manifest.xml":
                new = _clean_manifest(raw, manifest_removed)
            elif options.deep_clean_ai and not encrypted and name in ("content.xml", "styles.xml") and _xml_ok(raw):
                new = re.sub(rb"(<dc:creator>)[^<]*(</dc:creator>)", rb"\1Author\2", raw)
                new = re.sub(rb"(<dc:date>)[^<]*(</dc:date>)", rb"\g<1>2000-01-01T00:00:00\2", new)
                new = _RE_COMMENT.sub(b"", new)
                if new != raw:
                    removed_items.append("Comment/tracked-change author names & dates")
            elif options.deep_clean_ai and not encrypted and name == "settings.xml" and _xml_ok(raw):
                new = re.sub(rb'(<config:config-item config:name="(?:PrinterName|PrinterSetup)" config:type="(?:string|base64Binary)">)[^<]*(</config:config-item>)',
                             rb"\1\2", raw)
                if new != raw:
                    removed_items.append("Printer name/setup")
            elif options.deep_clean_ai and not encrypted and name.startswith("Pictures/"):
                new, did = _clean_embedded_media(name, raw)
                if did:
                    removed_items.append("EXIF/XMP metadata from embedded images")
            if new != raw:
                changed = True
                if name.endswith(".xml"):
                    modified_xml.add(name)
            entries.append((info, new))
        if z.comment or any(i.comment or i.extra or i.date_time != ZIP_EPOCH or i.create_system != 0 for i in infos):
            changed = True
            removed_items.append("ZIP entry timestamps/comments")
    if not changed:
        return []
    if entries and entries[0][0].filename == "mimetype":
        entries[0][0].compress_type = zipfile.ZIP_STORED
    new_zip = _write_zip(entries)
    _validate_zip_bytes(new_zip, [i.filename for i, _ in entries], modified_xml)
    atomic_write_bytes(path, new_zip, None, options)
    return _dedupe(removed_items)


# --------------------------------------------------------------------------
# Legacy OLE2
# --------------------------------------------------------------------------

_FMTID_SUMMARY = uuid.UUID("F29F85E0-4FF9-1068-AB91-08002B27B3D9").bytes_le
_FMTID_DOCSUMMARY = uuid.UUID("D5CDD502-2E9C-101B-9397-08002B2CF9AE").bytes_le


def _empty_property_set(fmtid: bytes, codepage: int, length: int) -> bytes | None:
    header = struct.pack("<HHI", 0xFFFE, 0, 0x00020006) + b"\0" * 16 + struct.pack("<I", 1) + fmtid + struct.pack("<I", 48)
    section = struct.pack("<II", 24, 1) + struct.pack("<II", 1, 16) + struct.pack("<HHhH", 2, 0, codepage, 0)
    blob = header + section
    if len(blob) > length:
        return None
    return blob + b"\0" * (length - len(blob))


def _read_codepage(stream: bytes) -> int:
    try:
        off = struct.unpack("<I", stream[44:48])[0]
        count = struct.unpack("<I", stream[off + 4:off + 8])[0]
        for i in range(min(count, 512)):
            pid, poff = struct.unpack("<II", stream[off + 8 + 8 * i:off + 16 + 8 * i])
            if pid == 1:
                vt, = struct.unpack("<H", stream[off + poff:off + poff + 2])
                if vt == 2:
                    cp = struct.unpack("<h", stream[off + poff + 4:off + poff + 6])[0]
                    return cp & 0xFFFF if cp < 0 else cp
    except Exception:
        pass
    return 1252


def _stream_has_props(stream: bytes) -> bool:
    try:
        nsets = struct.unpack("<I", stream[24:28])[0]
        off = struct.unpack("<I", stream[44:48])[0]
        count = struct.unpack("<I", stream[off + 4:off + 8])[0]
        return nsets > 1 or count > 1
    except Exception:
        return True


def clean_ole(path: str, options: CleanOptions) -> list[str]:
    try:
        import olefile  # type: ignore
    except Exception as exc:
        raise SkipFile("olefile not installed") from exc
    if not olefile.isOleFile(path):
        raise SkipFile("not an OLE2 compound document")
    targets = []
    with olefile.OleFileIO(path) as ole:
        for sname, fmtid, label in (("\x05SummaryInformation", _FMTID_SUMMARY,
                                     "Summary information (author, last saved by, title, dates, edit time, app)"),
                                    ("\x05DocumentSummaryInformation", _FMTID_DOCSUMMARY,
                                     "Document summary (company, manager, custom properties)")):
            if ole.exists(sname):
                if ole.get_type(sname) != olefile.STGTY_STREAM:
                    continue
                stream = ole.openstream(sname).read()
                if not _stream_has_props(stream):
                    continue
                blank = _empty_property_set(fmtid, _read_codepage(stream), len(stream))
                if blank is not None and blank != stream:
                    targets.append((sname, blank, label))
        encrypted = ole.exists("EncryptedPackage")
        before = sorted("/".join(e) for e in ole.listdir(streams=True, storages=True))
    if not targets:
        if encrypted:
            raise SkipFile("password-protected Office document; content metadata is encrypted")
        return []

    def patch(tmp: str) -> None:
        with olefile.OleFileIO(tmp, write_mode=True) as ole:
            for sname, blank, _ in targets:
                ole.write_stream(sname, blank)

    def validate(tmp: str) -> None:
        with olefile.OleFileIO(tmp) as ole:
            after = sorted("/".join(e) for e in ole.listdir(streams=True, storages=True))
            if after != before:
                raise ValidationError("OLE directory changed")
            for sname, blank, _ in targets:
                if ole.openstream(sname).read() != blank:
                    raise ValidationError("property stream not written correctly")

    atomic_replace_with(path, patch, validate, options, copy_original_first=True)
    return [t[2] for t in targets]


# --------------------------------------------------------------------------
# dispatcher
# --------------------------------------------------------------------------

def clean_office(path: str, options: CleanOptions) -> list[str]:
    with open(path, "rb") as fh:
        head = fh.read(8)
    if not head:
        raise SkipFile("empty file")
    ext = os.path.splitext(path)[1].lower()
    if head.startswith(b"PK"):
        if ext in ODF_EXTS:
            return clean_odf(path, options)
        return clean_ooxml(path, options)
    if head == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return clean_ole(path, options)
    raise SkipFile("unrecognised Office file signature")


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for it in items:
        if it not in out:
            out.append(it)
    return out
