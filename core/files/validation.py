import io
from pathlib import PurePosixPath
import re
import stat
from zipfile import ZipFile, BadZipFile
from lxml import etree

MAX_BYTES = 5000000
MIMES = {
    "txt": "text/plain",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


class UploadRejected(ValueError):
    pass


def xml(data):
    if (
        len(data) > 2000000
        or b"<!DOCTYPE" in data.upper()
        or b"<!ENTITY" in data.upper()
    ):
        raise UploadRejected("unsafe_xml")
    try:
        return etree.fromstring(
            data,
            etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False),
        )
    except etree.XMLSyntaxError:
        raise UploadRejected("invalid_xml") from None


def validate(filename, mime, data):
    if (
        not isinstance(filename, str)
        or not 1 <= len(filename) <= 180
        or filename in {".", ".."}
        or any(c in filename for c in "/\\")
        or any(ord(c) < 32 or ord(c) == 127 for c in filename)
    ):
        raise UploadRejected("invalid_filename")
    kind = filename.rsplit(".", 1)[-1].lower()
    if kind not in MIMES or mime.split(";")[0].strip() != MIMES[kind]:
        raise UploadRejected("unsupported_format")
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise UploadRejected("file_size_limit")
    if kind == "txt":
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise UploadRejected("utf8_required") from None
        if "\x00" in text or any(ord(c) < 32 and c not in "\n\r\t" for c in text):
            raise UploadRejected("binary_text")
    elif kind == "pdf":
        if not data.startswith(b"%PDF-"):
            raise UploadRejected("invalid_signature")
        # Decode escaped PDF names before screening action dictionaries.
        names = re.sub(rb"#([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), data)
        if re.search(
            rb"/(JavaScript|JS|Launch|EmbeddedFile|OpenAction|AA|XFA)\b", names
        ):
            raise UploadRejected("active_pdf")
    else:
        if not data.startswith(b"PK\x03\x04"):
            raise UploadRejected("invalid_signature")
        try:
            with ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                names = [e.filename for e in entries]
                if (
                    len(entries) > 500
                    or len(set(names)) != len(names)
                    or sum(e.file_size for e in entries) > 20000000
                ):
                    raise UploadRejected("archive_limits")
                required = (
                    "word/document.xml" if kind == "docx" else "ppt/presentation.xml"
                )
                if required not in names or "[Content_Types].xml" not in names:
                    raise UploadRejected("format_mismatch")
                for entry in entries:
                    path = PurePosixPath(entry.filename)
                    if (
                        path.is_absolute()
                        or ".." in path.parts
                        or "\\" in entry.filename
                        or stat.S_ISLNK(entry.external_attr >> 16)
                        or entry.flag_bits & 1
                    ):
                        raise UploadRejected("unsafe_archive_path")
                    if (
                        entry.file_size > 2000000
                        or entry.file_size > max(entry.compress_size, 1) * 100
                    ):
                        raise UploadRejected("archive_limits")
                    low = entry.filename.lower()
                    if any(
                        s in low
                        for s in ["vbaproject", "/embeddings/", "activex", "customui"]
                    ) or (
                        low.endswith(".bin")
                        and not re.fullmatch(
                            r"(word|ppt)/printersettings/printersettings[0-9]+\.bin",
                            low,
                        )
                    ):
                        raise UploadRejected("active_office")
                    if low.endswith((".xml", ".rels")):
                        raw = archive.read(entry)
                        if b"macroenabled" in raw.lower():
                            raise UploadRejected("active_office")
                        root = xml(raw)
                        if low.endswith(".rels") and any(
                            n.get("TargetMode", "").lower() == "external" for n in root
                        ):
                            raise UploadRejected("external_relationship")
        except (BadZipFile, RuntimeError, NotImplementedError):
            raise UploadRejected("invalid_archive") from None
    return kind
