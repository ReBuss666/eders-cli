"""HTTP client and Moodle HTML/AJAX parser for eders.manas.edu.kg."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .config import DEFAULT_BASE_URL, load_session, save_session

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:161.0) Gecko/20100101 Firefox/161.0"

MONTH_MAP = {
    # English
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    # Russian
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
    # Turkish
    "ocak": 1, "şubat": 2, "mart": 3, "nisan": 4, "mayıs": 5, "haziran": 6,
    "temmuz": 7, "ağustos": 8, "eylül": 9, "ekim": 10, "kasım": 11, "aralık": 12,
}


class EdersAuthError(RuntimeError):
    """Raised when session is missing, expired, or login fails."""


class EdersSubmitError(RuntimeError):
    """Raised when assignment submission validation or upload fails."""


@dataclass
class CourseInfo:
    id: int
    shortname: str
    fullname: str
    category: str
    hidden: bool
    viewurl: str


@dataclass
class ActivityItem:
    cmid: int
    modtype: str
    name: str
    section: str
    url: str


@dataclass
class AssignmentDetails:
    cmid: int
    name: str
    url: str
    section: str = ""
    intro_text: str = ""
    intro_hash: str = ""
    attachments: list[tuple[str, str]] = field(default_factory=list)
    opened_raw: str = ""
    due_raw: str = ""
    due_ts: int | None = None
    submission_status: str = ""
    grading_status: str = ""
    grade: str = ""
    time_remaining: str = ""
    last_modified: str = ""
    submitted_files: list[str] = field(default_factory=list)
    can_edit: bool = False
    is_draft: bool = False


@dataclass
class SubmissionFormInfo:
    assign_url: str
    form_action: str
    form_fields: dict[str, str]
    itemid: str
    client_id: str
    ctx_id: str
    repo_id: str
    maxbytes: int
    maxfiles: int
    accepted_types: list[str]
    author: str = ""
    areamaxbytes: int = -1


def extract_cmid(url: str) -> int:
    qs = parse_qs(urlparse(url).query)
    if "id" in qs and qs["id"]:
        try:
            return int(qs["id"][0])
        except ValueError:
            pass
    return 0


def parse_moodle_date(raw: str) -> int | None:
    """Parse Moodle date strings across EN/RU/TR locales into Unix timestamp."""
    if not raw:
        return None
    text = re.sub(r"\s+", " ", raw).strip()
    # Try standard English formats first
    for fmt in (
        "%A, %d %B %Y, %I:%M %p",
        "%A, %d %B %Y, %H:%M",
        "%d %B %Y, %I:%M %p",
        "%d %B %Y, %H:%M",
    ):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            pass
    # Multilingual regex fallback: "<day> <month_name> <year>, <HH>:<MM> [AM|PM]"
    m = re.search(
        r"(\d{1,2})\s+([A-Za-zА-Яа-яЁёÇçĞğİıÖöŞşÜü]+)\s+(\d{4})[, ]+(\d{1,2}):(\d{2})(?:\s*(AM|PM|am|pm))?",
        text,
    )
    if not m:
        return None
    day = int(m.group(1))
    month_name = m.group(2).lower()
    year = int(m.group(3))
    hour = int(m.group(4))
    minute = int(m.group(5))
    ampm = (m.group(6) or "").upper()
    month = MONTH_MAP.get(month_name)
    if not month:
        return None
    if ampm == "PM" and hour != 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    try:
        return int(datetime(year, month, day, hour, minute).timestamp())
    except ValueError:
        return None


def _clean_activity_name(link_el: Any) -> str:
    clone = BeautifulSoup(str(link_el), "html.parser")
    for hidden in clone.select(".accesshide, .sr-only"):
        hidden.decompose()
    return " ".join(clone.stripped_strings)


def _extract_balanced_json(text: str, marker: str) -> dict[str, Any] | None:
    idx = text.find(marker)
    if idx == -1:
        return None
    start = text.find("{", idx + len(marker))
    if start == -1:
        return None
    depth = 0
    in_str = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        return None
    return None


class EdersClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: int = 30) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept-Language": "en,ru;q=0.9",
            }
        )
        self.sesskey: str | None = None
        self._load_saved_cookies()

    def _load_saved_cookies(self) -> None:
        data = load_session()
        cookies = data.get("cookies", {})
        if isinstance(cookies, dict):
            domain = urlparse(self.base_url).hostname or ""
            for k, v in cookies.items():
                self.session.cookies.set(k, v, domain=domain)

    def persist_session(self, extra: dict[str, Any] | None = None) -> Path:
        existing = load_session()
        cookies_dict = {c.name: c.value for c in self.session.cookies}
        payload: dict[str, Any] = {
            "base_url": self.base_url,
            "cookies": cookies_dict,
        }
        if extra:
            payload.update(extra)
        elif "username" in existing:
            payload["username"] = existing["username"]
        return save_session(payload)

    def _is_login_page(self, resp: requests.Response) -> bool:
        return "/login/index.php" in resp.url

    def _extract_sesskey(self, html: str) -> str | None:
        m = re.search(r'"sesskey"\s*:\s*"([^"]+)"', html)
        if m:
            return m.group(1)
        m = re.search(r'name="sesskey"\s+value="([^"]+)"', html)
        return m.group(1) if m else None

    def verify_session(self) -> str:
        """Verify current session is authenticated and return sesskey."""
        resp = self.session.get(f"{self.base_url}/my/courses.php", timeout=self.timeout)
        resp.raise_for_status()
        if self._is_login_page(resp):
            raise EdersAuthError("Session expired or not logged in. Run `eders auth`.")
        sk = self._extract_sesskey(resp.text)
        if not sk:
            raise EdersAuthError("Could not extract sesskey. Please re-authenticate via `eders auth`.")
        self.sesskey = sk
        return sk

    def login_with_credentials(self, username: str, password: str) -> str:
        """Authenticate using Moodle username/password + logintoken."""
        self.session.cookies.clear()
        login_url = f"{self.base_url}/login/index.php"
        r1 = self.session.get(login_url, timeout=self.timeout)
        r1.raise_for_status()
        soup = BeautifulSoup(r1.text, "html.parser")
        token_el = soup.select_one('input[name="logintoken"]')
        if not token_el or not token_el.get("value"):
            raise EdersAuthError("Could not find logintoken on login page.")
        payload = {
            "anchor": "",
            "logintoken": str(token_el["value"]),
            "username": username,
            "password": password,
        }
        r2 = self.session.post(login_url, data=payload, timeout=self.timeout, allow_redirects=True)
        r2.raise_for_status()
        if self._is_login_page(r2):
            err_soup = BeautifulSoup(r2.text, "html.parser")
            err_el = err_soup.select_one(".alert-danger, #loginerrormessage")
            msg = err_el.get_text(" ", strip=True) if err_el else "Invalid username or password."
            raise EdersAuthError(msg)
        sk = self.verify_session()
        self.persist_session(extra={"username": username})
        return sk

    def login_with_cookie(self, cookie_input: str) -> str:
        """Authenticate by importing MoodleSession value or full Cookie header string."""
        self.session.cookies.clear()
        domain = urlparse(self.base_url).hostname or ""
        raw = cookie_input.strip()
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        if "=" in raw:
            for part in raw.split(";"):
                part = part.strip()
                if "=" in part:
                    k, v = part.split("=", 1)
                    self.session.cookies.set(k.strip(), v.strip(), domain=domain)
        else:
            self.session.cookies.set("MoodleSession", raw, domain=domain)
        sk = self.verify_session()
        self.persist_session()
        return sk

    def get_courses(self) -> list[CourseInfo]:
        sk = self.sesskey or self.verify_session()
        ajax_url = (
            f"{self.base_url}/lib/ajax/service.php"
            f"?sesskey={sk}&info=core_course_get_enrolled_courses_by_timeline_classification"
        )
        body = [
            {
                "index": 0,
                "methodname": "core_course_get_enrolled_courses_by_timeline_classification",
                "args": {
                    "offset": 0,
                    "limit": 0,
                    "classification": "all",
                    "sort": "fullname",
                    "customfieldname": "",
                    "customfieldvalue": "",
                },
            }
        ]
        resp = self.session.post(ajax_url, json=body, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        if not data or data[0].get("error"):
            err = data[0].get("exception", {}).get("message", "Unknown AJAX error") if data else "Empty response"
            raise EdersAuthError(f"Failed to fetch courses: {err}")
        courses_raw = data[0]["data"].get("courses", [])
        result: list[CourseInfo] = []
        for c in courses_raw:
            result.append(
                CourseInfo(
                    id=int(c["id"]),
                    shortname=str(c.get("shortname", "")),
                    fullname=str(c.get("fullname", "")),
                    category=str(c.get("coursecategory", "")),
                    hidden=bool(c.get("hidden", False)),
                    viewurl=str(c.get("viewurl", f"{self.base_url}/course/view.php?id={c['id']}")),
                )
            )
        return result

    def get_course_activities(self, course_id: int) -> list[ActivityItem]:
        resp = self.session.get(f"{self.base_url}/course/view.php?id={course_id}", timeout=self.timeout)
        resp.raise_for_status()
        if self._is_login_page(resp):
            raise EdersAuthError("Session expired. Run `eders auth`.")
        sk = self._extract_sesskey(resp.text)
        if sk:
            self.sesskey = sk
        soup = BeautifulSoup(resp.text, "html.parser")
        sections = soup.select("li.section.course-section") or soup.select("li.section")
        items: list[ActivityItem] = []
        for sec in sections:
            sec_el = sec.select_one(".sectionname, h3.sectionname, .course-section-header h3")
            sec_name = sec_el.get_text(" ", strip=True) if sec_el else "General"
            for act in sec.select("li.activity"):
                mod_classes = [c for c in act.get("class", []) if c.startswith("modtype_")]
                modtype = mod_classes[0].replace("modtype_", "") if mod_classes else "unknown"
                if modtype not in ("resource", "folder", "url", "assign"):
                    continue
                link = act.select_one("a.aalink, .activityname a, a[href*='/mod/']")
                if not link or not link.get("href"):
                    continue
                href = urljoin(self.base_url, str(link["href"]))
                name = _clean_activity_name(link) or f"{modtype}_{extract_cmid(href)}"
                items.append(
                    ActivityItem(
                        cmid=extract_cmid(href),
                        modtype=modtype,
                        name=name,
                        section=sec_name,
                        url=href,
                    )
                )
        return items

    def resolve_resource_url(self, resource_url: str) -> str | None:
        sep = "&" if "?" in resource_url else "?"
        target = f"{resource_url}{sep}redirect=1"
        resp = self.session.get(target, timeout=self.timeout, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            return urljoin(self.base_url, resp.headers["Location"])
        if resp.status_code == 200:
            ct = resp.headers.get("Content-Type", "")
            if "text/html" not in ct.lower():
                return resp.url
            soup = BeautifulSoup(resp.text, "html.parser")
            for sel, attr in (
                (".resourceworkaround a[href*='pluginfile.php']", "href"),
                ("a[href*='pluginfile.php']", "href"),
                ("object[data*='pluginfile.php']", "data"),
                ("iframe[src*='pluginfile.php']", "src"),
            ):
                el = soup.select_one(sel)
                if el and el.get(attr):
                    return urljoin(self.base_url, str(el[attr]))
        return None

    def resolve_folder_files(self, folder_url: str) -> list[tuple[str, str]]:
        resp = self.session.get(folder_url, timeout=self.timeout)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        files: list[tuple[str, str]] = []
        seen: set[str] = set()
        for a in soup.select(".foldertree a[href*='pluginfile.php'], #region-main a[href*='pluginfile.php']"):
            href = urljoin(self.base_url, str(a["href"]))
            if href in seen:
                continue
            seen.add(href)
            fname = a.get_text(strip=True) or unquote(Path(urlparse(href).path).name)
            files.append((fname, href))
        return files

    def resolve_external_url(self, mod_url: str) -> str:
        sep = "&" if "?" in mod_url else "?"
        resp = self.session.get(f"{mod_url}{sep}redirect=1", timeout=self.timeout, allow_redirects=False)
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            return resp.headers["Location"]
        if resp.status_code == 200:
            soup = BeautifulSoup(resp.text, "html.parser")
            el = soup.select_one(".urlworkaround a[href]")
            if el and el.get("href"):
                return str(el["href"])
        return mod_url

    def download_file(self, url: str, dest_dir: Path, fallback_name: str = "file") -> tuple[Path, int, str]:
        """Stream-download a Moodle pluginfile to dest_dir, returning (path, size, sha256)."""
        dest_dir.mkdir(parents=True, exist_ok=True)
        with self.session.get(url, timeout=max(self.timeout, 60), stream=True) as resp:
            resp.raise_for_status()
            filename = self._filename_from_response(resp, url, fallback_name)
            safe_name = sanitize_filename(filename)
            target = dest_dir / safe_name
            tmp_target = dest_dir / f".{safe_name}.part"
            hasher = hashlib.sha256()
            size = 0
            with tmp_target.open("wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        f.write(chunk)
                        hasher.update(chunk)
                        size += len(chunk)
            tmp_target.replace(target)
            return target, size, hasher.hexdigest()

    @staticmethod
    def _filename_from_response(resp: requests.Response, url: str, fallback: str) -> str:
        cd = resp.headers.get("Content-Disposition", "")
        m_star = re.search(r"filename\*\s*=\s*UTF-8''([^;]+)", cd, re.I)
        if m_star:
            return unquote(m_star.group(1).strip().strip('"'))
        m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
        if m_plain:
            raw = unquote(m_plain.group(1).strip())
            try:
                raw = raw.encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                pass
            return raw
        path_name = unquote(Path(urlparse(resp.url or url).path).name)
        if path_name and path_name != "view.php":
            return path_name
        return fallback

    def get_assignment_details(self, assign_url: str, section: str = "") -> AssignmentDetails:
        resp = self.session.get(assign_url, timeout=self.timeout)
        resp.raise_for_status()
        if self._is_login_page(resp):
            raise EdersAuthError("Session expired. Run `eders auth`.")
        soup = BeautifulSoup(resp.text, "html.parser")
        cmid = extract_cmid(assign_url)
        h1 = soup.select_one("h1.h2, #page-header h1, #region-main h2")
        name = h1.get_text(" ", strip=True) if h1 else f"Assignment_{cmid}"

        # Intro & attachments
        intro_text = ""
        attachments: list[tuple[str, str]] = []
        intro = soup.select_one("#intro.activity-description, #intro, .activity-description")
        if intro:
            seen_att: set[str] = set()
            for a in intro.select("a[href*='pluginfile.php']"):
                href = urljoin(self.base_url, str(a["href"]))
                if "/introattachment/" in href or "/intro/" in href:
                    if href not in seen_att:
                        seen_att.add(href)
                        fname = a.get_text(strip=True) or unquote(Path(urlparse(href).path).name)
                        attachments.append((fname, href))
            # Extract clean text without file attachment tree widget
            intro_clone = BeautifulSoup(str(intro), "html.parser")
            for tree in intro_clone.select("div[id^='assign_files_tree'], .fileuploadsubmission"):
                tree.decompose()
            intro_text = "\n".join(
                line.strip() for line in intro_clone.get_text("\n").splitlines() if line.strip()
            )

        # Dates
        opened_raw = ""
        due_raw = ""
        dates_div = soup.select_one(".activity-dates, [data-region='activity-dates']")
        if dates_div:
            for row in dates_div.select("div"):
                txt = row.get_text(" ", strip=True)
                if not txt:
                    continue
                low = txt.lower()
                if any(k in low for k in ("due:", "срок сдачи:", "son teslim")):
                    due_raw = txt.split(":", 1)[1].strip() if ":" in txt else txt
                elif any(k in low for k in ("opened:", "открыто:", "açıldı:")):
                    opened_raw = txt.split(":", 1)[1].strip() if ":" in txt else txt

        # Status & grade tables
        submission_status = ""
        grading_status = ""
        time_remaining = ""
        last_modified = ""
        grade = ""
        submitted_files: list[str] = []

        for tbl in soup.select("table.generaltable"):
            for tr in tbl.select("tr"):
                th = tr.select_one("th")
                td = tr.select_one("td")
                if not th or not td:
                    continue
                key = th.get_text(" ", strip=True).lower()
                val = td.get_text(" ", strip=True)
                if any(k in key for k in ("submission status", "состояние ответа", "gönderim durumu")):
                    submission_status = val
                elif any(k in key for k in ("grading status", "состояние оценивания", "not verme durumu")):
                    grading_status = val
                elif any(k in key for k in ("due date", "срок сдачи", "son teslim")) and not due_raw:
                    due_raw = val
                elif any(k in key for k in ("time remaining", "оставшееся время", "kalan süre")):
                    time_remaining = val
                elif any(k in key for k in ("last modified", "последнее изменение", "son düzenleme")):
                    last_modified = val
                elif key in ("grade", "оценка", "not"):
                    grade = val.replace("\xa0", " ")
                elif any(k in key for k in ("file submissions", "ответ в виде файла", "dosya gönderimleri")):
                    for a in td.select("a[href*='pluginfile.php']"):
                        submitted_files.append(a.get_text(strip=True))

        can_edit = bool(
            soup.select_one("form[action*='view.php'] input[name='action'][value='editsubmission']")
        )
        is_draft = bool(
            soup.select_one("form[action*='view.php'] input[name='action'][value='submit']")
        ) or ("draft" in submission_status.lower())

        intro_sig = hashlib.sha256(
            (intro_text + "|" + "|".join(u for _, u in attachments)).encode("utf-8")
        ).hexdigest()[:16]

        return AssignmentDetails(
            cmid=cmid,
            name=name,
            url=assign_url,
            section=section,
            intro_text=intro_text,
            intro_hash=intro_sig,
            attachments=attachments,
            opened_raw=opened_raw,
            due_raw=due_raw,
            due_ts=parse_moodle_date(due_raw),
            submission_status=submission_status,
            grading_status=grading_status,
            grade=grade,
            time_remaining=time_remaining,
            last_modified=last_modified,
            submitted_files=submitted_files,
            can_edit=can_edit,
            is_draft=is_draft,
        )

    def get_submission_form_info(self, assign_url: str) -> SubmissionFormInfo:
        sep = "&" if "?" in assign_url else "?"
        edit_url = f"{assign_url}{sep}action=editsubmission"
        resp = self.session.get(edit_url, timeout=self.timeout)
        resp.raise_for_status()
        if self._is_login_page(resp):
            raise EdersAuthError("Session expired. Run `eders auth`.")
        soup = BeautifulSoup(resp.text, "html.parser")
        form = soup.select_one("form.mform")
        if not form:
            raise EdersSubmitError(
                "Submission form not found. Assignment may be closed or does not accept file uploads."
            )

        form_action = urljoin(self.base_url, str(form.get("action") or "/mod/assign/view.php"))
        fields: dict[str, str] = {}
        for inp in form.select("input"):
            name = inp.get("name")
            itype = (inp.get("type") or "").lower()
            if not name or itype in ("submit", "button", "reset", "file"):
                continue
            fields[str(name)] = str(inp.get("value") or "")

        fm = _extract_balanced_json(resp.text, "M.form_filemanager.init(Y,")
        if not fm:
            raise EdersSubmitError("Could not parse Moodle filemanager config on editsubmission page.")

        itemid = str(fm.get("itemid") or fields.get("files_filemanager", ""))
        client_id = str(fm.get("client_id") or "")
        ctx = fm.get("context") or {}
        ctx_id = str(ctx.get("id") or "")
        maxbytes = int(fm.get("maxbytes") or 0)
        areamaxbytes = int(fm.get("areamaxbytes") or -1)
        maxfiles = int(fm.get("maxfiles") or 1)
        author = str(fm.get("author") or "")
        raw_types = fm.get("accepted_types") or []
        if isinstance(raw_types, str):
            accepted_types = [raw_types]
        else:
            accepted_types = [str(t) for t in raw_types]

        repo_id = ""
        repos = (fm.get("filepicker") or {}).get("repositories") or {}
        for rid, rinfo in repos.items():
            if isinstance(rinfo, dict) and rinfo.get("type") == "upload":
                repo_id = str(rid)
                break
        if not repo_id:
            repo_id = "5"

        if not itemid or not client_id or not ctx_id:
            raise EdersSubmitError(
                f"Incomplete filemanager params (itemid={itemid}, client_id={client_id}, ctx_id={ctx_id})."
            )

        return SubmissionFormInfo(
            assign_url=assign_url,
            form_action=form_action,
            form_fields=fields,
            itemid=itemid,
            client_id=client_id,
            ctx_id=ctx_id,
            repo_id=repo_id,
            maxbytes=maxbytes,
            maxfiles=maxfiles,
            accepted_types=accepted_types,
            author=author,
            areamaxbytes=areamaxbytes,
        )

    @staticmethod
    def validate_submission_file(file_path: Path, info: SubmissionFormInfo) -> None:
        if not file_path.is_file():
            raise EdersSubmitError(f"File not found: {file_path}")
        fsize = file_path.stat().st_size
        if fsize == 0:
            raise EdersSubmitError("File is empty (0 bytes).")
        if info.maxbytes > 0 and fsize > info.maxbytes:
            mb_file = fsize / (1024 * 1024)
            mb_limit = info.maxbytes / (1024 * 1024)
            raise EdersSubmitError(
                f"File size ({mb_file:.2f} MB) exceeds Moodle limit ({mb_limit:.2f} MB)."
            )
        if info.accepted_types and "*" not in info.accepted_types:
            ext = file_path.suffix.lower()
            allowed_exts = {t.lower() for t in info.accepted_types if t.startswith(".")}
            if allowed_exts and ext not in allowed_exts:
                raise EdersSubmitError(
                    f"File extension '{ext}' is not allowed. Accepted: {', '.join(sorted(allowed_exts))}"
                )

    def submit_assignment_file(
        self,
        info: SubmissionFormInfo,
        file_path: Path,
        confirm_draft_cb: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Upload file to draft area, save submission, and optionally finalize Draft -> Submitted."""
        sesskey = info.form_fields.get("sesskey") or self.sesskey or self.verify_session()
        upload_url = f"{self.base_url}/repository/repository_ajax.php?action=upload"
        mime_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"

        data: list[tuple[str, str]] = [
            ("sesskey", sesskey),
            ("repo_id", info.repo_id),
            ("itemid", info.itemid),
            ("author", info.author),
            ("savepath", "/"),
            ("title", file_path.name),
            ("ctx_id", info.ctx_id),
            ("client_id", info.client_id),
            ("maxbytes", str(info.maxbytes)),
            ("areamaxbytes", str(info.areamaxbytes)),
            ("env", "filemanager"),
        ]
        if info.accepted_types:
            for t in info.accepted_types:
                data.append(("accepted_types[]", t))
        else:
            data.append(("accepted_types[]", "*"))

        with file_path.open("rb") as fp:
            files = {"repo_upload_file": (file_path.name, fp, mime_type)}
            up_resp = self.session.post(upload_url, data=data, files=files, timeout=max(self.timeout, 120))
        up_resp.raise_for_status()
        try:
            up_json = up_resp.json()
        except ValueError as exc:
            raise EdersSubmitError(f"Unexpected upload response: {up_resp.text[:300]}") from exc
        if isinstance(up_json, dict) and up_json.get("error"):
            raise EdersSubmitError(f"Moodle upload error: {up_json['error']}")

        # Step 2: Save submission form
        save_payload = dict(info.form_fields)
        save_payload["action"] = "savesubmission"
        save_payload["files_filemanager"] = info.itemid
        save_payload["submitbutton"] = "Save changes"

        save_resp = self.session.post(
            info.form_action, data=save_payload, timeout=self.timeout, allow_redirects=True
        )
        save_resp.raise_for_status()

        soup = BeautifulSoup(save_resp.text, "html.parser")
        err_el = soup.select_one(".alert-danger")
        if err_el:
            raise EdersSubmitError(f"Save submission failed: {err_el.get_text(' ', strip=True)}")

        # Step 3: Check if assignment is in Draft state requiring separate `action=submit`
        submit_btn = soup.select_one("form[action*='view.php'] input[name='action'][value='submit']")
        finalized = True
        if submit_btn:
            finalized = False
            should_finalize = confirm_draft_cb() if confirm_draft_cb else False
            if should_finalize:
                self._finalize_draft_submission(info.assign_url)
                finalized = True

        details = self.get_assignment_details(info.assign_url)
        return {
            "uploaded_file": file_path.name,
            "finalized": finalized,
            "submission_status": details.submission_status,
            "last_modified": details.last_modified,
            "submitted_files": details.submitted_files,
        }

    def _finalize_draft_submission(self, assign_url: str) -> None:
        sep = "&" if "?" in assign_url else "?"
        confirm_url = f"{assign_url}{sep}action=submit"
        r1 = self.session.get(confirm_url, timeout=self.timeout)
        r1.raise_for_status()
        soup = BeautifulSoup(r1.text, "html.parser")
        form = soup.select_one("form.mform") or soup.select_one("form[action*='view.php']")
        if not form:
            raise EdersSubmitError("Could not find final submit confirmation form.")
        action = urljoin(self.base_url, str(form.get("action") or "/mod/assign/view.php"))
        payload: dict[str, str] = {}
        for inp in form.select("input"):
            name = inp.get("name")
            itype = (inp.get("type") or "").lower()
            if not name or itype in ("button", "reset"):
                continue
            if itype == "checkbox":
                # Accept submission statement checkbox if required
                payload[str(name)] = str(inp.get("value") or "1")
            elif itype == "submit":
                if "cancel" not in name.lower():
                    payload[str(name)] = str(inp.get("value") or "Continue")
            else:
                payload[str(name)] = str(inp.get("value") or "")
        r2 = self.session.post(action, data=payload, timeout=self.timeout, allow_redirects=True)
        r2.raise_for_status()


def sanitize_filename(name: str, max_len: int = 120) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > max_len:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 10:
            cleaned = stem[: max_len - len(ext) - 1].rstrip() + "." + ext
        else:
            cleaned = cleaned[:max_len].rstrip()
    return cleaned or "unnamed"
