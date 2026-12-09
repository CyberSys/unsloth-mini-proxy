# Unsloth Mini Proxy

Небольшой локальный прокси для **Unsloth Studio / Unsloth Desktop**, который решает две практические проблемы:

1. `GET /v1/models` в Unsloth может сканировать все папки с моделями **4–10 минут** (а иногда и дольше). Клиенты (OpenCode, Kilo, Codex, Claude Code, Continue и др.) на таком запросе просто отваливаются по таймауту.
2. Сам Unsloth API по умолчанию слушает `127.0.0.1`, поэтому другие устройства в LAN не могут к нему подключиться.

Прокси отдаёт **мгновенный список моделей из локального индекса**, проксирует запросы к Unsloth и умеет работать по LAN. Индекс обновляется в фоне при старте прокси и по команде `unsloth-proxy refresh` — без перезапуска. Если Unsloth стартует позже прокси, refresh повторяется автоматически.

Прокси сначала открывает порт и только потом идёт в Unsloth: `/health` и `/v1/models` отвечают меньше чем за секунду, даже если Unsloth ещё не запущен, завис или отвечает ошибкой.

> Прокси не хранит API-ключи. Он читает `UNSLOTH_API_KEY` из переменной окружения или из `HKCU\Environment`. В этом репозитории ключей нет.

## Возможности

- Мгновенный `GET /v1/models` из локального индекса.
- Фоновое обновление индекса при каждом старте прокси.
- Команда `unsloth-proxy refresh` — опросить Unsloth, дождаться ответа и обновить индекс без перезапуска.
- Проброс `POST /v1/chat/completions`, `POST /v1/responses`, `POST /v1/messages` (Codex и Claude Code тоже работают).
- Работа по LAN: по умолчанию слушает `0.0.0.0:8890`.
- Автозапуск при входе в Windows (Startup shortcut).
- Установка/удаление скриптами, без зависимостей кроме Python 3.10+.
- Управляющие endpoint'ы доступны только с loopback.

## Как это работает

```
Клиент  ->  http://127.0.0.1:8890/v1/*  ->  Unsloth  http://127.0.0.1:8888
                 |
                 +-- GET /v1/models отдаётся из индекса instant
                 +-- refresh опрашивает Unsloth /v1/models (долго)
```

Индекс по умолчанию:

```
%USERPROFILE%\.unsloth\studio\unsloth_api_index.json
```

Лог:

```
%USERPROFILE%\.unsloth\studio\logs\unsloth_api_proxy.log
```

При старте прокси:

1. Загружает сохранённый индекс.
2. Если индекса нет, сразу записывает fallback-модель и **сразу открывает порт** — клиенты не ждут Unsloth.
3. В фоне коротко (до 3 с) спрашивает `/api/inference/monitor` и `/api/liveness`, затем запускает refresh: `GET /v1/models` у Unsloth, ждёт сколько нужно (до 30 минут), добавляет активную модель и атомарно сохраняет индекс.
4. Если refresh не удался (Unsloth ещё не запущен или вернул ошибку), повторяет его каждые 90 секунд (`UNSLOTH_REFRESH_RETRY`), пока не получится.
5. Если Unsloth недоступен или завис, остаётся старый индекс (или fallback-модель). Запросы к upstream ограничены `UNSLOTH_PROXY_TIMEOUT` (600 с) и по истечении возвращают `504`, а не висят бесконечно.
6. Для запросов к Unsloth прокси подставляет реальный `UNSLOTH_API_KEY` вместо клиентского ключа-заглушки.

При `refresh` индекс **заменяется** текущим списком Unsloth: добавленные модели появляются, удалённые исчезают.

## Требования

- Windows 10/11.
- Python 3.10+ в `PATH`.
- Запущенный Unsloth Studio / Desktop с API (по умолчанию `http://127.0.0.1:8888`).
- `UNSLOTH_API_KEY` в переменной окружения пользователя (прокси также умеет читать её из реестра).
- Для LAN-доступа — разрешение в Windows Firewall (install.ps1 добавляет правило, если запущен от администратора).

## Установка

Из папки репозитория:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Или двойным кликом по `install.cmd`.

По умолчанию:

