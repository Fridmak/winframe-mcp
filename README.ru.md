# WinFrame MCP (RU)

Windows MCP для управления рабочим столом агентами: форк MIT-проекта
[`vantixia/windows-control-mcp`](https://github.com/vantixia/windows-control-mcp)
с обязательной плашкой HUD, горячими клавишами паузы/закрытия, лёгким вводом,
батч-режимом и пропатченным `Windows-MCP` для системных задач.

## Для агентов: установка по ссылке

Если пользователь дал ссылку на репозиторий и сказал «установи этот утил»,
выполни в PowerShell без интерактива:

```powershell
$dir = "$env:USERPROFILE\.local\share\winframe-mcp"
git clone https://github.com/Fridmak/winframe-mcp.git $dir
powershell -NoProfile -ExecutionPolicy Bypass -File "$dir\install.ps1"
```

После установки перезапусти OpenCode/клиент MCP. Если плашка показывает
`ПАУЗА`, пользователю нужно нажать `Ctrl+Alt+K` (или «Продолжить»). Нужен
установленный [`uv`](https://docs.astral.sh/uv/).

## Что внутри

- **`windows_control`** — 26 инструментов: скриншоты 1:1, мышь/клавиатура
  (фон → при необходимости реальный курсор), UIA, окна/программы, виртуальный
  курсор, рамка + HUD, `batch` до 50 действий за вызов, гейт: без видимой
  плашки или на паузе инструменты не работают.
- **`windows_mcp`** — 8 системных инструментов (`PowerShell`, `FileSystem`,
  `Registry`, `Process`, `Clipboard`, `Notification`, `Scrape`,
  `ControlStatus`) из Windows-MCP 0.9.1 с тем же гейтом по HUD/паузе.
- `Ctrl+Alt+K` — пауза/продолжить (или открыть после закрытия), `Ctrl+Alt+Q` —
  закрыть доступ: плашка и свечение скрываются, но сервер остаётся подключён.
  Инструменты отвечают отказом; при следующей попытке агента пользователю
  показывается окно запроса доступа (Да/Нет, по умолчанию Нет, таймаут 90 с).
  Только «Да» пользователя открывает доступ заново (`Ctrl+Alt+K` тоже открывает).
- Плашка и свечение исключены из скриншотов агента; курсор пользователя не
  двигается виртуальным курсором.

## Установка

```powershell
git clone https://github.com/Fridmak/winframe-mcp.git "$env:USERPROFILE\.local\share\winframe-mcp"
cd "$env:USERPROFILE\.local\share\winframe-mcp"
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

Опции: `-SkipTests`, `-NoOpenCodeConfig`, `-NoReinstallSystemMcp`.

Скрипт создаёт `.venv`, ставит зависимости, ставит и патчит `windows-mcp==0.9.1`,
прописывает оба сервера в `~/.config/opencode/opencode.json` (с бэкапом
`.bak-mcp-install`), запускает тесты (84).

Патчи `Windows-MCP` лежат в `install/windows_mcp_patches/` и применяются
`install/apply_windows_mcp_patch.py`; после обновления внешнего пакета их нужно
накатить заново (версия закреплена 0.9.1).

Ограничения: UAC/secure desktop, повышенные окна, античит/DRM не обходятся;
`close_program` не закрывает хостовые процессы по имени, только конкретное
незащищённое окно/PID; `claude.exe` и системные процессы защищены всегда.

Лицензия MIT (см. `LICENSE`).
