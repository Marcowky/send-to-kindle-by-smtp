#!/usr/bin/env python3
"""Send-to-Kindle helper pipeline.

Workflow:
1) scan: discover ebooks and extract title/author into CSV for manual correction.
2) upload: read corrected CSV, optionally rewrite EPUB metadata, then email to Kindle.
"""

from __future__ import annotations

import argparse
import csv
import getpass
import unicodedata
import os
import re
import smtplib
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable, Optional

SUPPORTED_EXTS = {".epub", ".pdf", ".doc", ".docx", ".rtf", ".txt", ".html", ".htm"}
CSV_COLUMNS = [
    "enabled",
    "file_path",
    "file_name",
    "title",
    "author",
    "status",
    "last_error",
]
NS = {
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "dc": "http://purl.org/dc/elements/1.1/",
    "opf": "http://www.idpf.org/2007/opf",
}


def parse_scalar(value: str) -> object:
    v = value.strip()
    if not v:
        return ""
    if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")):
        return v[1:-1]
    low = v.lower()
    if low in {"true", "yes", "on"}:
        return True
    if low in {"false", "no", "off"}:
        return False
    if re.fullmatch(r"-?\d+", v):
        try:
            return int(v)
        except ValueError:
            return v
    return v


def load_config_yaml(config_path: Path) -> dict[str, object]:
    """Load a small subset of YAML (top-level keys + one-level nested mapping)."""
    if not config_path.exists():
        return {}

    data: dict[str, object] = {}
    parent_key: Optional[str] = None

    with config_path.open("r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.rstrip("\n")
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if ":" not in stripped:
                continue

            indent = len(line) - len(line.lstrip(" "))
            key, value = stripped.split(":", 1)
            key = key.strip()
            value = value.strip()

            if indent == 0:
                if value == "":
                    data[key] = {}
                    parent_key = key
                else:
                    data[key] = parse_scalar(value)
                    parent_key = None
                continue

            if indent > 0 and parent_key and isinstance(data.get(parent_key), dict):
                data[parent_key][key] = parse_scalar(value)

    return data


def config_get(config: dict[str, object], key: str, default: object = "") -> object:
    if key in config:
        return config[key]
    smtp = config.get("smtp")
    if isinstance(smtp, dict) and key.startswith("smtp_"):
        nested_key = key[len("smtp_") :]
        return smtp.get(nested_key, default)
    return default


@dataclass
class BookRecord:
    enabled: str
    file_path: str
    file_name: str
    title: str
    author: str
    status: str = ""
    last_error: str = ""

    @classmethod
    def from_row(cls, row: dict[str, str]) -> "BookRecord":
        norm = {k: (row.get(k, "") or "").strip() for k in CSV_COLUMNS}
        return cls(**norm)

    def to_row(self) -> dict[str, str]:
        return {
            "enabled": self.enabled,
            "file_path": self.file_path,
            "file_name": self.file_name,
            "title": self.title,
            "author": self.author,
            "status": self.status,
            "last_error": self.last_error,
        }


def clean_filename_stem(stem: str) -> str:
    # Remove trailing source markers commonly found in downloaded files.
    cleaned = re.sub(r"\s*\((z-library|1lib|z-lib|epubw\.com).*?\)\s*$", "", stem, flags=re.I)
    cleaned = re.sub(r"\s*\(\d+\)\s*$", "", cleaned)
    return cleaned.strip() or stem


def guess_title_author_from_filename(path: Path) -> tuple[str, str]:
    stem = clean_filename_stem(path.stem)
    # Pattern: "Title (Author...)"
    m = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", stem)
    if m:
        title = m.group(1).strip() or stem
        author = m.group(2).strip()
        return title, author
    return stem, ""


def read_epub_opf_path(epub_path: Path) -> Optional[str]:
    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            container = zf.read("META-INF/container.xml")
            root = ET.fromstring(container)
            elem = root.find("container:rootfiles/container:rootfile", NS)
            if elem is None:
                return None
            return elem.attrib.get("full-path")
    except Exception:
        return None


def extract_epub_metadata(epub_path: Path) -> tuple[str, str]:
    title = ""
    author = ""
    opf_path = read_epub_opf_path(epub_path)
    if not opf_path:
        return title, author

    try:
        with zipfile.ZipFile(epub_path, "r") as zf:
            opf = zf.read(opf_path)
        root = ET.fromstring(opf)
        metadata = root.find("opf:metadata", NS)
        if metadata is None:
            return title, author

        title_el = metadata.find("dc:title", NS)
        if title_el is not None and title_el.text:
            title = title_el.text.strip()

        creators = [el.text.strip() for el in metadata.findall("dc:creator", NS) if el.text and el.text.strip()]
        if creators:
            author = "; ".join(creators)
    except Exception:
        return "", ""

    return title, author


def list_ebooks(root: Path) -> list[Path]:
    files: list[Path] = []
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
            files.append(p)
    return sorted(files)


def load_existing_csv(csv_path: Path) -> dict[str, BookRecord]:
    if not csv_path.exists():
        return {}
    existing: dict[str, BookRecord] = {}
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rec = BookRecord.from_row(row)
            if rec.file_path:
                existing[rec.file_path] = rec
    return existing


def write_csv(csv_path: Path, records: Iterable[BookRecord]) -> None:
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for rec in records:
            writer.writerow(rec.to_row())


def build_records(root: Path, csv_path: Path) -> list[BookRecord]:
    existing = load_existing_csv(csv_path)
    records: list[BookRecord] = []

    for p in list_ebooks(root):
        rel_path = str(p.relative_to(root))
        old = existing.get(rel_path)

        guessed_title, guessed_author = guess_title_author_from_filename(p)
        title, author = guessed_title, guessed_author

        if p.suffix.lower() == ".epub":
            epub_title, epub_author = extract_epub_metadata(p)
            if epub_title:
                title = epub_title
            if epub_author:
                author = epub_author

        if old:
            # Keep user edits.
            rec = BookRecord(
                enabled=old.enabled or "1",
                file_path=rel_path,
                file_name=p.name,
                title=old.title or title,
                author=old.author or author,
                status="",
                last_error="",
            )
        else:
            rec = BookRecord(
                enabled="1",
                file_path=rel_path,
                file_name=p.name,
                title=title,
                author=author,
            )
        records.append(rec)

    return records


def is_enabled(flag: str) -> bool:
    return (flag or "").strip().lower() in {"1", "true", "yes", "y"}


def sanitize_author(author: str) -> str:
    return re.sub(r"\s+", " ", (author or "").strip())


def sanitize_title_for_filename(title: str) -> str:
    # Keep unicode, remove filename-illegal characters.
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", (title or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip().rstrip(".")
    return cleaned or "untitled"


def build_attachment_filename(title: str, source_path: Path) -> str:
    ext = source_path.suffix or ""
    return f"{sanitize_title_for_filename(title)}{ext}"


def normalize_rel_path(path_str: str) -> str:
    return unicodedata.normalize("NFC", path_str)


def build_normalized_path_index(root: Path) -> dict[str, Path]:
    index: dict[str, Path] = {}
    for p in list_ebooks(root):
        rel = str(p.relative_to(root))
        index[normalize_rel_path(rel)] = p
    return index


def resolve_book_path(root: Path, rel_path: str, path_index: dict[str, Path]) -> Path:
    direct = root / rel_path
    if direct.exists():
        return direct
    return path_index.get(normalize_rel_path(rel_path), direct)


def rewrite_epub_metadata(src_path: Path, title: str, author: str) -> Path:
    """Create a temp EPUB with updated dc:title and dc:creator fields."""
    opf_path = read_epub_opf_path(src_path)
    if not opf_path:
        return src_path

    tmp_dir = Path(tempfile.gettempdir())
    out_path = tmp_dir / f"kindle-{uuid.uuid4().hex}.epub"

    with zipfile.ZipFile(src_path, "r") as zin:
        opf_data = zin.read(opf_path)
        root = ET.fromstring(opf_data)
        metadata = root.find("opf:metadata", NS)
        if metadata is None:
            return src_path

        title_el = metadata.find("dc:title", NS)
        if title_el is None:
            title_el = ET.SubElement(metadata, f"{{{NS['dc']}}}title")
        title_el.text = title

        for creator_el in metadata.findall("dc:creator", NS):
            metadata.remove(creator_el)
        if author:
            creator = ET.SubElement(metadata, f"{{{NS['dc']}}}creator")
            creator.text = author

        new_opf = ET.tostring(root, encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(out_path, "w") as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                if info.filename == opf_path:
                    data = new_opf
                zout.writestr(info, data)

    return out_path


def send_book(
    *,
    smtp_host: str,
    smtp_port: int,
    smtp_user: str,
    smtp_pass: str,
    sender: str,
    kindle_to: str,
    book_path: Path,
    attachment_filename: str,
    title: str,
    author: str,
) -> None:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = kindle_to
    msg["Subject"] = title

    body = f"Title: {title}\n"
    if author:
        body += f"Author: {author}\n"
    msg.set_content(body)

    with book_path.open("rb") as f:
        data = f.read()
    msg.add_attachment(
        data,
        maintype="application",
        subtype="epub+zip" if book_path.suffix.lower() == ".epub" else "octet-stream",
        filename=attachment_filename,
    )

    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=60) as server:
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)


def cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    csv_path = Path(args.csv).expanduser().resolve()

    records = build_records(root, csv_path)
    write_csv(csv_path, records)

    print(f"CSV generated: {csv_path}")
    print(f"Books discovered: {len(records)}")
    print("Now edit title/author in CSV, then run upload.")
    return 0


def cmd_upload(args: argparse.Namespace) -> int:
    root = Path(args.root).expanduser().resolve()
    csv_path = Path(args.csv).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve()
    config = load_config_yaml(config_path)

    smtp_host = str(args.smtp_host or config_get(config, "smtp_host", "")).strip()
    smtp_port_val = args.smtp_port if args.smtp_port is not None else config_get(config, "smtp_port", 465)
    smtp_user = str(args.smtp_user or config_get(config, "smtp_user", "")).strip()
    sender = str(args.sender or config_get(config, "sender", "")).strip()
    kindle_to = str(args.kindle_to or config_get(config, "kindle_to", "")).strip()

    try:
        smtp_port = int(smtp_port_val)
    except (TypeError, ValueError):
        print(f"Invalid smtp_port: {smtp_port_val}")
        return 2

    missing = []
    if not smtp_host:
        missing.append("smtp_host")
    if not smtp_user:
        missing.append("smtp_user")
    if not sender:
        missing.append("sender")
    if not kindle_to:
        missing.append("kindle_to")
    if missing:
        print(f"Missing required config values: {', '.join(missing)}")
        print(f"Please fill {config_path} or pass CLI args.")
        return 2

    smtp_pass: Optional[str] = None
    if not args.dry_run:
        smtp_pass = str(args.smtp_pass or config_get(config, "smtp_pass", "")).strip() or os.getenv("KINDLE_SMTP_PASS")
        if not smtp_pass:
            try:
                smtp_pass = getpass.getpass("SMTP password (or app password): ")
            except (EOFError, KeyboardInterrupt):
                print(f"Missing SMTP password. Set in {config_path}, use --smtp-pass, or export KINDLE_SMTP_PASS.")
                return 2

    rows: list[BookRecord] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows.append(BookRecord.from_row(row))
    path_index = build_normalized_path_index(root)

    sent = 0
    skipped = 0
    failed = 0

    try:
        for rec in rows:
            if not is_enabled(rec.enabled):
                skipped += 1
                continue
            if rec.status.strip().lower() == "sent" and not args.resend_sent:
                skipped += 1
                continue

            progress_updated = False
            src_path = resolve_book_path(root, rec.file_path, path_index)
            if not src_path.exists():
                rec.status = "failed"
                rec.last_error = "File not found"
                failed += 1
                write_csv(csv_path, rows)
                continue

            title = (rec.title or src_path.stem).strip()
            author = sanitize_author(rec.author)
            attachment_filename = build_attachment_filename(title, src_path)

            temp_path: Optional[Path] = None
            upload_path = src_path

            try:
                if args.dry_run:
                    rec.status = "dry-run"
                    rec.last_error = ""
                    sent += 1
                    progress_updated = True
                    print(
                        f"[dry-run] {rec.file_name} -> title='{title}' author='{author}' "
                        f"attachment='{attachment_filename}'"
                    )
                    continue

                if args.rewrite_epub_metadata and src_path.suffix.lower() == ".epub":
                    temp_path = rewrite_epub_metadata(src_path, title, author)
                    upload_path = temp_path

                send_book(
                    smtp_host=smtp_host,
                    smtp_port=smtp_port,
                    smtp_user=smtp_user,
                    smtp_pass=smtp_pass or "",
                    sender=sender,
                    kindle_to=kindle_to,
                    book_path=upload_path,
                    attachment_filename=attachment_filename,
                    title=title,
                    author=author,
                )

                rec.status = "sent"
                rec.last_error = ""
                sent += 1
                progress_updated = True
                print(f"[sent] {rec.file_name}")
            except Exception as exc:
                rec.status = "failed"
                rec.last_error = str(exc)
                failed += 1
                progress_updated = True
                print(f"[failed] {rec.file_name}: {exc}")
            finally:
                if temp_path and temp_path.exists() and temp_path != src_path:
                    try:
                        temp_path.unlink()
                    except OSError:
                        pass
                if progress_updated:
                    write_csv(csv_path, rows)
    except KeyboardInterrupt:
        write_csv(csv_path, rows)
        print("\nInterrupted by user. Progress has been saved.")
        print(f"CSV updated: {csv_path}")
        return 130

    write_csv(csv_path, rows)
    print(f"Upload done. sent={sent}, failed={failed}, skipped={skipped}")
    print(f"CSV updated: {csv_path}")
    return 0 if failed == 0 else 2


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate CSV and upload ebooks to Send to Kindle.")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="Scan ebooks and generate CSV")
    scan.add_argument("--root", default=".", help="Root folder to scan (default: current dir)")
    scan.add_argument("--csv", default="kindle_books.csv", help="CSV output path")
    scan.set_defaults(func=cmd_scan)

    upload = sub.add_parser("upload", help="Upload books based on edited CSV")
    upload.add_argument("--root", default=".", help="Root folder that contains ebooks")
    upload.add_argument("--csv", default="kindle_books.csv", help="CSV path")
    upload.add_argument("--config", default="config.yaml", help="Config YAML path (default: config.yaml)")
    upload.add_argument("--smtp-host", help="SMTP host, e.g. smtp.gmail.com (overrides config)")
    upload.add_argument("--smtp-port", type=int, help="SMTP SSL port (overrides config)")
    upload.add_argument("--smtp-user", help="SMTP login username (overrides config)")
    upload.add_argument("--smtp-pass", help="SMTP password or app password (or set KINDLE_SMTP_PASS)")
    upload.add_argument("--sender", help="From email, must be approved in Amazon (overrides config)")
    upload.add_argument("--kindle-to", help="Your Send-to-Kindle address (overrides config)")
    upload.add_argument(
        "--rewrite-epub-metadata",
        action="store_true",
        help="Rewrite EPUB title/author from CSV before sending",
    )
    upload.add_argument(
        "--resend-sent",
        action="store_true",
        help="Resend rows already marked as sent",
    )
    upload.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate CSV and show what would be sent without sending emails",
    )
    upload.set_defaults(func=cmd_upload)

    return parser


def main() -> int:
    parser = make_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
