"""Command-line interface for eders-cli."""

from __future__ import annotations

import argparse
import getpass
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from . import __version__
from .client import EdersAuthError, EdersClient, EdersSubmitError
from .config import (
    AppConfig,
    CourseConfig,
    DEFAULT_BASE_URL,
    get_config_path,
    get_session_path,
    is_non_core_course,
    load_config,
    save_config,
)
from .db import StateDB
from .syncer import sync_course

console = Console()


def _format_remaining(due_ts: int | None, submission_status: str, fallback: str) -> str:
    low = submission_status.lower()
    if "submitted" in low or "отправлено" in low or "gönderildi" in low:
        return "[green]—[/green]"
    if not due_ts:
        return fallback or "—"
    delta = due_ts - int(time.time())
    if delta < 0:
        days = abs(delta) // 86400
        hours = (abs(delta) % 86400) // 3600
        return f"[red]просрочено {days}д {hours}ч[/red]"
    days = delta // 86400
    hours = (delta % 86400) // 3600
    mins = (delta % 3600) // 60
    if days > 0:
        color = "yellow" if days <= 3 else "cyan"
        return f"[{color}]{days}д {hours}ч[/{color}]"
    return f"[bold red]{hours}ч {mins}м[/bold red]"


def _format_status(submission_status: str, grading_status: str, grade: str) -> str:
    if grade:
        return f"[bold green]Оценено: {grade}[/bold green]"
    low = submission_status.lower()
    if "draft" in low or "черновик" in low or "taslak" in low:
        return "[yellow]Черновик (Draft)[/yellow]"
    if "submitted" in low or "отправлено" in low or "gönderildi" in low:
        return "[green]Сдано[/green]"
    return "[red]Не сдано[/red]"


def _format_due(due_ts: int | None, due_raw: str) -> str:
    if due_ts:
        return datetime.fromtimestamp(due_ts).strftime("%Y-%m-%d %H:%M")
    return due_raw or "—"


def _suggest_alias(shortname: str, fullname: str) -> str:
    m = re.match(r"([A-Za-z]{2,5}-\d{3})", shortname or fullname)
    if m:
        return m.group(1).lower()
    slug = re.sub(r"[^a-z0-9]+", "_", fullname.lower()).strip("_")
    return slug[:16] or "course"


def cmd_auth(args: argparse.Namespace) -> int:
    cfg = load_config()
    base_url = (args.url or cfg.base_url or DEFAULT_BASE_URL).rstrip("/")
    client = EdersClient(base_url=base_url)

    try:
        if args.cookie:
            client.login_with_cookie(args.cookie)
        elif args.username:
            password = args.password or getpass.getpass("Password: ")
            client.login_with_credentials(args.username, password)
        else:
            console.print(f"[bold]Авторизация на {base_url}[/bold]")
            console.print("1) Логин и пароль e-ders")
            console.print("2) Импорт cookie MoodleSession")
            choice = input("Выберите способ [1/2] (по умолчанию 1): ").strip() or "1"
            if choice == "2":
                cookie_val = getpass.getpass("Вставьте MoodleSession (или всю строку Cookie): ").strip()
                client.login_with_cookie(cookie_val)
            else:
                username = input("Логин (студенческий ID / username): ").strip()
                password = getpass.getpass("Пароль: ")
                client.login_with_credentials(username, password)
    except (EdersAuthError, Exception) as exc:
        console.print(f"[bold red]Ошибка авторизации:[/bold red] {exc}")
        return 1

    if base_url != cfg.base_url:
        cfg.base_url = base_url
        save_config(cfg)

    console.print(
        f"[bold green]Успешно![/bold green] Сессия сохранена в [cyan]{get_session_path()}[/cyan] (chmod 600)."
    )
    return 0