- каталог установки: `%LOCALAPPDATA%\UnslothMiniProxy`;
- порт: `8890`;
- upstream: `http://127.0.0.1:8888`;
- создаётся Startup shortcut;
- добавляется правило firewall для TCP 8890 (если запущено от администратора);
- прокси сразу запускается.

Параметры:

```powershell
.\install.ps1 -Port 8890 -Upstream http://127.0.0.1:8888
.\install.ps1 -NoAutostart
.\install.ps1 -NoFirewall
.\install.ps1 -NoStart
.\install.ps1 -Restart
```

`-Restart` останавливает ранее запущенный экземпляр прокси на том же порту и запускает новый — удобно после обновления файлов.

Если Unsloth слушает другой порт:

```powershell
.\install.ps1 -Upstream http://127.0.0.1:8891
```

Ручная установка:

1. Скопируйте `unsloth_mini_proxy.py` в любую папку.
2. Запустите:
   ```powershell
   python unsloth_mini_proxy.py
   ```
3. Откройте `http://127.0.0.1:8890/v1/models`.

Переменные окружения читаются при старте; их можно задать вручную:

```powershell
$env:UNSLOTH_PROXY_PORT = "8890"
$env:UNSLOTH_UPSTREAM = "http://127.0.0.1:8888"
$env:UNSLOTH_API_KEY = "<your-key>"
python .\unsloth_mini_proxy.py
```

## Команды

```powershell
unsloth-proxy                 # запустить прокси (то же, что serve)
unsloth-proxy status          # состояние индекса и текущего refresh
unsloth-proxy list            # список моделей из индекса
unsloth-proxy refresh         # обновить индекс (может идти 4–10 минут)
unsloth-proxy load <model>    # загрузить модель через Unsloth API
unsloth-proxy unload [model]  # выгрузить модель (force-cancel активных чатов)
```

`refresh` можно запускать, даже когда прокси не запущен: скрипт сам опросит Unsloth и сохранит индекс.

## Смена модели

Прокси не ограничивает набор моделей: он отдаёт всё, что вернул Unsloth, и клиент выбирает модель по ID из `unsloth-proxy list`.

- Если в Unsloth включена автоматическая загрузка модели по запросу, достаточно указать другой ID в клиенте — Unsloth сам переключится.
- Если автозагрузка выключена, сначала выполните `unsloth-proxy load <model-id>`, затем отправляйте запросы.
- После добавления/удаления моделей в Unsloth выполните `unsloth-proxy refresh`, чтобы обновить список в прокси.

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `UNSLOTH_PROXY_HOST` | `0.0.0.0` | Адрес прослушивания прокси |
| `UNSLOTH_PROXY_PORT` | `8890` | Порт прокси |
| `UNSLOTH_UPSTREAM` | `http://127.0.0.1:8888` | Адрес Unsloth API |
| `UNSLOTH_API_KEY` | — | Ключ; если не задан, читается из `HKCU\Environment` |
| `UNSLOTH_INDEX_PATH` | `~/.unsloth/studio/unsloth_api_index.json` | Файл индекса |
| `UNSLOTH_INDEX_TIMEOUT` | `1800` | Таймаут запроса `/v1/models`, секунды |
| `UNSLOTH_PROXY_TIMEOUT` | `600` | Таймаут проксируемых запросов к Unsloth, секунды; по истечении клиент получает `504` |
| `UNSLOTH_REFRESH_ON_START` | `1` | Обновлять индекс при старте (`0` — не обновлять) |
| `UNSLOTH_REFRESH_RETRY` | `90` | Пауза между повторными refresh после ошибки, секунды (`0` — не повторять) |
| `UNSLOTH_DEFAULT_MODEL` | `prism-ml/Ternary-Bonsai-2.5-27B-GGUF:Q2_0` | Fallback-модель, пока индекса нет |
| `UNSLOTH_DEFAULT_CONTEXT` | `71168` | Контекст fallback-модели |
| `UNSLOTH_LOG_PATH` | `~/.unsloth/studio/logs/unsloth_api_proxy.log` | Файл лога (ротация после 5 МБ) |
| `UNSLOTH_PROXY_URL` | `http://127.0.0.1:<port>` | Адрес прокси для CLI-команд |

## Подключение клиентов

Базовый URL:

