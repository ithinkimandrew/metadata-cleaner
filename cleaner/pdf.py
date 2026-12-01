"""PDF cleaner (pypdf based, full rewrite so older incremental revisions vanish)."""

from __future__ import annotations

import io
import logging

from .base import CleanOptions, SkipFile, ValidationError, atomic_write_bytes, read_bytes
from .media_and_other import strip_jpeg_bytes

try:
    from pypdf import PdfReader, PdfWriter  # type: ignore
    from pypdf.generic import (  # type: ignore
        ArrayObject,
        DictionaryObject,
        IndirectObject,
        NameObject,
        NumberObject,
        StreamObject,
    )
except Exception:  # pragma: no cover
    PdfReader = None  # type: ignore

logging.getLogger("pypdf").setLevel(logging.ERROR)

_STRIP_KEYS_ANY = {
    "/Metadata": "XMP metadata streams",
    "/PieceInfo": "Application private data (PieceInfo: Illustrator/Photoshop/AI tool residue)",
    "/LastModified": "Last-modified timestamps",
}
_STRIP_KEYS_ROOT = {
    "/SpiderInfo": "Web-capture source info",
}
_ANNOT_STRIP_KEYS = {
    "/T": "Annotation author names",
    "/CreationDate": "Annotation creation dates",
    "/M": "Annotation modification dates",
}
_AF_META_TOKENS = ("c2pa", "xmp", "rdf+xml", "metadata")


def _is_sig_dict(d) -> bool:
    if not isinstance(d, DictionaryObject):
        return False
    if d.get("/Type") == "/Sig":
        return True
    if d.get("/FT") == "/Sig" and d.get("/V") is not None:
        return True
    if "/ByteRange" in d and "/Contents" in d:
        return True
    return False


def _is_signed(reader) -> bool:
    try:
        root = reader.trailer["/Root"].get_object()
        af = root.get("/AcroForm")
        if af is not None:
            af = af.get_object()
            if int(af.get("/SigFlags", 0)) & 1:
                for f in af.get("/Fields", []) or []:
                    f = f.get_object()
                    if _is_sig_dict(f):
                        return True
            for f in af.get("/Fields", []) or []:
                f = f.get_object()
                if _is_sig_dict(f):
                    return True
                v = f.get("/V")
                if v is not None and _is_sig_dict(v.get_object()):
                    return True
        for page in reader.pages:
            annots = page.get("/Annots")
            if not annots:
                continue
            annots = annots.get_object()
            if isinstance(annots, ArrayObject):
                for a in annots:
                    ao = a.get_object()
                    if _is_sig_dict(ao):
                        return True
                    v = ao.get("/V") if isinstance(ao, DictionaryObject) else None
                    if v is not None and _is_sig_dict(v.get_object()):
                        return True
    except Exception:
        return False
    return False


def _is_metadata_af(spec) -> bool:
    if not isinstance(spec, DictionaryObject):
        return False
    rel = str(spec.get("/AFRelationship", "")).lower()
    if rel in ("/c2pa_manifest", "/metadata", "/xmp") or "c2pa" in rel:
        return True
    name = (str(spec.get("/F", "")) + " " + str(spec.get("/UF", "")) + " " + str(spec.get("/Desc", ""))).lower()
    if any(tok in name for tok in ("c2pa", ".xmp", "xmpmeta")):
        return True
    ef = spec.get("/EF")
    if ef is not None:
        ef = ef.get_object()
        if isinstance(ef, DictionaryObject):
            for k in ("/F", "/UF"):
                stream = ef.get(k)
                if stream is not None:
                    so = stream.get_object()
                    if isinstance(so, DictionaryObject):
                        mime = str(so.get("/Subtype", "")).lower()
                        if any(tok in mime for tok in _AF_META_TOKENS):
                            return True
    return False