def cmd_courses(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = EdersClient(base_url=cfg.base_url)
    try:
        courses = client.get_courses()
    except Exception as exc:
        console.print(f"[bold red]Ошибка:[/bold red] {exc}")
        return 1

    configured_map = {c.id: c for c in cfg.courses}
    table = Table(title=f"Курсы на {cfg.base_url}")
    table.add_column("ID", style="cyan", justify="right")
    table.add_column("Код", style="bold")
    table.add_column("Название")
    table.add_column("Тип")
    table.add_column("Локальная папка / Alias", style="green")

    for c in courses:
        non_core = is_non_core_course(c.shortname, c.fullname, c.category)
        if non_core and not args.all:
            continue
        ctype = "[dim]непрофильный[/dim]" if non_core else "[green]профильный[/green]"
        linked = configured_map.get(c.id)
        linked_str = f"{linked.alias} → {linked.path}" if linked else "[dim]—[/dim]"
        table.add_row(str(c.id), c.shortname, c.fullname, ctype, linked_str)

    console.print(table)
    if not args.all:
        console.print("[dim]Непрофильные курсы скрыты. Используйте `eders courses --all`, чтобы увидеть все.[/dim]")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cfg = load_config()
    client = EdersClient(base_url=cfg.base_url)
    try:
        courses = client.get_courses()
    except Exception as exc:
        console.print(f"[bold red]Ошибка получения курсов:[/bold red] {exc}")
        return 1

    base_dir_default = str(Path.home() / "Documents" / "uni")
    base_dir = input(f"Базовая папка для учёбы [{base_dir_default}]: ").strip() or base_dir_default
    existing_map = {c.id: c for c in cfg.courses}
    selected: list[CourseConfig] = []

    console.print("\nВыберите курсы для отслеживания (непрофильные пропускаются по умолчанию):\n")
    for c in courses:
        non_core = is_non_core_course(c.shortname, c.fullname, c.category)
        if non_core and not args.all:
            continue
        prev = existing_map.get(c.id)
        default_yn = "Y/n" if (prev or not non_core) else "y/N"
        ans = input(f"Добавить [{c.id}] {c.fullname}? [{default_yn}]: ").strip().lower()
        include = (ans in ("", "y", "yes", "д", "да")) if default_yn == "Y/n" else (ans in ("y", "yes", "д", "да"))
        if not include:
            continue
        def_alias = prev.alias if prev else _suggest_alias(c.shortname, c.fullname)
        alias = input(f"  Короткий alias [{def_alias}]: ").strip() or def_alias
        def_path = prev.path if prev else str(Path(base_dir) / alias)
        path = input(f"  Локальная папка [{def_path}]: ").strip() or def_path
        selected.append(CourseConfig(id=c.id, alias=alias, name=c.fullname, path=path))

    new_cfg = AppConfig(base_url=cfg.base_url, courses=selected)
    saved = save_config(new_cfg)
    console.print(f"\n[bold green]Конфиг сохранён:[/bold green] [cyan]{saved}[/cyan] ({len(selected)} курсов).")
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not cfg.courses:
        console.print("[yellow]Список курсов пуст. Запустите `eders init` или настройте config.toml.[/yellow]")
        return 1

    targets = cfg.courses
    if args.course:
        found = cfg.find_course(args.course)
        if not found:
            console.print(f"[red]Курс '{args.course}' не найден в config.toml.[/red]")
            return 1
        targets = [found]

    client = EdersClient(base_url=cfg.base_url)
    try:
        client.verify_session()
    except Exception as exc:
        console.print(f"[bold red]Ошибка сессии:[/bold red] {exc}")
        return 1

    db = StateDB()
    try:
        total_dl = 0
        total_skip = 0
        total_upd = 0
        for course in targets:
            with console.status(f"[bold cyan]Синхронизация {course.alias}[/bold cyan] ({course.name})..."):
                rep = sync_course(client, db, course)
            total_dl += len(rep.downloaded)
            total_skip += rep.skipped
            total_upd += len(rep.updated_assignments)

            summary_parts = [
                f"[green]+{len(rep.downloaded)} новых[/green]" if rep.downloaded else "[dim]0 новых[/dim]",
                f"[dim]{rep.skipped} уже есть[/dim]",
            ]
            if rep.updated_assignments:
                summary_parts.append(f"[yellow]{len(rep.updated_assignments)} заданий обн.[/yellow]")
            if rep.links_updated:
                summary_parts.append("[cyan]LINKS.md обновлён[/cyan]")
            if rep.errors:
                summary_parts.append(f"[red]{len(rep.errors)} ошибок[/red]")

            console.print(f"[bold]{course.alias}[/bold] ({course.name}): " + ", ".join(summary_parts))
            for f in rep.downloaded:
                console.print(f"  [green]↓[/green] {f}")
            for a in rep.updated_assignments:
                console.print(f"  [yellow]★[/yellow] Задание: {a}")
            for err in rep.errors:
                console.print(f"  [red]![/red] {err}")

        console.print(
            Panel(
                f"Скачано новых файлов: [bold green]{total_dl}[/bold green] | "
                f"Пропущено (дубликаты): [dim]{total_skip}[/dim] | "
                f"Обновлено заданий: [bold yellow]{total_upd}[/bold yellow]",
                title="Итог синхронизации",
            )
        )
    finally:
        db.close()
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not cfg.courses:
        console.print("[yellow]Нет настроенных курсов. Запустите `eders init`.[/yellow]")
        return 1

    db = StateDB()
    try:
        if not args.cached:
            client = EdersClient(base_url=cfg.base_url)
            try:
                client.verify_session()
                targets = cfg.courses
                if args.course:
                    c = cfg.find_course(args.course)
                    if not c:
                        console.print(f"[red]Курс '{args.course}' не найден.[/red]")
                        return 1
                    targets = [c]
                with console.status("[cyan]Обновляю статусы заданий с e-ders...[/cyan]"):
                    for course in targets:
                        acts = client.get_course_activities(course.id)
                        for act in acts:
                            if act.modtype != "assign":
                                continue
                            details = client.get_assignment_details(act.url, section=act.section)
                            prev = db.get_assignment(details.cmid)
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
                                    "local_dir": prev["local_dir"] if prev else "",
                                }
                            )
            except Exception as exc:
                console.print(f"[yellow]Не удалось обновить с сервера ({exc}), показываю кэш из SQLite.[/yellow]")

        course_filter_id = None
        if args.course:
            c = cfg.find_course(args.course)
            if c:
                course_filter_id = c.id

        rows = db.list_assignments(course_id=course_filter_id)
        if args.pending:
            rows = [
                r
                for r in rows
                if "submitted" not in (r.get("submission_status") or "").lower()
                and not r.get("grade")
            ]

        table = Table(title="Статус заданий и дедлайны (e-ders)")
        table.add_column("ID", style="dim", justify="right")
        table.add_column("Курс", style="bold cyan")
        table.add_column("Задание")
        table.add_column("Дедлайн")
        table.add_column("Осталось")
        table.add_column("Статус")

        for r in rows:
            table.add_row(
                str(r["cmid"]),
                r["course_alias"],
                r["name"],
                _format_due(r["due_ts"], r["due_raw"]),
                _format_remaining(r["due_ts"], r["submission_status"], r["time_remaining"]),
                _format_status(r["submission_status"], r["grading_status"], r["grade"]),
            )

        if not rows:
            console.print("[green]Заданий по заданному фильтру нет.[/green]")
        else:
            console.print(table)
    finally:
        db.close()
    return 0