- локально: `http://127.0.0.1:8890/v1`
- в LAN: `http://<LAN-IP-этого-ПК>:8890/v1`

Ключ: `UNSLOTH_API_KEY` (тот же, что у Unsloth).
Модель: возьмите ID из `unsloth-proxy list`.

### OpenAI-совместимые клиенты (OpenCode, Kilo, Mimocode, Continue, OpenClaw, MiniMax)

```jsonc
"unsloth": {
  "name": "Unsloth",
  "npm": "@ai-sdk/openai-compatible",
  "env": ["UNSLOTH_API_KEY"],
  "options": {
    "baseURL": "http://127.0.0.1:8890/v1",
    "apiKey": "{env:UNSLOTH_API_KEY}"
  },
  "models": {
    "<model-id-from-list>": { "name": "Unsloth model" }
  }
}
```

Continue (`~/.continue/config.yaml`):

```yaml
models:
  - name: Unsloth
    provider: openai
    model: <model-id-from-list>
    apiBase: http://127.0.0.1:8890/v1
    apiKey: ${{ secrets.UNSLOTH_API_KEY }}
```

Ключ для Continue положите в `~/.continue/.env`:

```
UNSLOTH_API_KEY=<your-key>
```

### Codex

Codex 0.171+ требует Responses API. Unsloth его поддерживает, прокси пробрасывает `/v1/responses`.

`~/.codex/config.toml`:

```toml
[model_providers.unsloth]
name = "Unsloth"
base_url = "http://127.0.0.1:8890/v1"
env_key = "UNSLOTH_API_KEY"
wire_api = "responses"
```

Профиль `~/.codex/unsloth.config.toml`:

```toml
model = "<model-id-from-list>"
model_provider = "unsloth"
```

Запуск:

```powershell
codex -p unsloth
```

### Claude Code

Claude Code говорит на Anthropic Messages API. Unsloth поддерживает `/v1/messages`, прокси его пробрасывает.

`~/.claude/settings.unsloth.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:8890",
    "ANTHROPIC_MODEL": "<model-id-from-list>",
    "ANTHROPIC_API_KEY": "",
    "ANTHROPIC_AUTH_TOKEN": ""
  },
  "autoCompactWindow": 70000,
  "apiKeyHelper": "powershell -NoProfile -Command \"[Environment]::GetEnvironmentVariable('UNSLOTH_API_KEY','User')\""
}
```

Запуск:

```powershell
claude --settings "$env:USERPROFILE\.claude\settings.unsloth.json"
```

`autoCompactWindow` важен: Claude Code не знает кастомный ID модели и иначе может считать, что у неё контекст 1M. Поставьте значение меньше фактического контекста Unsloth (например, 70000 для 71168).

### AnythingLLM

Используйте **Generic OpenAI**:

```
LLM_PROVIDER='generic-openai'
GENERIC_OPEN_AI_BASE_PATH='http://127.0.0.1:8890/v1'
GENERIC_OPEN_AI_API_KEY=<your-key>
GENERIC_OPEN_AI_MODEL_PREF=<model-id-from-list>
GENERIC_OPEN_AI_MODEL_TOKEN_LIMIT=71168
```

Встроенный LM Studio-провайдер AnythingLLM не отправляет API key, поэтому для токен-защищённого сервера используйте Generic OpenAI.

## LAN и автозапуск

- Прокси слушает `0.0.0.0:8890`; клиенты в LAN используют `http://<LAN-IP>:8890/v1`.
- `install.ps1` создаёт ярлык в Startup. Отключить: `-NoAutostart`.
- Firewall-правило создаётся только при запуске installer от администратора. Если LAN не работает, добавьте правило вручную:

```powershell
New-NetFirewallRule -DisplayName "Unsloth Mini Proxy (TCP 8890)" `
  -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8890 -Profile Private,Domain
