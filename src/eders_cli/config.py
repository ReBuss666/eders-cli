"""Configuration and secure session storage (~/.config/eders-cli/)."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

DEFAULT_BASE_URL = "https://eders.manas.edu.kg"

NON_CORE_PREFIXES = (
    "FLS-",
    "ING-",
    "TUR-",
    "TAR-",
    "HUK-",
    "BED-",
    "RUS-",
    "KYR-",
    "KAZ-",
    "MAN-",
    "ATA-",
)

NON_CORE_KEYWORDS = (
    "философ",
    "felsefe",
    "english",
    "ingilizce",
    "manas studies",
    "manas tanıtımı",
    "манас таануу",
    "tarih",
    "истори",
    "hukuk",
    "право",
    "beden eğitimi",
    "физкульт",
)


def get_config_dir() -> Path:
    env_dir = os.environ.get("EDERS_CONFIG_DIR")
    if env_dir:
        path = Path(env_dir).expanduser()
    else:
        path = Path.home() / ".config" / "eders-cli"
    path.mkdir(parents=True, exist_ok=True)
    _chmod_safe(path, 0o700)
    return path


def _chmod_safe(path: Path, mode: int) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def get_config_path() -> Path:
    return get_config_dir() / "config.toml"


def get_session_path() -> Path:
    return get_config_dir() / "session.json"


def get_db_path() -> Path:
    return get_config_dir() / "state.db"


@dataclass
class CourseConfig:
    id: int
    alias: str
    name: str
    path: str

    @property
    def resolved_path(self) -> Path:
        return Path(self.path).expanduser().resolve()


@dataclass
class AppConfig:
    base_url: str = DEFAULT_BASE_URL
    courses: list[CourseConfig] = field(default_factory=list)

    def find_course(self, query: str) -> CourseConfig | None:
        q = query.strip().lower()
        for c in self.courses:
            if c.alias.lower() == q or str(c.id) == q:
                return c
        for c in self.courses:
            if q in c.name.lower() or q in c.alias.lower():
                return c
        return None


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def load_config() -> AppConfig:
    path = get_config_path()
    if not path.exists():
        return AppConfig()
    with path.open("rb") as f:
        raw = tomllib.load(f)
    base_url = str(raw.get("base_url", DEFAULT_BASE_URL)).rstrip("/")
    courses: list[CourseConfig] = []
    for item in raw.get("courses", []):
        courses.append(
            CourseConfig(
                id=int(item["id"]),
                alias=str(item["alias"]),
                name=str(item.get("name", item["alias"])),
                path=str(item["path"]),
            )
        )
    return AppConfig(base_url=base_url, courses=courses)


def save_config(cfg: AppConfig) -> Path:
    path = get_config_path()
    lines = [
        f'base_url = "{_toml_escape(cfg.base_url.rstrip("/"))}"',
        "",
    ]
    for c in cfg.courses:
        lines.extend(
            [
                "[[courses]]",
                f"id = {c.id}",
                f'alias = "{_toml_escape(c.alias)}"',
                f'name = "{_toml_escape(c.name)}"',
                f'path = "{_toml_escape(c.path)}"',
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    _chmod_safe(path, 0o600)
    return path


def load_session() -> dict[str, Any]:
    path = get_session_path()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def save_session(data: dict[str, Any]) -> Path:
    path = get_session_path()
    # Create/overwrite with 0o600 permissions atomically where possible
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    mode = stat.S_IRUSR | stat.S_IWUSR
    if os.name == "posix":
        fd = os.open(str(path), flags, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        _chmod_safe(path, 0o600)
    else:
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def is_non_core_course(shortname: str, fullname: str, category: str = "") -> bool:
    s_up = shortname.upper().strip()
    if any(s_up.startswith(pref) for pref in NON_CORE_PREFIXES):
        return True
    combined = f"{shortname} {fullname}".lower()
    if any(kw in combined for kw in NON_CORE_KEYWORDS):
        return True
    if "universite secmeli" in category.lower():
        return True
    return False
