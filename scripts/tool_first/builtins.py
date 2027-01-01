from __future__ import annotations

import csv
import hashlib
from html.parser import HTMLParser
import io
import ipaddress
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import subprocess
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from .core import ToolError, ToolResult


def file_hash(path):
    checksum = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.title_depth = 0
        self.title = []
        self.parts = []
        self.scripts = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "script", "style", "noscript", "svg", "template"}:
            self.hidden += 1
        if tag == "script":
            self.scripts += 1
        if tag == "title":
            self.title_depth += 1
        if tag in {"p", "div", "br", "li", "h1", "h2", "h3", "pre", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"head", "script", "style", "noscript", "svg", "template"}:
            self.hidden = max(0, self.hidden - 1)
        if tag == "title":
            self.title_depth = max(0, self.title_depth - 1)

    def handle_data(self, data):
        if self.title_depth:
            self.title.append(data)
        if not self.hidden:
            self.parts.append(data)


def page_data(html, url, rendered=False):
    parser = PageParser()
    parser.feed(html)
    text = "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())
    return {"url": url, "title": "".join(parser.title).strip(), "text": text,
            "script_count": parser.scripts, "rendered": rendered}


def _address_is_public(raw):
    address = ipaddress.ip_address(raw.split("%", 1)[0])
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not (address.is_private or address.is_loopback or address.is_link_local
                or address.is_multicast or address.is_reserved or address.is_unspecified
                or not address.is_global)


def host_is_public(host):
    """Resolve a hostname and require every address to be globally routable."""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as error:
        raise ToolError("transient", f"Cannot resolve host {host}: {error}") from error
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(_address_is_public(raw) for raw in addresses)


def _check_url_characters(url):
    # urlsplit, urllib, HTTP proxies and browsers disagree on backslashes and non-ASCII
    # characters in the authority, so only printable ASCII URLs without backslashes pass.
    if (not isinstance(url, str) or not url
            or any(ord(char) < 0x21 or ord(char) > 0x7E or char == "\\" for char in url)):
        raise ToolError("invalid_argument", "Supply an http or https URL using printable ASCII characters and no backslashes")


def _parse_http_url(url):
    _check_url_characters(url)
    try:
        target = urlsplit(url)
        host = target.hostname
        port = target.port
    except ValueError as error:
        raise ToolError("invalid_argument", f"Invalid URL: {error}") from error
    if target.scheme not in {"http", "https"}:
        raise ToolError("invalid_argument", "Supply an http or https URL")
    if not host:
        raise ToolError("invalid_argument", "URL must include a host")
    if port == 0:
        raise ToolError("invalid_argument", "URL port must be between 1 and 65535")
    return target, host