def clean_pdf(path: str, options: CleanOptions) -> list[str]:
    if PdfReader is None:
        raise SkipFile("pypdf not installed")
    data = read_bytes(path)
    if not data.lstrip()[:5].startswith(b"%PDF"):
        if b"%PDF-" not in data[:1024]:
            raise SkipFile("not a PDF file")
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise SkipFile("encrypted/password-protected PDF; left untouched")
        page_count = len(reader.pages)
    except SkipFile:
        raise
    except Exception as exc:
        raise SkipFile(f"unreadable PDF: {exc}") from exc
    if _is_signed(reader):
        raise SkipFile("digitally signed PDF; rewriting would invalidate the signature")

    removed: list[str] = []
    info = reader.metadata
    trailer = reader.trailer
    if "/Info" in trailer:
        keys = []
        try:
            keys = [k.lstrip("/") for k in (info or {}).keys()]
        except Exception:
            pass
        removed.append("Document info dictionary" + (f" ({', '.join(keys)})" if keys else ""))
    if "/ID" in trailer:
        removed.append("Document instance/lineage IDs (trailer /ID)")
    if data.count(b"%%EOF") > 1:
        removed.append("Earlier incremental-save revisions")

    writer = PdfWriter(clone_from=reader)
    writer.metadata = None
    writer._file_identifiers = None  # noqa: SLF001

    found: dict[str, int] = {}
    root = writer.root_object
    for key, label in _STRIP_KEYS_ROOT.items():
        if key in root:
            del root[key]
            found[label] = found.get(label, 0) + 1

    def scrub(obj) -> None:
        if isinstance(obj, DictionaryObject):
            for key, label in _STRIP_KEYS_ANY.items():
                if key in obj:
                    del obj[NameObject(key)]
                    found[label] = found.get(label, 0) + 1
            # Annotation author/date metadata (never strip /T on form /Widget fields!)
            if (
                obj.get("/Type") == "/Annot"
                and obj.get("/Subtype") != "/Widget"
                and "/FT" not in obj
                and "/Kids" not in obj
            ):
                for key, label in _ANNOT_STRIP_KEYS.items():
                    if key in obj:
                        del obj[NameObject(key)]
                        found[label] = found.get(label, 0) + 1
            # C2PA / XMP / AI provenance associated files (preserve normal user attachments)
            if "/AF" in obj:
                try:
                    af = obj["/AF"].get_object()
                    items = list(af) if isinstance(af, ArrayObject) else [af]
                    kept = ArrayObject()
                    for it in items:
                        spec = it.get_object()
                        if _is_metadata_af(spec):
                            found["C2PA/XMP associated metadata files (/AF)"] = (
                                found.get("C2PA/XMP associated metadata files (/AF)", 0) + 1
                            )
                        else:
                            kept.append(it)
                    if len(kept) != len(items):
                        if kept:
                            obj[NameObject("/AF")] = kept
                        else:
                            del obj[NameObject("/AF")]
                except Exception:
                    pass
            # Embedded JPEG XObject stream EXIF/XMP/COM stripping
            if (
                options.deep_clean_ai
                and isinstance(obj, StreamObject)
                and obj.get("/Subtype") == "/Image"
                and obj.get("/Filter") == "/DCTDecode"
                and "/DecodeParms" not in obj
            ):
                try:
                    raw_jpg = obj._data  # noqa: SLF001
                    if isinstance(raw_jpg, (bytes, bytearray)) and raw_jpg.startswith(b"\xff\xd8"):
                        cleaned_jpg, jpg_removed = strip_jpeg_bytes(bytes(raw_jpg))
                        if (
                            jpg_removed
                            and cleaned_jpg != raw_jpg
                            and cleaned_jpg.startswith(b"\xff\xd8")
                            and cleaned_jpg.endswith(b"\xff\xd9")
                        ):
                            obj._data = cleaned_jpg  # noqa: SLF001
                            obj[NameObject("/Length")] = NumberObject(len(cleaned_jpg))
                            found["Embedded JPEG XObject EXIF/XMP metadata"] = (
                                found.get("Embedded JPEG XObject EXIF/XMP metadata", 0) + 1
                            )
                except Exception:
                    pass

    def scrub_tree(top) -> None:
        """Scrub an indirect object and every *direct* dict/array nested in it."""
        stack = [top]
        seen: set[int] = set()
        while stack:
            o = stack.pop()
            if isinstance(o, IndirectObject) or id(o) in seen:
                continue  # indirect objects are visited via writer._objects
            seen.add(id(o))
            if isinstance(o, DictionaryObject):
                scrub(o)
                stack.extend(v for v in o.values() if isinstance(v, (DictionaryObject, ArrayObject)))
            elif isinstance(o, ArrayObject):
                stack.extend(v for v in o if isinstance(v, (DictionaryObject, ArrayObject)))

    for obj in list(writer._objects):  # noqa: SLF001
        if obj is not None:
            scrub_tree(obj)
    scrub_tree(root)

    removed += [f"{label}" + (f" ×{n}" if n > 1 else "") for label, n in found.items()]
    if not removed:
        return []

    writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)
    buf = io.BytesIO()
    writer.write(buf)
    out = buf.getvalue()

    # validate before replacing
    try:
        check = PdfReader(io.BytesIO(out), strict=False)
        if len(check.pages) != page_count:
            raise ValidationError(f"page count changed ({page_count} -> {len(check.pages)})")
        if "/Info" in check.trailer:
            raise ValidationError("document info still present")
        for p in check.pages[: min(3, page_count)]:
            p.get_contents()
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError(f"cleaned PDF failed to re-open: {exc}") from exc

    atomic_write_bytes(path, out, None, options)
    return removed
