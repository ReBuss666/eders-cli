# eders-cli

Автономная кроссплатформенная CLI-утилита для учебного портала **KTMU e-ders** (`https://eders.manas.edu.kg`).  
Работает напрямую с Moodle по HTTP + SQLite — без браузера, без LLM и без траты токенов. Подходит для Linux, macOS и Windows.

## Что умеет

- **`eders auth`** — вход по логину/паролю e-ders (автоматически парсит `logintoken`) или импорт cookie `MoodleSession` из браузера. Сессия сохраняется локально в `~/.config/eders-cli/session.json` (на Linux/macOS с правами `chmod 600`).
- **`eders courses` / `eders init`** — просмотр списка курсов с автоматической фильтрацией непрофильных предметов (`FLS-`, `ING-`, `TUR-`, `TAR-`, `HUK-`, `BED-` и др.) и интерактивная привязка нужных дисциплин к локальным папкам в `~/.config/eders-cli/config.toml`.
- **`eders sync`** — умная синхронизация без дубликатов (сверяет файлы с локальной SQLite-базой и диском):
  - лекции и презентации → `lectures/`
  - практики и лабораторные → `labs/`
  - учебники, папки (`/mod/folder/`) и дополнительные файлы → `materials/`
  - внешние ссылки (`/mod/url/`) → `materials/LINKS.md` (сгруппированы по неделям/секциям)
  - задания (`/mod/assign/`) → отдельная папка `homeworks/01_<Название>/` с условием в `TASK.md` и всеми файлами преподавателя.
- **`eders status`** (алиас **`eders deadlines`**) — наглядная таблица всех заданий: ID, курс, название, дедлайн, оставшееся время и статус (`Сдано`, `Не сдано`, `Черновик`, `Оценено: X`).
- **`eders submit`** — сдача домашки прямо из терминала с проверкой ограничений Moodle (`maxbytes`, `accepted_types`), режимом предпросмотра `--dry-run`, обязательным подтверждением `[y/N]` и поддержкой финального подтверждения черновика (`Draft` → `Submit assignment`).

---

## Установка

Требуется **Python 3.10+**.

### Способ 1: через `pipx` (рекомендуется)

Изолированная установка — команда `eders` станет доступна глобально в терминале, не конфликтуя с системным Python:

```bash
git clone https://github.com/ReBuss666/eders-cli.git
cd eders-cli
pipx install .
```

### Способ 2: через `pip` (Linux / macOS / Windows)

```bash
git clone https://github.com/ReBuss666/eders-cli.git
cd eders-cli
pip install .
```

> **Linux (Arch / Debian / Ubuntu с PEP 668):** если `pip` ругается на `externally-managed-environment`, используйте `pipx install .` или виртуальное окружение:
> ```bash
> python3 -m venv .venv
> source .venv/bin/activate
> pip install .
> ```

Проверка установки:

```bash
eders --version
```

---

## Настройка (3 шага)

### 1. Авторизация

Самый простой способ — войти по логину и паролю от e-ders:

```bash
eders auth
```

Также можно передать данные флагами или импортировать `MoodleSession` из DevTools браузера (вкладка *Network* → заголовок `Cookie`):

```bash
# По логину (пароль спросит скрыто)
eders auth -u YOUR_STUDENT_ID

# Или по cookie из браузера
eders auth --cookie "MoodleSession=..."
```

### 2. Привязка курсов к локальным папкам

Запустите интерактивный мастер:

```bash
eders init
```

Утилита выведет ваши профильные курсы, предложит короткий `alias` (например, `alg`, `pl3`, `circuits`) и папку на диске, после чего создаст `~/.config/eders-cli/config.toml`.

Если хочется настроить вручную — скопируйте [config.example.toml](config.example.toml) в `~/.config/eders-cli/config.toml` и укажите свои пути:

```toml
base_url = "https://eders.manas.edu.kg"

[[courses]]
id = 949
alias = "alg"
name = "BIL-211 ALGORITHMS AND DATA STRUCTURES II"
path = "~/Documents/uni/algorythms_3semester"

[[courses]]
id = 1234
alias = "pl3"
name = "BIL-201 PROGRAMMING LANGUAGES III"
path = "~/Documents/uni/programminglanguages_3semester"
```

Посмотреть ID всех своих курсов можно командой:

```bash
eders courses        # только профильные
eders courses --all  # включая непрофильные
```

---

## Использование

### Синхронизация материалов (`sync`)

```bash
# Синхронизировать все настроенные курсы
eders sync

# Синхронизировать только один курс (по alias или ID)
eders sync -c alg
```

Повторный запуск `eders sync` не скачивает уже существующие файлы — загружаются только новые материалы и обновлённые задания.

### Дедлайны и статусы сдачи (`status` / `deadlines`)

```bash
# Все задания по отслеживаемым курсам (обновляет с сервера)
eders status

# Только несданные задания
eders status --pending

# Только по одному курсу
eders status -c alg

# Мгновенный просмотр из локального кэша SQLite (без интернета)
eders status --cached
```

### Отправка домашки из терминала (`submit`)

Синтаксис:

```bash
eders submit <course> <task> <file> [--dry-run]
```

- `<course>` — `alias`, ID или часть названия курса (например, `alg`).
- `<task>` — ID задания из первого столбца `eders status` (например, `2725`) или уникальная часть названия.
- `<file>` — путь к файлу с решением.

Сначала удобно проверить ограничения и форму в режиме `--dry-run` (ничего не отправляется):

```bash
eders submit alg 2725 ./solution.cpp --dry-run
```

Финальная отправка (перед загрузкой покажет курс, задание, дедлайн, размер файла, лимиты Moodle и попросит подтверждение `[y/N]`):

```bash
eders submit alg 2725 ./solution.cpp
```

Если в настройках задания включён режим черновика (*Draft*), утилита предупредит об этом и отдельно спросит подтверждение финальной отправки на проверку (`Submit assignment`).

---

## Хранение данных и безопасность

Все персональные файлы хранятся **вне репозитория** в `~/.config/eders-cli/`:
- `config.toml` — ваши курсы и локальные пути (`chmod 600`)
- `session.json` — активная сессия Moodle (`chmod 600`)
- `state.db` — локальная SQLite-база синхронизации и кэш заданий

Директория конфига при необходимости переопределяется переменной окружения `EDERS_CONFIG_DIR`.