```

## Обновление индекса

```powershell
unsloth-proxy refresh
```

Команда:

1. отправляет запрос работающему прокси;
2. ждёт, пока Unsloth отдаст `/v1/models` (это может занять 4–10 минут);
3. атомарно заменяет индекс;
4. печатает актуальный список моделей.

Если прокси не запущен, `refresh` выполнит запрос напрямую и сохранит индекс.

## Диагностика

| Симптом | Что делать |
|---|---|
| `unsloth-proxy refresh` идёт очень долго | Это ограничение Unsloth: он сканирует папки моделей. Дождитесь ответа; индекс обновится. |
| `/v1/models` прокси отвечает мгновенно, но старый список | Запустите `unsloth-proxy refresh`. |
| Прокси отвечает 502 | Unsloth API недоступен. Проверьте `http://127.0.0.1:8888/api/liveness` и перезапустите Unsloth. |
| Прокси отвечает 504 | Unsloth принял соединение, но не ответил за `UNSLOTH_PROXY_TIMEOUT` (600 с). Перезапустите Unsloth; если модель действительно думает дольше, увеличьте таймаут в launcher. |
| Unsloth завис и не отвечает даже на `/api/liveness` | Закройте и заново запустите Unsloth Desktop/Studio. Старый индекс и `/v1/models` прокси продолжат работать; inference вернёт `504` после таймаута. |
| Порт 8890 занят | Запустите installer с другим `-Port` или измените `UNSLOTH_PROXY_PORT` в `unsloth-proxy.cmd`. |
| LAN-клиенты не подключаются | Проверьте firewall и что прокси слушает `0.0.0.0`; `Get-NetTCPConnection -LocalPort 8890`. |
| Unsloth слушает не 8888 | Переустановите с `-Upstream http://127.0.0.1:<port>` или измените `UNSLOTH_UPSTREAM` в launcher. |
| Unsloth пишет `Port 8888 is already in use ... will use port 8889` | Уже работает другой бэкенд. Остановите лишний процесс; прокси в этом случае нужно перенастроить на 8889 или перезапустить Unsloth на 8888. |
| Unsloth падает с `sqlite3.OperationalError: disk I/O error` на `PRAGMA journal_mode=WAL` | Обычно это второй бэкенд поверх живого: оба процесса открывают `studio.db`. Закройте Unsloth, завершите все его `python.exe`, убедитесь, что порт 8888 свободен, и запустите один экземпляр. Если не помогло — проверьте свободное место/ошибки диска и только при остановленном Unsloth удалите `studio.db-shm` и `studio.db-wal` (не `studio.db`). |

## Удаление

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall.ps1
```

Удаляет процессы прокси, Startup shortcut, firewall-правило, запись в PATH и каталог установки. Конфиги клиентов и индекс моделей не трогаются.

## Тестирование

Оффлайн-тесты не требуют Unsloth, GPU и реального API-ключа: они поднимают mock-upstream и настоящий процесс прокси, а индекс пишут во временную папку. Боевой индекс `~/.unsloth/studio/unsloth_api_index.json` не затрагивается.

```powershell
python .\tests\run_offline_tests.py
```

Проверяется:

- первичный refresh и запись индекса;
- мгновенный `/v1/models` и `/v1/models/{id}`;
- чат, streaming, `/v1/responses`, `/v1/messages`;
- `load` и повторный `refresh`;
- отдача кэшированного индекса при недоступном Unsloth;
- мгновенный старт, когда Unsloth принял соединение, но не отвечает;
- повторный запуск прокси на том же порту;
- подстановка `UNSLOTH_API_KEY` вместо клиентского ключа-заглушки;
- авто-повтор refresh, когда Unsloth стартует позже прокси;
- `unsloth-proxy refresh` при остановленном прокси.

Если нужно повторить вручную, mock можно запустить отдельно:

```powershell
python .\tests\mock_upstream.py
```

Он слушает `127.0.0.1:8891` и отдаёт тестовые модели; не направляйте на него боевой индекс.

## Безопасность

- Прокси не пишет API-ключи в файлы и не логирует заголовок `Authorization`.
- Клиентский ключ-заглушка не пересылается в Unsloth: если задан `UNSLOTH_API_KEY`, прокси подставляет его в `Authorization` и `x-api-key`.
- Управляющие endpoint'ы (`/__proxy/*`) доступны только с loopback.
- По умолчанию прокси слушает все интерфейсы (`0.0.0.0`) — это нужно для LAN. Не публикуйте порт в интернет без дополнительной авторизации/reverse proxy.
- `unload` с `force_cancel_active=true` останавливает активные генерации; используйте осознанно.

## Лицензия

MIT. См. `LICENSE` в репозитории.