def _find_assignment_for_submit(
    client: EdersClient, db: StateDB, course: CourseConfig, task_query: str
) -> dict[str, Any] | None:
    q = task_query.strip().lower()
    cached = db.list_assignments(course_id=course.id)
    if not cached:
        acts = client.get_course_activities(course.id)
        for act in acts:
            if act.modtype == "assign":
                cached.append({"cmid": act.cmid, "name": act.name, "url": act.url})

    for item in cached:
        if str(item["cmid"]) == q:
            return item
    matches = [item for item in cached if q in item["name"].lower()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        console.print("[yellow]Найдено несколько заданий, уточните ID:[/yellow]")
        for m in matches:
            console.print(f"  ID={m['cmid']} — {m['name']}")
        return None
    return None


def cmd_submit(args: argparse.Namespace) -> int:
    cfg = load_config()
    course = cfg.find_course(args.course)
    if not course:
        console.print(f"[red]Курс '{args.course}' не найден в config.toml.[/red]")
        return 1

    file_path = Path(args.file).expanduser().resolve()
    if not file_path.is_file():
        console.print(f"[red]Файл не найден: {file_path}[/red]")
        return 1

    client = EdersClient(base_url=cfg.base_url)
    db = StateDB()
    try:
        client.verify_session()
        target = _find_assignment_for_submit(client, db, course, args.task)
        if not target:
            console.print(
                f"[red]Задание '{args.task}' не найдено в курсе {course.alias}. "
                "Посмотрите ID заданий через `eders status`.[/red]"
            )
            return 1

        details = client.get_assignment_details(target["url"])
        if not details.can_edit:
            console.print(
                f"[red]Задание '{details.name}' сейчас недоступно для отправки/редактирования "
                f"(статус: {details.submission_status}).[/red]"
            )
            return 1

        form_info = client.get_submission_form_info(target["url"])
        client.validate_submission_file(file_path, form_info)

        size_kb = file_path.stat().st_size / 1024
        max_mb = form_info.maxbytes / (1024 * 1024) if form_info.maxbytes > 0 else 0
        types_str = ", ".join(form_info.accepted_types) if form_info.accepted_types else "любые (*)"

        console.print(
            Panel(
                f"[bold]Курс:[/bold] {course.name} ({course.alias})\n"
                f"[bold]Задание:[/bold] {details.name} (ID: {details.cmid})\n"
                f"[bold]Дедлайн:[/bold] {_format_due(details.due_ts, details.due_raw)}\n"
                f"[bold]Текущий статус:[/bold] {details.submission_status or '—'}\n"
                f"[bold]Файл:[/bold] {file_path.name} ({size_kb:.1f} KB)\n"
                f"[bold]Ограничения Moodle:[/bold] до {max_mb:.1f} MB, типы: {types_str}\n"
                f"[dim]Form OK: itemid={form_info.itemid}, ctx_id={form_info.ctx_id}, repo_id={form_info.repo_id}[/dim]",
                title="Подтверждение отправки домашки",
                border_style="yellow",
            )
        )
        if args.dry_run:
            console.print("[bold green]Dry-run успешен:[/bold green] форма распарсена, файл прошёл проверки. Отправка не выполнялась.")
            return 0

        confirm = input("Отправить этот файл на e-ders? [y/N]: ").strip().lower()
        if confirm not in ("y", "yes", "д", "да"):
            console.print("[yellow]Отправка отменена.[/yellow]")
            return 0

        def confirm_draft() -> bool:
            console.print(
                "[yellow]Moodle сохранил работу как черновик (Draft). "
                "Требуется финальное подтверждение отправки на проверку (после него редактирование может быть закрыто).[/yellow]"
            )
            ans = input("Выполнить финальную отправку (Submit assignment)? [y/N]: ").strip().lower()
            return ans in ("y", "yes", "д", "да")

        with console.status("[cyan]Загружаю файл на e-ders...[/cyan]"):
            res = client.submit_assignment_file(form_info, file_path, confirm_draft_cb=confirm_draft)

        console.print(
            f"[bold green]Готово![/bold green] Файл [cyan]{res['uploaded_file']}[/cyan] загружен.\n"
            f"Статус: [bold]{res['submission_status']}[/bold] | Обновлено: {res['last_modified']}"
        )
    except (EdersAuthError, EdersSubmitError, Exception) as exc:
        console.print(f"[bold red]Ошибка отправки:[/bold red] {exc}")
        return 1
    finally:
        db.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="eders",
        description="Autonomous CLI for KTMU e-ders (Moodle): sync materials, track deadlines, submit homework.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_auth = sub.add_parser("auth", help="Авторизация по логину/паролю или cookie MoodleSession")
    p_auth.add_argument("--url", help=f"URL портала (по умолчанию {DEFAULT_BASE_URL})")
    p_auth.add_argument("-u", "--username", help="Логин e-ders")
    p_auth.add_argument("-p", "--password", help="Пароль e-ders")
    p_auth.add_argument("--cookie", help="Значение MoodleSession или полная строка Cookie")
    p_auth.set_defaults(func=cmd_auth)

    p_courses = sub.add_parser("courses", help="Показать список курсов")
    p_courses.add_argument("--all", action="store_true", help="Показать включая непрофильные предметы")
    p_courses.set_defaults(func=cmd_courses)

    p_init = sub.add_parser("init", help="Интерактивная настройка курсов и папок в config.toml")
    p_init.add_argument("--all", action="store_true", help="Предлагать также непрофильные предметы")
    p_init.set_defaults(func=cmd_init)

    p_sync = sub.add_parser("sync", help="Синхронизировать лекции, ссылки и задания")
    p_sync.add_argument("-c", "--course", help="Синхронизировать только один курс (alias или ID)")
    p_sync.set_defaults(func=cmd_sync)

    p_status = sub.add_parser(
        "status", aliases=["deadlines"], help="Показать таблицу заданий, дедлайнов и статусов сдачи"
    )
    p_status.add_argument("-c", "--course", help="Фильтр по курсу (alias или ID)")
    p_status.add_argument("--pending", action="store_true", help="Показать только несданные задания")
    p_status.add_argument("--cached", action="store_true", help="Показать из локального кэша SQLite без запросов")
    p_status.set_defaults(func=cmd_status)

    p_submit = sub.add_parser("submit", help="Отправить файл с решением задания на e-ders")
    p_submit.add_argument("course", help="Alias, ID или часть названия курса")
    p_submit.add_argument("task", help="ID задания (из `eders status`) или часть названия")
    p_submit.add_argument("file", help="Путь к файлу решения")
    p_submit.add_argument(
        "--dry-run",
        action="store_true",
        help="Проверить форму, itemid, maxbytes и accepted_types без реальной отправки",
    )
    p_submit.set_defaults(func=cmd_submit)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