class _GuardedRedirectHandler(HTTPRedirectHandler):
    def __init__(self, guard):
        super().__init__()
        self.guard = guard

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            location = headers["location"]
        elif "uri" in headers:
            location = headers["uri"]
        else:
            return None
        try:
            # urllib otherwise removes controls and quotes bytes before redirect_request.
            _check_url_characters(location)
            _parse_http_url(urljoin(req.full_url, location))
        except (ToolError, ValueError) as error:
            raise ToolError("permission", "Redirect target is not a permitted http or https address") from error
        return super().http_error_302(req, fp, code, msg, headers)

    # The base class aliases point to its own function and must be rebound here.
    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            _, host = _parse_http_url(newurl)
        except ToolError as error:
            raise ToolError("permission", "Redirect target is not a permitted http or https address") from error
        if not self.guard(host):
            raise ToolError("permission", "Redirect target is not a public http or https address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def require_url(arguments):
    url = arguments.get("url", "")
    _, host = _parse_http_url(url)
    if arguments.get("allow_private") is not True and not host_is_public(host):
        raise ToolError("permission", "URL target is not a public address; set allow_private to true to permit local or private hosts")
    return url


def read_page_http(arguments):
    url = require_url(arguments)
    maximum = int(arguments.get("max_bytes", 4 * 1024 * 1024))
    timeout = float(arguments.get("timeout", 15))
    if maximum < 1 or timeout <= 0:
        raise ToolError("invalid_argument", "Page size and timeout must be positive")
    try:
        request = Request(url, headers={"User-Agent": "ToolFirstDiscovery/0.8.0", "Accept": "text/html,text/plain"})
        address_guard = (lambda host: True) if arguments.get("allow_private") is True else host_is_public
        opener = build_opener(_GuardedRedirectHandler(address_guard))
        with opener.open(request, timeout=timeout) as response:
            body = response.read(maximum + 1)
            if len(body) > maximum:
                raise ToolError("unsupported_format", "Page exceeds the configured size limit")
            charset = response.headers.get_content_charset() or "utf-8"
            content_type = response.headers.get_content_type()
            if content_type not in {"text/html", "text/plain", "application/xhtml+xml"}:
                raise ToolError("unsupported_format", f"Unsupported content type {content_type}")
            text = body.decode(charset, errors="replace")
            data = page_data(text, response.url) if content_type != "text/plain" else {
                "url": response.url, "title": "", "text": text, "script_count": 0, "rendered": False}
            return ToolResult(data)
    except HTTPError as error:
        tag = "authentication_required" if error.code in {401, 403} else "rate_limit" if error.code == 429 else "missing_data" if error.code == 404 else "transient"
        raise ToolError(tag, f"HTTP {error.code}") from error
    except (URLError, TimeoutError) as error:
        raise ToolError("transient", str(error)) from error


def find_browser():
    candidates = [shutil.which(name) for name in ("chrome", "chromium", "chromium-browser", "google-chrome", "msedge")]
    for variable, suffix in (("PROGRAMFILES", "Google/Chrome/Application/chrome.exe"),
                              ("PROGRAMFILES(X86)", "Microsoft/Edge/Application/msedge.exe"),
                              ("PROGRAMFILES", "Microsoft/Edge/Application/msedge.exe"),
                              ("LOCALAPPDATA", "Google/Chrome/Application/chrome.exe")):
        if os.environ.get(variable):
            candidates.append(str(Path(os.environ[variable]) / suffix))
    return next((candidate for candidate in candidates if candidate and Path(candidate).is_file()), None)


def read_page_browser(arguments):
    url = require_url(arguments)
    executable = find_browser()
    if not executable:
        raise ToolError("no_capability", "A Chrome, Chromium, or Edge executable is required")
    timeout = float(arguments.get("browser_timeout", 30))
    wait_ms = int(arguments.get("render_wait_ms", 4000))
    if timeout <= 0 or wait_ms < 0:
        raise ToolError("invalid_argument", "Invalid browser time budget")
    with tempfile.TemporaryDirectory(prefix="tool-first-browser-", ignore_cleanup_errors=True) as profile:
        command = [executable, "--headless=new", "--disable-gpu", "--no-first-run",
                   "--no-default-browser-check", "--disable-background-networking",
                   f"--user-data-dir={profile}", f"--virtual-time-budget={wait_ms}", "--dump-dom", url]
        try:
            completed = subprocess.run(command, capture_output=True, timeout=timeout,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as error:
            raise ToolError("transient", "Browser rendering timed out") from error
        if completed.returncode:
            raise ToolError("tool_error", f"Browser exited with code {completed.returncode}")
        return ToolResult(page_data(completed.stdout.decode("utf-8", errors="replace"), url, rendered=True))


def zip_entries(archive):
    infos = archive.infolist()
    if len(infos) > 1000 or sum(info.file_size for info in infos) > 64 * 1024 * 1024:
        raise ToolError("unsupported_format", "Archive exceeds 1000 entries or 64 MiB unpacked")
    for info in infos:
        if info.flag_bits & 1:
            raise ToolError("authentication_required", "Archive requires its password")
    return infos


def inspect_zip(arguments):
    path = Path(arguments["path"]).expanduser().resolve()
    if not path.is_file():
        raise ToolError("missing_data", "Archive file does not exist")
    try:
        with zipfile.ZipFile(path) as archive:
            infos = zip_entries(archive)
            broken = archive.testzip()
            if broken:
                raise ToolError("unsupported_format", "Archive CRC validation failed")
            destination = Path(arguments["extract_to"]).expanduser().resolve() if arguments.get("extract_to") else None
            if destination:
                targets = []
                seen_targets = set()
                for info in infos:
                    name = info.filename.replace("\\", "/")
                    parts = PurePosixPath(name).parts
                    if name.startswith("/") or ".." in parts or any(":" in part for part in parts):
                        raise ToolError("unsupported_format", "Archive contains a path outside the destination")
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        raise ToolError("unsupported_format", "Archive contains a symbolic link")
                    target = (destination / name).resolve()
                    if target in seen_targets:
                        raise ToolError("unsupported_format", "Archive contains duplicate extraction paths")
                    seen_targets.add(target)
                    if not target.is_relative_to(destination) or (target.exists() and not info.is_dir()):
                        raise ToolError("invalid_argument", "Extraction target escapes the destination or already exists")
                    targets.append((info, target))
                for info, target in targets:
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(info) as source, target.open("xb") as output:
                            shutil.copyfileobj(source, output)
            entries = [{"name": info.filename, "size": info.file_size, "directory": info.is_dir()} for info in infos]
    except zipfile.BadZipFile as error:
        raise ToolError("unsupported_format", "Invalid ZIP archive") from error
    return ToolResult({"path": str(path), "entries": entries, "file_count": sum(not info.is_dir() for info in infos),
                       "sha256": file_hash(path), "extracted_to": str(destination) if destination else None})


def read_text(arguments):
    path = Path(arguments["path"]).expanduser().resolve()
    if not path.is_file():
        raise ToolError("missing_data", "Text file does not exist")
    maximum = int(arguments.get("max_bytes", 2 * 1024 * 1024))
    if maximum < 1:
        raise ToolError("invalid_argument", "Text size limit must be positive")
    if path.stat().st_size > maximum:
        raise ToolError("unsupported_format", "Text file exceeds the configured size limit")
    try:
        text = path.read_text(encoding=arguments.get("encoding", "utf-8-sig"))
    except (UnicodeError, LookupError) as error:
        raise ToolError("unsupported_format", "Cannot decode the text file with this encoding") from error
    if "\x00" in text:
        raise ToolError("unsupported_format", "File contains binary data")
    return ToolResult({"path": str(path), "text": text, "sha256": file_hash(path)})


def document_bytes(arguments, kind):
    if kind == "markdown":
        body = arguments["body"]
        if not isinstance(body, str):
            raise ToolError("invalid_argument", "Markdown body must be a string")
        title = arguments.get("title", "")
        text = (str(title).strip() + "\n\n" if title else "") + body
        return (text.rstrip() + "\n").encode("utf-8")
    rows = arguments["rows"]
    if not isinstance(rows, list) or not rows:
        raise ToolError("invalid_argument", "CSV rows must be a nonempty list of dictionaries")
    if any(not isinstance(row, dict) for row in rows):
        raise ToolError("invalid_argument", "CSV rows must be dictionaries")
    if any(not isinstance(key, str) for row in rows for key in row):
        raise ToolError("invalid_argument", "CSV row keys must be strings")
    supplied = arguments.get("fieldnames", [])
    if not isinstance(supplied, list):
        raise ToolError("invalid_argument", "CSV fieldnames must be a list of strings")
    fields = supplied or list(rows[0])
    if not fields or any(not isinstance(key, str) for key in fields) or len(set(fields)) != len(fields):
        raise ToolError("invalid_argument", "CSV fieldnames must contain unique strings")
    allowed = set(fields)
    if any(set(row) - allowed for row in rows):
        raise ToolError("invalid_argument", "CSV rows contain keys absent from fieldnames")
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return stream.getvalue().encode("utf-8-sig")


def write_document(arguments, kind):
    output = Path(arguments["output"]).expanduser().resolve()
    expected_suffix = ".md" if kind == "markdown" else ".csv"
    if output.suffix.casefold() != expected_suffix:
        raise ToolError("invalid_argument", f"This writer produces {expected_suffix} files")
    content = document_bytes(arguments, kind)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        if not output.is_file() or output.read_bytes() != content:
            raise ToolError("invalid_argument", "Output exists with different contents")
    else:
        with output.open("xb") as stream:
            stream.write(content)
    return ToolResult({"path": str(output), "format": kind, "sha256": file_hash(output)})


def write_markdown(arguments):
    return write_document(arguments, "markdown")


def write_csv(arguments):
    return write_document(arguments, "csv")
