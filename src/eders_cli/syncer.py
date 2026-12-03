"""Smart course synchronizer for eders-cli."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from .client import ActivityItem, AssignmentDetails, EdersClient, sanitize_filename
from .config import CourseConfig
from .db import StateDB

SUBDIRS = ("lectures", "labs", "homeworks", "materials")


@dataclass
class SyncReport:
    course_alias: str
    course_name: str
    downloaded: list[str] = field(default_factory=list)
    skipped: int = 0
    updated_assignments: list[str] = field(default_factory=list)
    links_updated: bool = False
    errors: list[str] = field(default_factory=list)


def _classify_resource_subdir(item: ActivityItem, filename: str = "") -> str:
    name_low = item.name.lower()
    file_low = filename.lower()

    # Check Moodle activity title first (e.g. "16-тапшырма" whose file is named "Lab_12_1.pdf")
    if any(k in name_low for k in ("тапшырма", "ташырма", "odev", "ödev", "homework", "zadanie")):
        return "homeworks"
    if any(k in name_low for k in ("практика", "practica", "practice", "practics", "lab", "лаб")):
        return "labs"
    if any(
        k in name_low
        for k in ("лекц", "leksiya", "lecture", "сабак", "presentation", "презентация")
    ):
        return "lectures"

    # Fallback to filename
    if any(k in file_low for k in ("тапшырма", "ташырма", "odev", "ödev", "homework", "zadanie")):
        return "homeworks"
    if any(k in file_low for k in ("практика", "practica", "practice", "practics", "lab", "лаб")):
        return "labs"
    if any(
        k in file_low
        for k in ("лекц", "leksiya", "lecture", "сабак", "presentation", "презентация")
    ) or file_low.endswith((".ppt", ".pptx")):
        return "lectures"
    return "materials"


def _find_existing_in_course(course_root: Path, filename: str) -> Path | None:
    safe = sanitize_filename(filename)
    for sub in SUBDIRS:
        candidate = course_root / sub / safe
        if candidate.is_file():
            return candidate
    return None


def _make_assign_dirname(index: int, name: str) -> str:
    slug = re.sub(r"[^\w\s-]", "", name, flags=re.UNICODE).strip()
    slug = re.sub(r"\s+", "_", slug)[:60].strip("_")
    if not slug:
        slug = f"task_{index}"
    return f"{index:02d}_{slug}"


def _render_task_md(details: AssignmentDetails) -> str:
    lines = [
        f"# {details.name}",
        "",
        f"- **URL**: {details.url}",
    ]
    if details.section:
        lines.append(f"- **Section**: {details.section}")
    if details.opened_raw:
        lines.append(f"- **Opened**: {details.opened_raw}")
    if details.due_raw:
        lines.append(f"- **Due**: {details.due_raw}")
    if details.submission_status:
        lines.append(f"- **Status**: {details.submission_status}")
    if details.grade:
        lines.append(f"- **Grade**: {details.grade}")
    if details.attachments:
        lines.append("")
        lines.append("## Attached files")
        for fname, _ in details.attachments:
            lines.append(f"- `{fname}`")
    if details.intro_text:
        lines.append("")
        lines.append("## Description")
        lines.append("")
        lines.append(details.intro_text)
    lines.append("")
    return "\n".join(lines)


def _render_links_md(course_name: str, grouped_links: dict[str, list[tuple[str, str]]]) -> str:
    lines = [f"# External Links — {course_name}", ""]
    for section, items in grouped_links.items():
        if not items:
            continue
        lines.append(f"## {section}")
        lines.append("")
        for title, url in items:
            lines.append(f"- [{title}]({url})")
        lines.append("")
    return "\n".join(lines)


def sync_course(client: EdersClient, db: StateDB, course: CourseConfig) -> SyncReport:
    report = SyncReport(course_alias=course.alias, course_name=course.name)
    root = course.resolved_path
    for sub in SUBDIRS:
        (root / sub).mkdir(parents=True, exist_ok=True)

    try:
        activities = client.get_course_activities(course.id)
    except Exception as exc:
        report.errors.append(f"Failed to load course page: {exc}")
        return report

    links_by_section: dict[str, list[tuple[str, str]]] = {}
    assign_counter = 0

    for item in activities:
        try:
            if item.modtype == "resource":
                _sync_resource(client, db, course, root, item, report)
            elif item.modtype == "folder":
                _sync_folder(client, db, course, root, item, report)
            elif item.modtype == "url":
                real_url = client.resolve_external_url(item.url)
                links_by_section.setdefault(item.section, []).append((item.name, real_url))
            elif item.modtype == "assign":
                assign_counter += 1
                _sync_assignment(client, db, course, root, item, assign_counter, report)
        except Exception as exc:
            report.errors.append(f"[{item.modtype}] {item.name}: {exc}")

    # Write materials/LINKS.md if the course has external URLs
    if links_by_section:
        links_md = _render_links_md(course.name, links_by_section)
        links_path = root / "materials" / "LINKS.md"
        old_text = links_path.read_text(encoding="utf-8") if links_path.exists() else None
        if old_text != links_md:
            links_path.write_text(links_md, encoding="utf-8")
            report.links_updated = True

    return report


def _sync_resource(
    client: EdersClient,
    db: StateDB,
    course: CourseConfig,
    root: Path,
    item: ActivityItem,
    report: SyncReport,
) -> None:
    file_url = client.resolve_resource_url(item.url)
    if not file_url:
        report.errors.append(f"Could not resolve file URL for resource '{item.name}'")
        return

    rec = db.get_synced_file(course.id, item.cmid, file_url)
    if rec and Path(rec["local_path"]).is_file():
        report.skipped += 1
        return

    url_filename = unquote(Path(urlparse(file_url).path).name)
    if url_filename:
        existing = _find_existing_in_course(root, url_filename)
        if existing:
            db.upsert_synced_file(
                course.id, item.cmid, "resource", file_url, str(existing), existing.stat().st_size
            )
            report.skipped += 1
            return

    subdir = _classify_resource_subdir(item, url_filename)
    dest_dir = root / subdir
    saved_path, size, digest = client.download_file(file_url, dest_dir, fallback_name=item.name)
    db.upsert_synced_file(course.id, item.cmid, "resource", file_url, str(saved_path), size, digest)
    report.downloaded.append(str(saved_path.relative_to(root)))


def _sync_folder(
    client: EdersClient,
    db: StateDB,
    course: CourseConfig,
    root: Path,
    item: ActivityItem,
    report: SyncReport,
) -> None:
    files = client.resolve_folder_files(item.url)
    folder_dir = root / "materials" / sanitize_filename(item.name)
    for fname, furl in files:
        rec = db.get_synced_file(course.id, item.cmid, furl)
        if rec and Path(rec["local_path"]).is_file():
            report.skipped += 1
            continue
        candidate = folder_dir / sanitize_filename(fname)
        if candidate.is_file():
            db.upsert_synced_file(
                course.id, item.cmid, "folder", furl, str(candidate), candidate.stat().st_size
            )
            report.skipped += 1
            continue
        saved_path, size, digest = client.download_file(furl, folder_dir, fallback_name=fname)
        db.upsert_synced_file(course.id, item.cmid, "folder", furl, str(saved_path), size, digest)
        report.downloaded.append(str(saved_path.relative_to(root)))


def _sync_assignment(
    client: EdersClient,
    db: StateDB,
    course: CourseConfig,
    root: Path,
    item: ActivityItem,
    index: int,
    report: SyncReport,
) -> None:
    details = client.get_assignment_details(item.url, section=item.section)
    prev = db.get_assignment(details.cmid)

    if prev and prev.get("local_dir") and Path(prev["local_dir"]).is_dir():
        assign_dir = Path(prev["local_dir"])
    else:
        assign_dir = root / "homeworks" / _make_assign_dirname(index, details.name)
        assign_dir.mkdir(parents=True, exist_ok=True)

    changed = prev is None or prev.get("intro_hash") != details.intro_hash

    # Download teacher attachments
    for fname, furl in details.attachments:
        rec = db.get_synced_file(course.id, details.cmid, furl)
        if rec and Path(rec["local_path"]).is_file():
            report.skipped += 1
            continue
        candidate = assign_dir / sanitize_filename(fname)
        if candidate.is_file():
            db.upsert_synced_file(
                course.id, details.cmid, "assign_att", furl, str(candidate), candidate.stat().st_size
            )
            report.skipped += 1
            continue
        saved_path, size, digest = client.download_file(furl, assign_dir, fallback_name=fname)
        db.upsert_synced_file(
            course.id, details.cmid, "assign_att", furl, str(saved_path), size, digest
        )
        report.downloaded.append(str(saved_path.relative_to(root)))
        changed = True

    # Write TASK.md if there is text or metadata
    task_md = _render_task_md(details)
    task_md_path = assign_dir / "TASK.md"
    old_md = task_md_path.read_text(encoding="utf-8") if task_md_path.exists() else None
    if old_md != task_md:
        task_md_path.write_text(task_md, encoding="utf-8")
        if prev is not None and hashlib.sha256((old_md or "").encode()).hexdigest() != hashlib.sha256(task_md.encode()).hexdigest():
            changed = True

    db.upsert_assignment(
        {
            "cmid": details.cmid,
            "course_id": course.id,
            "course_alias": course.alias,
            "name": details.name,
            "section": details.section,
            "url": details.url,
            "due_raw": details.due_raw,
            "due_ts": details.due_ts,
            "submission_status": details.submission_status,
            "grading_status": details.grading_status,
            "grade": details.grade,
            "time_remaining": details.time_remaining,
            "intro_hash": details.intro_hash,
            "local_dir": str(assign_dir),
        }
    )

    if changed:
        report.updated_assignments.append(details.name)
