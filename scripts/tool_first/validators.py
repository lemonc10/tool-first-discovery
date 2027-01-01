"""Validators inspect returned content and artifacts independently of tool status."""
from __future__ import annotations

import csv
from pathlib import Path
import zipfile

from .builtins import file_hash, zip_entries
from .core import Validation, digest


def validate_page(arguments, data):
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        return Validation(False, "No page body returned", error_tag="invalid_result")
    text = data["text"].strip()
    minimum = int(arguments.get("min_chars", 80))
    if minimum < 1:
        return Validation(False, "min_chars must be positive", error_tag="invalid_argument")
    if len(text) < minimum:
        tag = "unsupported_format" if data.get("script_count") and not data.get("rendered") else "validation_failed"
        return Validation(False, "Page body is missing or shorter than required", digest(text) if text else "", tag)
    required = arguments.get("required_text", "")
    if required and required not in text:
        return Validation(False, "Required content is absent", digest(text))
    return Validation(True, "Page body satisfies the configured content checks", digest(text))


def validate_archive(arguments, data):
    if not isinstance(data, dict):
        return Validation(False, "No archive inventory returned", error_tag="invalid_result")
    source = Path(arguments["path"]).expanduser().resolve()
    with zipfile.ZipFile(source) as archive:
        infos = zip_entries(archive)
        if archive.testzip():
            return Validation(False, "Archive CRC validation failed", error_tag="invalid_result")
        expected = [{"name": info.filename, "size": info.file_size, "directory": info.is_dir()} for info in infos]
        if data.get("entries") != expected or data.get("sha256") != file_hash(source):
            return Validation(False, "Archive inventory does not match the source", error_tag="invalid_result")
        if data.get("file_count") != sum(not info.is_dir() for info in infos):
            return Validation(False, "Archive file count is incorrect", error_tag="invalid_result")
        if arguments.get("extract_to"):
            destination = Path(arguments["extract_to"]).expanduser().resolve()
            if data.get("extracted_to") != str(destination):
                return Validation(False, "Extraction destination was not confirmed", error_tag="invalid_result")
            for info in infos:
                if info.is_dir():
                    continue
                target = (destination / info.filename.replace("\\", "/")).resolve()
                if not target.is_relative_to(destination) or not target.is_file():
                    return Validation(False, "An extracted file is missing", error_tag="invalid_result")
                if target.read_bytes() != archive.read(info):
                    return Validation(False, "Extracted content differs from the archive", error_tag="invalid_result")
    return Validation(True, "Archive inventory and requested extraction verified")


def validate_text(arguments, data):
    if not isinstance(data, dict) or not isinstance(data.get("text"), str):
        return Validation(False, "No decoded text returned", error_tag="invalid_result")
    path = Path(arguments["path"]).expanduser().resolve()
    expected = path.read_text(encoding=arguments.get("encoding", "utf-8-sig"))
    if data["text"] != expected or data.get("sha256") != file_hash(path):
        return Validation(False, "Returned text does not match the file", error_tag="invalid_result")
    return Validation(True, "Text content matches the source file")


def validate_document(arguments, data):
    if not isinstance(data, dict) or not data.get("path"):
        return Validation(False, "No document artifact returned", error_tag="invalid_result")
    path = Path(arguments["output"]).expanduser().resolve()
    if Path(data["path"]).resolve() != path or not path.is_file():
        return Validation(False, "Requested document is missing", error_tag="invalid_result")
    if data.get("sha256") != file_hash(path):
        return Validation(False, "Document checksum is incorrect", error_tag="invalid_result")
    if path.suffix.casefold() == ".md":
        expected = ((str(arguments.get("title", "")).strip() + "\n\n") if arguments.get("title") else "") + arguments["body"]
        if path.read_text(encoding="utf-8") != expected.rstrip() + "\n":
            return Validation(False, "Markdown content does not match the request", error_tag="invalid_result")
    elif path.suffix.casefold() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            rows = list(reader)
            fields = arguments.get("fieldnames") or list(arguments["rows"][0])
            expected = [{key: "" if row.get(key) is None else str(row.get(key, "")) for key in fields}
                        for row in arguments["rows"]]
            if reader.fieldnames != fields or rows != expected:
                return Validation(False, "CSV cells do not match the request", error_tag="invalid_result")
    else:
        return Validation(False, "No validator for this document format", error_tag="unsupported_format")
    return Validation(True, "Generated document content verified")


TEXT_SUFFIXES = {".txt", ".md", ".py", ".json", ".yaml", ".yml", ".csv", ".html", ".log"}


def validator_for(capability, arguments):
    if capability == "page_read":
        return validate_page, "page-body-v1"
    if capability in {"local_files", "archive_inspect", "text_read"}:
        path = arguments.get("path") if isinstance(arguments, dict) else None
        suffix = Path(path).suffix.casefold() if isinstance(path, str) else ""
        if suffix == ".zip":
            return validate_archive, "zip-inventory-v1"
        if suffix in TEXT_SUFFIXES:
            return validate_text, "text-content-v1"
        # Unknown formats need their own validator; never fall back to a text check.
        return None, ""
    if capability == "doc_generation":
        return validate_document, "document-content-v1"
    return None, ""
