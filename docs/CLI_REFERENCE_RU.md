# Справочник CLI 1.8.1

## Быстрый старт

Из корня пакета используйте `python tools/harness.py`, из проекта укажите полный путь к этому файлу. В примерах ниже исполняемый файл установлен как `agent-harness`. Аргументы команд проверки передаются массивом JSON без промежуточного интерпретатора команд.

```sh
agent-harness mode explain --probe
agent-harness recipe list
agent-harness recipe fix "Учесть пустой диапазон" --write src/spans.py --check '["python","-m","pytest","-q","tests/test_spans.py"]'
agent-harness task fix "Учесть пустой диапазон" --write src/spans.py --check '["python","-m","pytest","-q","tests/test_spans.py"]' --run-dir ../private/issue-12
agent-harness next --run-dir ../private/issue-12
agent-harness review --run-dir ../private/issue-12
agent-harness verify result --run-dir ../private/issue-12 --format json
```

`recipe` и `task --dry-run` показывают состав будущей работы без вызова моделей. Для `task` нужен чистый корень Git с коммитом. Рабочие копии исполнителей создаются отдельно. Путь итоговой копии указан в отчёте. Команда не сливает её с основной веткой. Для нового запуска укажите новый каталог. Для восстановления используйте `work resume`. Вне Git поддерживается `work start` с контрактом `native`.

### Профиль модели

| Профиль | Координация | Планирование | Исполнение | Механика | Ревью | Сложная задача |
|---|---|---|---|---|---|---|
| `balanced` | Astra high | Astra high | Sol high | Sol medium | Astra high | Astra xhigh |
| `quality` | Astra xhigh | Astra xhigh | Astra high | Sol medium | Astra xhigh | Astra max |
| `economy` | Sol medium | Sol high | Sol medium | Sol low | Sol high | Sol xhigh |

Astra означает `gpt-6.3-astra`, Sol означает `gpt-6.2-sol`. В плане роль `owner` с риском `high` передаётся специалисту. Простой `native` запускает координатора и отдельное ревью кода. Исполнитель Sol в сбалансированном режиме работает в управляемом плане `managed`, в том числе через `task`. В режиме экономии каждый запрос Harness указывает Sol. Если клиент сообщает о перенаправлении на сервере, контроллер продолжает работу и учитывает событие. Когда клиент не передаёт фактическую модель, значение остаётся неизвестным. Автоматического перехода на `ultra` или `persistent` в профилях нет.

```sh
agent-harness mode economy --root . --probe
agent-harness mode balanced --global
agent-harness mode status --root .
agent-harness work start --contract ../private/task.yaml --cwd . --run-dir ../private/run --model-profile quality
agent-harness work resume --run-dir ../private/run --model-profile economy
agent-harness usage --run-dir ../private/run
```

Приоритет при старте имеет `--model-profile`, затем профиль репозитория, общий выбор пользователя и `balanced`. Рабочие копии Git используют общий идентификатор репозитория. При продолжении действует уже сохранённое значение, пока явно не указан новый профиль. Срок, бюджет и история вызовов сохраняются. Неразрешённые вызовы требуют сверки до переключения. Профиль можно выбрать через навык `harness-mode` в меню навыков Codex. Модель открытого чата, поставщик, разрешения и настройка сжатия остаются прежними.

Перед первым вызовом проверяются флаги модели при запуске и продолжении, каталог `model/list` и уровни усилия. При несовместимости запуск блокируется. `mode explain --probe` позволяет проверить каталог отдельно. Внешний OpenCode в управляемом контракте требует отсутствия явно заданного или сохранённого профиля Codex. Внешний ревьюер в режиме `native` отклоняется до записи. Для получения фактических сведений о клиенте используйте его справку, [описание команд Codex](https://developers.openai.com/codex/cli/reference/) и `doctor --cwd .`.

### Сценарии и проверки

Сценарии `inspect`, `review` и `scientific` доступны только для чтения. Для проверки коммитов задайте `recipe review "Проверить изменения" --against HEAD~1`. Для `implement`, `fix`, `refactor`, `performance`, `release` и `recover` нужны явные `--write`. Путь можно повторить или задать область `src/module/**`. Сценарий выпуска готовит локальный результат. Научный сценарий изучает протокол и критерии без запуска вычислений.

Задайте `--check` для каждой обязательной проверки. Если проверок нет, Harness ищет `tools/run_tests.py`, тесты pytest и Cargo с `--locked --offline`. Для выпуска, измерения производительности и научной экспертизы нужна явная предметная проверка. Проверочные команды выполняют локальный код проекта. До запуска посмотрите предварительный план в доверенном репозитории. Ограничения задаются через `--seconds`, `--attempts` и `--max-tokens`. Счётчик токенов проверяется на границе вызовов. Уверенный прогноз расходов до завершения запроса недоступен.

```sh
agent-harness impact --root . --changed src/spans.py --cache-dir ../private/impact
agent-harness impact --root . --since HEAD~1
agent-harness impact --root . --cache-dir ../private/impact --clear-cache
```

Связи импортов и тестов эвристические. `partial` и `reasons` указывают на неполную выборку. Для явных файлов задачи добавляются короткие подсказки кода. Они не заменяют обязательные проверки. Состояние запусков и результаты проверок хранятся отдельно от индексов SQLite.

### Дополнительные правила Lua

Файл подключается только через явный `--policy PATH`. Для него требуется Rust-сборка. Чистая функция получает `context` с целью, сценарием, границами, списком проверок и признаком чтения. Например, для механической правки в Git можно добавить проверку пробелов.

```lua
return { role = "helper", priority = 30, checks = {"whitespace"}, context = {"impact"} }
```

Разрешена только известная роль исполнителя, приоритет от 0 до 100, идентификаторы разрешённых проверок и контекста. Вместо таблицы можно вернуть строку с ролью. Скрипту недоступны системные команды, модули, файлы и сеть. Ограничения составляют 32 КиБ исходника, 4 МиБ памяти и 100 000 инструкций. Скрипт не выдаёт права на запись и не удаляет обязательные проверки.

### Приёмка, расходы и очистка

`next`, `inspect`, `explain`, `review`, `replay` и `diff` читают зафиксированные данные. Поддерживают `--run-dir`, `--format json|text` и `--max-bytes` от 2048 до 65536, по умолчанию 4096. `replay --since N --offset M` читает журнал без повторного запуска действий. `diff --against DIR` сравнивает два состояния.

Для проверки текущих файлов используйте `verify result --run-dir DIR`. Код выхода 0 требует `ACCEPTED` и `evidence_current=true`. При изменении кода контроллер проверяет снимок, границы правок, результаты команд и их хеши. Сам исполнитель получает явное задание на саморевью. Событие `self_review` доказывает автоматическую часть проверки. Отдельная сессия ревьюера видит проект и проверенные данные о результатах, без доступа ко всему закрытому хранилищу. Формат ответа приводится к [поддерживаемой схеме](https://developers.openai.com/api/docs/guides/structured-outputs/). Локальная полная проверка исходной схемы и связей с кандидатом остаётся обязательной.

`usage --root .` читает наблюдения интеграции Codex. Дополнительные события подключаются при установке через `install --event-hooks --apply` в выбранном профиле клиента. Проверяйте поддержку и доверие отдельно. `usage --run-dir DIR` показывает расходы из журнала управляемого запуска, последние вызовы и наблюдаемые перенаправления. `usage_complete` и `model_identity_complete` независимы. Неизвестные данные не приравниваются к нулю.

```sh
agent-harness clean --state-dir ../private --dry-run --report
agent-harness clean --state-dir ../private --cache
```

Контроллер удаляет только зарегистрированные временные файлы и восстанавливаемые данные своего каталога `cache/harness-v2` старше 30 дней либо сверх 512 МиБ. Блокировку файла `owner.guard` освобождает ОС при завершении процесса. Прежний каталог `cache/harness-v1` вместе с маркерами старых клиентов остаётся без изменений. История, логи, исходники, результаты, резервные копии и базы индексов в эту очистку не входят. Индекс влияния можно удалить явно через `impact --clear-cache`.

## Точки входа и формат

Из корня исходного пакета: `python tools/harness.py <команда>`. Из другого cwd
укажите полный путь к `tools/harness.py`. После установки Python-пакета доступны
`agent-harness <команда>` и `python -m agent_harness <команда>`. Это один dispatcher;
`work` по умолчанию запускает установленный Codex как отдельный процесс; optional execution selection выбирает дополнительный backend только после qualification; остальные namespaces сохраняют прежнюю семантику. Native API клиента не эмулируется.

`codex-harness` и `opencode-harness` не являются точками входа пакета: это
private operator helpers конкретной машины, отсутствующие в переносимом ZIP.
Публичный путь настройки tooling — `tools show/check/catalog/qualify/apply`,
исполнения — `work start/resume` с полным contract.

`--help` доступен у команд и вложенных подкоманд. `--version` печатает версию
пакета. Аргументы `--run-dir`, `--contract`, `--record` и output paths не имеют
неявного project-specific значения. В JSON-контракте `cwd` должен быть существующим
абсолютным каталогом; пути argv передаются отдельными строками, без shell.
Relative POSIX paths в `context`/`code` интерпретируются относительно `--root`.

Core/query команды обычно возвращают JSON в stdout. `work` поддерживает
`--format text|yaml|json`, по умолчанию `text`: status/report печатают строковую
сводку; отдельные metadata replies могут оставаться JSON. Обработанная
ошибка — JSON в stderr с exit 2. Ошибки самого `argparse`, включая неизвестный флаг,
также имеют exit 2, но используют обычный текст usage. Установочные commands используют собственный JSON output: в том числе blocked/error
печатаются в stdout. Build-команда native передаёт вывод build script и его exit
code. Полный managed JSON обычно форматирован;
`context read/map`, `code`, `status --summary` и `handoff` выводят компактный JSON.

| Exit | Значение |
| --- | --- |
| `0` | Запрос выполнен; для `check` — passed, для `gate` — accepted |
| `1` | `check` не passed; `gate` rejected; `resume` не разрешает нового owner; `status/handoff --verify-evidence` не подтверждает актуальную приёмку; `context verify` stale |
| `2` | Ошибка параметров/чтения/integrity/capability; `code apply` также использует 2 для failed_compensated/recovery_required |

У `plan next` пустая волна с причинами ожидания — штатный exit 0. У `doctor`,
`native status` и `code doctor` exit 0 означает успешную диагностику, а не наличие
всех optional executables или проверенную runtime capability. Смотрите поля ответа.
У установочного `verify` exit 1 означает неуспешную verification.

## Optional Tool Profiles: `tools`

Тот же dispatcher, без отдельного CLI framework. Команды не устанавливают
зависимости и не меняют credentials/user config. Диагностика не отправляет
платный model workload; native qualification может использовать локальный
scripted provider для проверки реального dispatcher.

| Команда | Аргументы и результат |
| --- | --- |
| `tools list` | Builtin IDs и defaults `codex`/`baseline` |
| `tools show` | `--profile ID_OR_ABSOLUTE_YAML`, `--backend codex\|opencode`, обязательный `--root`; нормализованный policy и native config |
| `tools dry-run` | Те же флаги; deterministic config/digests без записи |
| `tools check` | Те же флаги; installed dependencies и live stdio MCP readiness |
| `tools catalog` | Те же флаги; dependency catalog и native audit выбранного клиента без inference; временные артефакты диагностики |
| `tools qualify` | `--backend codex\|opencode --root P --evidence-dir P`; те же profile/role флаги; core-issued native proof/catalog для поддержанного runtime |
| `tools smoke` | Те же флаги; backend help/version, dependency probes и OpenCode standalone probe; без model calls |
| `tools snapshot` | `--root P --output NEW_PRIVATE_YAML`; actual source manifest вне source |
| `tools graphify-build` | `--root P --artifact-dir P`, optional `--executable graphify`, `--snapshot F`, `--timeout 120`; native local-code-only builder с implementation/parser/interpreter binding |
| `tools index-build` | `--root P --snapshot F --artifact-dir P --command-json JSON --tool-version V`; optional `--version-argv-json`, `--settings-json`, `--timeout` (120s) |
| `tools index-verify` | `--root P --receipt F`, optional `--historical`; повторная проверка source/artifact/builder bytes |
| `tools apply` | Те же флаги плюс обязательные `--output NEW_PRIVATE_FILE --apply`; новый файл вне source/user config, без перезаписи |
| `tools browser-job` | `--profile ID_OR_ABSOLUTE_YAML --job ABS_JSON_FILE_OR_BOUNDED_JSON`; finite Node Playwright actions, artifacts и независимая regression |

Для `show/dry-run/check/catalog/smoke/qualify/apply`: `--profile baseline`, `--backend codex` и
`--role owner` — defaults. `--root` должен быть существующим абсолютным каталогом.
Роли `owner|architect|reviewer|helper` переводятся в ограничения профиля;
`reviewer-readonly` выбирайте с `--role reviewer`. Флаг `--graph-index F`
у этих команд передаёт ordinary frozen graph receipt; проверка нужна у
`check/catalog/smoke`, dry-run/apply не квалифицируют его.

`check/catalog` имеют exit 2 при required BLOCKED; optional NOT_AVAILABLE
сохраняется в JSON и не становится PASS. `smoke` имеет exit 2 с
`live_execution: BLOCKED_NOT_QUALIFIED`: успешный help или диагностический
handshake не доказывает model session/exact resume/effective permissions.
У `apply` target parent должен уже существовать; произвольная перезапись и
изменения auth/config запрещены. JSON содержит `applied` и output path.
У `qualify` evidence directory должен уже
существовать вне source и пользовательских config roots. Вывод не служит
переносимым разрешением: supervisor повторяет qualification для конкретного
worktree и проверяет каталог внутри каждого исполнения. При required MCP
нужно соединение именно native клиента и наличие required tools в его каталоге.

```text
python tools/harness.py tools list
python tools/harness.py tools show --profile baseline --backend codex --root /absolute/project
python tools/harness.py tools dry-run --profile /private/project-tools.yaml --backend opencode --root /absolute/worktree
python tools/harness.py tools check --profile coding --backend codex --root /absolute/worktree
python tools/harness.py tools catalog --profile reviewer-readonly --backend codex --role reviewer --root /absolute/worktree
python tools/harness.py tools smoke --profile baseline --backend opencode --root /absolute/project
python tools/harness.py tools qualify --profile reviewer-readonly --backend opencode --role reviewer --root /absolute/worktree --evidence-dir /private/opencode-proof
python tools/harness.py tools qualify --profile reviewer-readonly --backend codex --role reviewer --root /absolute/worktree --evidence-dir /private/codex-proof
python tools/harness.py tools apply --profile baseline --backend codex --root /absolute/project --output /private/run/tool-config.toml --apply
```

Примеры используют существующие project/private paths. `tools catalog --backend codex` использует Codex app-server без model turn и auth в отдельном
disposable home. `client_catalog_verified` относится только к этому thread;
`qualified_for_exec: false` и отсутствие reviewer qualification запрещают
переносить его результат на другой exec. OpenCode audit использует native
pre-turn hook с прерыванием до provider dispatch; реальный запуск отдельно
проверяет catalog/permissions и сохраняет привязанные к completion артефакты.
Допуск reviewer требует enforcement. Подробнее:
[Tool Profiles](TOOL_PROFILES_RU.md) и [Tooling acceptance](TOOLING_ACCEPTANCE_RU.md).

`tools list` включает восемь builtins: baseline, coding, architecture,
reviewer-readonly, browser-testing, documents, coding-context7,
architecture-context7. Context7 variants включают optional public anonymous
read; базовые coding/architecture его не запускают. Serena/Context7 recipes
лениво разрешаются через private native launchers. Dry-run не создаёт caches.

`browser-testing` без явной browser policy возвращает `CONFIG_REQUIRED`.
`tools browser-job` читает закрытый JSON `BrowserJob`: обязательны `root`,
`url`, `artifact_root`, `actions`, `regression_argv`; optional `expectation`
(default `passes`), `timeout` (30 s), `max_artifact_bytes` (8 MiB). JSON input
ограничен 65536 bytes, неизвестные/повторные keys отклоняются. `root` и
`artifact_root` — absolute paths; artifacts находятся вне source.
Есть хотя бы одна assertion, например `expect_text`; произвольного JS action нет.
Exit 0 — `COMPLETED` или `REPRODUCED`, остальные исходы дают exit 2. Это результат
job и независимой regression, не final acceptance gate всей задачи.

```text
python tools/harness.py tools graphify-build --root /absolute/source --artifact-dir /private/graph --executable graphify --timeout 120
python tools/harness.py tools browser-job --profile /private/browser-profile.yaml --job /private/browser-job.json
```

Обе команды запускают реальные инструменты, без model calls. Graphify создаёт
frozen snapshot при отсутствии `--snapshot`, использует native code-only
extraction и публикует receipt с toolchain identity. Browser job требует
запущенное разрешённое local HTTP приложение, configured official MCP path,
private Chromium cache и origin allowlist. Полный browser блок —
[Tool Profiles](TOOL_PROFILES_RU.md#playwright-и-docling).

Пример `browser-job.json` для приложения с кнопкой `#add` и результатом `#out`.
До запуска нужен настоящий `tests/browser_regression.py` данного проекта;
замените его на независимый тест конкретного дефекта.

```json
{
  "root": "/absolute/project",
  "url": "http://127.0.0.1:4173/app",
  "artifact_root": "/absolute/private/browser-jobs",
  "actions": [
    {"kind": "click", "selector": "#add"},
    {"kind": "expect_text", "selector": "#out", "value": "1"}
  ],
  "regression_argv": ["python", "-B", "tests/browser_regression.py"],
  "expectation": "passes",
  "timeout": 30
}
```

Для воспроизведения задайте `expectation: reproduces`: browser assertion должен
реально не пройти, а независимая regression завершиться ненулевым exit code.
Timeout, отсутствующий binary и неподтверждённый cleanup не считаются
воспроизведением. После scoped fix тот же job с `passes` требует успеха обеих
проверок и неизменности source во время проверки.

## Foreground work supervisor

`work` — отдельный namespace; legacy `init/check/gate` ниже сохраняется.

| Команда | Аргументы и действие |
| --- | --- |
| `work start` | `--contract F`; `--cwd` default current directory; optional `--run-dir`, `--state-dir`, `--codex`, `--plan`, `--native-disabled-proof`, `--max-planning-rounds`, `--format text\|yaml\|json` |
| `work status` | `--run-dir P`, optional `--summary`, `--verify-evidence`, `--format` |
| `work report` | `--run-dir P`, `--format`; сверяет актуальность evidence |
| `work watch` | `--run-dir P`, `--interval 2`, `--timeout 3600` в секундах. Пауза ограничена оставшимся временем. Тайм-аут, `UNKNOWN_OUTCOME` и `RECOVERY_REQUIRED` дают код 1 |
| `work resume` | `--run-dir P`; optional `--repair-journal`, `--new-attempt REASON`, `--codex`, `--plan F`, `--native-disabled-proof F`; original budgets сохраняются |
| `work stop` | `--run-dir P`, optional `--reason`; durable request, exact owned process cancellation |

В подкомандах `work`, где эти flags доступны, `--state-dir` задаёт global state
registry, а `--format` выбирает `text`, `yaml` или `json` с default `text`.
State directory по умолчанию берётся из установленного machine pointer, затем
platform state path. Новый run по умолчанию получает UUID под `state/runs`.
Путь global registry сохраняется в state; несовместимый override при resume
отклоняется. `work start/resume` имеют exit0 только при `ACCEPTED`, exit1 для
наблюдённого неуспеха, exit2 для parameter/integrity/capability errors. Status
различает recorded status и актуальную приёмку; stale acceptance не считается
accepted task в проверенном report.

`work status --verify-evidence --format json` возвращает `verification`.
`execution` описывает исполнение, `source_current` — актуальность исходников,
`independent_review_required` и `independent_review_current` — необходимость и
актуальность ревью. `null` означает отсутствие подтверждения.
`required_checks_recorded_passed` описывает сохранённые результаты проверок.
Для текущей приёмки нужны `status=ACCEPTED` и `evidence_current=true`.

Contract: [work schema](../schemas/work-contract.schema.json). Defaults:
max_attempts3 (initial edit включён), managed concurrency1, max_wall_seconds7200,
turn_timeout_seconds1800, mode native, ledger inform. Default `memory`:
contract v1 — `false`, contract v2 — `true`; явное значение сохраняется.
В managed-контрактах указывайте `memory: true` и `ledger: inform` явно.
Генератор `task` и `recipe` уже включает оба поля, что видно в `--dry-run`.
Общий лимит — 12 managed sessions, из них одновременно не более 3 reviewer.
Параллельность конкретного run задаёт contract. Max tokens проверяется по native
reported usage на границах turns, не внутри скрытого model runtime.

`inputs` — до 128 объектов `{path, sha256?}`; `path` абсолютный ordinary file,
`sha256`, если указан, — lowercase SHA-256. Внешний/ignored input не включается
автоматически только из-за упоминания в argv. В managed mode явный acceptance
cwd должен находиться внутри source checkout; внутренние абсолютные paths
переносятся в staging. Встроенный исходный checkout path внутри строки Python
или shell-фрагмента отклоняется: сделайте проверку staging-safe.

| Work budget | Default | Допустимые значения |
| --- | --- | --- |
| `max_attempts` | 3 | 1–100; initial edit включён |
| `max_concurrent_managed_agents` | 1 | 1–12; native mode требует 1; reviewers ≤3 глобально |
| `max_wall_seconds` | 7200 s | 1–604800; исходный deadline не сбрасывается |
| `turn_timeout_seconds` | 1800 s | 1–86400; ограничен оставшимся deadline |
| `max_tokens` | Отсутствует | 1–100000000; проверяется по reported usage между turns |

После interruption неизвестный usage при заданном token cap блокирует
продолжение/приёмку; восстановление не делает расход нулевым.

```text
python tools/harness.py work ledger --help
python tools/harness.py work memory --help
python tools/harness.py work format-bench --input TABLE.yaml --real-codex --repeats 5 --output BENCH.yaml --evidence-dir /absolute/private/eval
python tools/harness.py work format-bench --input TABLE.yaml --render --evaluation BENCH.yaml --evidence-dir /absolute/private/eval
python tools/harness.py repomap related-tests --root /absolute/repo --target src/auth.py --revision HEAD
python tools/harness.py repomap trace-to-code --root /absolute/repo --trace-file TRACE.txt --revision HEAD
python tools/harness.py repomap change-impact --root /absolute/repo --changed src/auth.py --revision HEAD
python tools/harness.py repomap symbol-context --root /absolute/repo --path src/auth.py --symbol validate_token --revision HEAD
```

Format bench optional labels: `--model installed`, `--environment-fingerprint`,
`--output-type table`. Render использует только совпадающий measured positive
receipt, иначе JSON. Неполное выполнение/environment failure даёт
insufficient_data с diagnostics, а не утверждение о model quality. `repomap`
выдаёт bounded results с source hashes/rank/reason/next_page; heuristics не
гарантируют полноту. Полные recipes и ограничения:
[execution](EXECUTION_SUPERVISOR_RU.md), [memory](MEMORY_AND_CONTEXT_RU.md),
[dynamic](DYNAMIC_AGENTS_RU.md), [eval](PERFORMANCE_EVAL_RU.md).

`work ledger` поддерживает `show` и `rebuild`; `show` требует event ID и принимает
`--offset 0 --limit 4096` (default limit8192). `work memory` также поддерживает
`show` и `rebuild`; memory store и repository identity задаются явно.
Inform/govern и recall доступны через Python API и supervisor integration,
а не отдельные CLI actions.
Используйте возвращённый `next_offset` на UTF-8 boundary. RepoMap `--offset`
является индексом строки результата, не byte offset; `--max-bytes` по умолчанию
8192 учитывает serialized UTF-8 output. Неполный inventory указан отдельно.

## Совместимый Run API

| Команда | Обязательные и дополнительные аргументы | Результат и запись |
| --- | --- | --- |
| `init` | `--run-dir P --contract F` | Создаёт приватный run, frozen contract и исходный baseline; не freeze итогового candidate |
| `attempt` | `--run-dir P --contract F --reason TEXT` | Новый уникальный attempt ID в том же run/task, с новой гипотезой/требованием |
| `freeze` | `--run-dir P` | Фиксирует candidate и toolchains; stdout содержит candidate_digest, files, kind |
| `check` | `--run-dir P --check ID`; optional `--cancel-file F` | Запускает command check из контракта; сохраняет logs/reports/result, печатает краткую сводку |
| `evidence` | `--run-dir P --check ID --record F` | Записывает source/content/visual/runtime assessment с копиями артефактов |
| `result` | `--run-dir P --record F` | Owner передаёт ready_for_review с exact digests и evidence_ids; это не gate |
| `gate` | `--run-dir P` | Root проверяет inputs, scope, checks, receipts/dependencies и актуальный state; пишет verdict |
| `status` | `--run-dir P`; optional `--verify-evidence`, `--summary`, `--max-output-bytes N` | Read-only snapshot; summary сокращает ответ, verify проверяет сохранённую accepted evidence |
| `handoff` | `--run-dir P`; optional `--verify-evidence`, `--max-output-bytes N` | Read-only metadata/checkpoint view; без verify не сканирует workspace |
| `checkpoint` | `--run-dir P --note TEXT --next TEXT` | Версионированные решения/контекст, snapshot, state и next safe step |
| `resume` | `--run-dir P` | Наблюдает inputs/processes/evidence; записывает reconciliation state и safe_to_start_new_owner |
| `ledger` | `--run-dir P --record F` | Записывает наблюдённого native owner; не создаёт и не закрывает native thread |
| `capacity` | `--run-dir P` | Подсчитывает ledger по budget.native_cap/root_counts/source; не обращается к backend |
| `operation` | `--run-dir P --id ID --action TEXT --status S`; `--proof TEXT` default `""` | Outcome planned/unknown/confirmed/failed; confirmed/failed требуют непустой proof |
| `runs` | `--store P` | Перечисляет непосредственные `P/*/state.json`; не выполняет полную проверку каждого run |

`status --max-output-bytes` разрешён только вместе с `--summary`. Для summary и
handoff default 8192, диапазон 2048–65536 **UTF-8 bytes сериализованного JSON**,
с резервом финального CRLF. Полный `status`, `runs`, `plan` и обычные managed results
не имеют такого output budget; не считайте их неограниченно удобными для вставки
в историю. Длинные logs остаются в run store.

### Параметры command check в JSON

| Поле | Обязательность / default | Семантика |
| --- | --- | --- |
| `id`, `kind`, `required` | Обязательны; kind=`command`, required boolean | Уникальный ID и frozen обязательность |
| `argv` | Непустой массив строк | Прямой процесс; shell expansions не выполняются |
| `timeout` | Обязателен, `0 < N <= 86400`, секунды | Ограничивается оставшимся run deadline |
| `cwd` | Default `contract.cwd` | Существующий абсолютный каталог |
| `expected_exit` | `0` | Ожидаемый exit дочерней команды |
| `effect` | `local_test`; также `read_only` | Runner не предназначен для deploy/preparation/external action |
| `resources` | `[]` | Именованные cooperating locks, получаемые в сортированном порядке |
| `tool_versions` | `{}` | Именованные version-probe argv; имя `executable` зарезервировано |
| `assertions` | `[]` | regex + stream=`stdout`/`stderr`/`combined` (default), min_matches=1, forbidden=false |
| `reports` | `[]` | Локальный path и format=`json` или `junit`; отчёт должен быть произведён этим запуском |

JSON report `equals` сопоставляет dotted object paths с ожидаемыми JSON values.
Boolean отличается от number на любой глубине; `1` и `1.0` считаются численно
равными. JUnit defaults: `min_tests=1`, `max_skipped=0`, `required_cases=[]`.
Поля JUnit в отчёте JSON и `equals` в JUnit отклоняются при проверке контракта.
GoogleTest `status=notrun`/`result=suppressed` и явные skipped/disabled cases не
закрывают required case; неизвестные execution status/result считаются ошибкой.
Обычный JUnit без execution attributes поддерживается.

Non-command checks используют `criteria` — непустой массив ID. JSON evidence
содержит kind, status=`satisfied|failed|not_run`, assessor, assessment, method,
criteria с объяснением каждого ID и artifact_paths. Методы: source_review для
source, agent_assessment/human_assessment для content,
agent_visual_review/human_visual_review для visual, observed_runtime для runtime.
Source требует также sources с URL/retrieved_at/claim/support/artifact; visual —
реально просмотренный image/PDF. Формат не удостоверяет личность автора.

Контракт: [JSON schema](../schemas/contract.schema.json), исполняемые проверки —
[`validate_contract`](../src/agent_harness/core.py). `budget.max_attempts=3` по
умолчанию; deadline отсутствует, пока не задан timezone-aware ISO timestamp.
Ordinary attempt не увеличивает лимит попыток и не продлевает/не удаляет deadline.

## Source context

| Команда | Аргументы и defaults | Ограничения и output |
| --- | --- | --- |
| `context pack` | `--root P --include FILE` (повторяемый) `--output F`; max-files=64, max-file-bytes=65536, max-bytes=262144 | Явный список, packet вне root, exclusive creation; source bytes, hashes, omitted/complete |
| `context verify` | `--root P --packet F` | Integrity/root binding + актуальные SHA включённых файлов; current/stale, не gate |
| `context read` | `--root P --file FILE`; start-line=1 **или** offset; lines=80, max-bytes=8192; optional expect-sha256 | Хэш всего UTF-8 файла и ограниченный excerpt; next_offset для продолжения |
| `context map` | `--root P`; query=`""`, focus-file/exclude повторяемые; остальные defaults ниже | Rust/Tree-sitter heuristic map, требует native binary; нет Python fallback |

Для pack флаги имеют вид `--max-files`, `--max-file-bytes`, `--max-bytes`.
Их диапазоны соответственно 1–256, 1–262144 и 1–1048576. **Здесь max-bytes —
суммарные исходные bytes включённого содержимого, не лимит JSON stdout.** Вход
serialized packet при verify ограничен 4 MiB. Слишком большой выбранный файл
может попасть в omitted; отсутствие `complete=true` нельзя выдавать за полный scope.

Для read: lines 1–2000, max-bytes 1024–65536 serialized UTF-8 bytes, вход до
16 MiB. Offset — **нулевой byte offset** на границе UTF-8; строки — с 1. Ответ
содержит полный sha256, start/end offsets, next_offset, truncated. `--expect-sha256`
принимает lowercase SHA-256 и предотвращает продолжение по изменившемуся файлу.

| `context map` флаг | Default | Допустимо |
| --- | --- | --- |
| `--max-bytes` | 8192 | 2048–65536 serialized UTF-8 bytes |
| `--max-files` | 4096 | 1–50000 |
| `--max-file-bytes` | 262144 | 1–1048576 |
| `--max-total-bytes` | 67108864 | 1–134217728 source bytes |
| `--timeout` | 10.0 | 0.1–30 секунд; wrapper допускает ещё 5 секунд для native call |
| `--query` | Пустая строка | До 4096 UTF-8 bytes |
| `--focus-file`, `--exclude` | Пустые списки | Повторяемые пути/исключения |

## LSP code

`AGENT_HARNESS_LSP_BACKEND=auto|python|native` выбирает transport; default
`auto` предпочитает проверенный Rust helper на Linux/Windows, без helper
выбирает Python. Явный `native`, повреждённый bundle и ошибка handshake
завершаются ошибкой без повторного запуска через Python. Snapshot backend
задаётся отдельно. Явный возврат — `python` перед новой Session; подробности
и platform prerequisites — [LSP reference](LSP_RU.md).

| Команда | Обязательные аргументы | Особенности |
| --- | --- | --- |
| `code doctor` | Нет; `--root .` default | Optional file/server/language/max-bytes; серверы не запускаются |
| `code symbols` | `--root P --file FILE` | Document symbols, включая проверенные cross-file locations |
| `code definition` | То же + `--line N --column N` | Location/LocationLink |
| `code references` | То же + line/column | Declaration включено; optional `--exclude-declaration` |
| `code rename` | То же + line/column + `--new-name TEXT` | Preview; optional `--output F` сохраняет полный plan вне root |
| `code apply` | `--root P --plan F` | Проверка reviewed plan и компенсируемая файловая транзакция |

Общие query flags: `--server` (JSON argv), `--language`, `--settings` (JSON object),
`--timeout` (20 секунд, 0.1–120), `--max-bytes` (8192, 1024–262144 serialized UTF-8
bytes). Doctor/apply принимают только свои перечисленные flags; у apply нет
server/language/timeout/settings. Line/column — с 1, column считает Unicode code
points; провод LSP — UTF-16. new-name: 1–256 символов без control characters.

Навигация открывает захваченные целевые файлы и повторяет запрос до использования
диапазонов; максимум три дополнительных прохода. Точные limits, metadata/DACL,
статусы и восстановление — [LSP reference](LSP_RU.md).

## Native

| Команда / переменная | Default и поведение |
| --- | --- |
| `native status` | requested/selected/available/platform/path/build_info; native preference при auto |
| `native build [--offline]` | Explicit local build; нужны полный source checkout, Cargo и C toolchain; offline требует подготовленного Cargo cache |
| `AGENT_HARNESS_BACKEND` | `auto`; также `python`, `native` |
| `AGENT_HARNESS_NATIVE` | Не задана; optional существующий **абсолютный** executable для developer override |

Auto при доступном проверенном binary выбирает Rust для любого размера
дерева. Без helper используется Python; размер дерева backend не меняет. `context map` вызывает
обязательную native repomap операцию независимо от Python routing snapshot.
Присутствующий повреждённый binary, неверный protocol, timeout или ошибка выполнения
не маскируются fallback. Details — [native boundary](CONTEXT_AND_NATIVE_RU.md#native-backend-и-маршрутизация).

## Planning helpers

У всех `plan` actions обязательны `--plan F --contract F`:

| Action | Дополнительно | Output |
| --- | --- | --- |
| `validate` | — | valid и IDs nodes; сверяет текущие contract/input digests |
| `brief` | `--node ID` | JSON с текстом точного owner brief |
| `next` | `--native-snapshot F` | Рекомендованная wave и причины blocked; не spawn/reservation |
| `repair-brief` | `--node ID --repair F` | Brief с failing check, log, expected и текущими bindings |

Helper читает файлы и может выполнять штатные read-only Git queries при snapshot;
не создаёт agents, worktrees, commits, новый gate и не изменяет run.
Формат/actual native inventory — [координация](ORCHESTRATION_RU.md).

## Установка и дополнительные интерфейсы

`doctor`, `install`, `verify`, `rollback`, `uninstall` маршрутизируются в installer.
Общие flags: package-root (default source package), codex-home (CODEX_HOME либо
`~/.codex`), skills-home (`~/.agents/skills`), state-dir, machine-overlay, apply,
native, cwd, manifest, max-child-threads. Значение и применимость флагов, выбор
private state, dry-run/apply/rollback — [SETUP](../SETUP_RU.md) и
[эксплуатация](OPERATIONS.md#диагностика-установки-и-откат). Наличие флага у общего
парсера не делает его действующим для любого installer action.

Optional MCP — отдельный read-only интерфейс metadata, см. [MCP_RU](MCP_RU.md).
Он не добавляет command checks, LSP writes или native spawn к CLI и не обязателен
для работы пакета. Native Codex controls принадлежат клиенту.

Исполняемые источники справочника: [cli.py](../src/agent_harness/cli.py),
[context.py](../src/agent_harness/context.py), [repo_map.py](../src/agent_harness/repo_map.py),
[lsp.py](../src/agent_harness/lsp.py), [native_cli.py](../src/agent_harness/native_cli.py),
[orchestration.py](../src/agent_harness/orchestration.py),
[installation.py](../src/agent_harness/installation.py),
[work_cli.py](../src/agent_harness/work_cli.py),
[work_contract.py](../src/agent_harness/work_contract.py),
[repomap_queries.py](../src/agent_harness/repomap_queries.py),
[format_bench.py](../src/agent_harness/format_bench.py). При расхождении установленного
`--help` с этой страницей сначала сверяйте версию/путь запускаемого пакета.

## Операции исполнения и native-контекста в 1.6.1

`work migrate --run-dir RUN --expected-generation N` даёт dry-run. Apply требует
`--apply --expected-plan-digest SHA`; `--recover OPERATION_ID` явно завершает
pending migration. `work benchmark validate|schedule|report --manifest FILE
--assets-root ROOT` проверяет offline portfolio; report требует `--trials FILE`.
Это не solve runner и не разрешение на model расход.

Для отдельного managed v2 → v3 plan-quality upgrade используется
`work migrate --run-dir RUN --expected-generation N --target-version 3`.
Apply добавляет `--apply --expected-plan-digest SHA`. Необязательный
`--max-planning-rounds N` только уменьшает исходный предел; повторите его при
apply, если он был в dry-run. Pending v3 завершается явно:
`work migrate --run-dir RUN --expected-generation N --target-version 3 --recover OPERATION_ID`.
Recovery использует frozen policy и не принимает новый round limit. Команда
не запускает assessment или модель, сохраняет исходные counters/deadline и
оставляет план unassessed до следующего допустимого resume. Default без target3
сохраняет прежний v1 → v2 маршрут; автоматического upgrade при status/resume нет.
Форматы, backups и barrier описаны в [миграции состояния](STATE_FORMATS_AND_MIGRATION_RU.md).
Для нового managed contract2 run `work start --max-planning-rounds N` также
только уменьшает исходный planning limit; для native/legacy contracts override
отклоняется. Resume не принимает новый limit и сохраняет frozen policy.

`agent-harness-session goal-update --session ID --goal TEXT --expected-generation N [--operation-id ID]`
обновляет краткую active goal через CAS. `intake [--event-file FILE]` принимает
allowlisted metadata (default stdin); `status --root ROOT` выводит coverage.
`verify-result --session ID --run-dir CORE_RUN --expected-candidate SHA` связывает
существующую current core приёмку с изолированным candidate.
Memory `show ID --kind semantic|episode|short_term` разрешает typed namespace;
`migrate|gc --scope KIND [--apply]` сохраняет originals и unresolved refs.
Общие `--state`/`--max-bytes` у session передаются перед именем операции.

Точные contracts и ограничения: [Стабилизация](STABILIZATION_RU.md).

Deterministic facts: `work memory file-fact ID --root ROOT --path RELATIVE_FILE`
и `symbol-fact ID --root ROOT --path MODULE.py --symbol NAME`; обе команды требуют
`--store` и `--repository-identity`. `show --kind fact` читает их typed namespace.
Они подтверждают точные bytes/координаты, а не поведение произвольного приложения.

`agent-harness-session context-config` показывает private scan limits.
Изменение через `--checkpoint-scan '{"max_records":64}'` или `--memory-scan JSON`
требует `--expected-generation N`. Это не Codex model/permission/compaction settings.
Общий session transport budget принимается только в диапазоне 2048–65536 bytes.
Текущие goal bytes/digest/generation и constraints обязательны даже после source
change. Когда required envelope не помещается, `BUDGET_TOO_SMALL` требует большего
бюджета; обязательные поля не обрезаются. Interrupted generation publication
блокирует resume с `SESSION_RECOVERY_REQUIRED`; сохраняйте private marker и
immutable generation для repair. Полный протокол: [Memory и context](MEMORY_AND_CONTEXT_RU.md).

`install --adopt-hook-sha256 SHA` явно принимает существующую single-handler
SessionStart группу по SHA256 от installer canonical(group). По умолчанию чужой
harness handler остаётся конфликтом; mixed groups отклоняются и с digest.

Текущий SessionStart launcher возвращает bounded JSON с
`hookSpecificOutput.hookEventName = "SessionStart"` и строкой
`hookSpecificOutput.additionalContext`.
Wire budget включает весь serialized JSON и escaping. Если required context
не доставлен, hook сообщает degraded/not_delivered; успешный bootstrap не
заявляется. SessionStart с `session_id`/`cwd` без agent fields может установить
root scope, сохраняя observed agent identity как unknown. Config/JSON fixtures
и `verify --native` не подтверждают fresh-client lifecycle или trust конкретного
клиента: для этого нужна отдельная квалификация его версии и платформы.

## Verified managed contracts

`work start --contract <private-contract.yaml> --plan <private-plan.yaml> --cwd <source>` принимает согласованные contract/plan v2. В v2 обязательны mission/node_checks, у плана mission_digest/generation, а у узлов requirement_ids/checks.local/checks.integration. `work status --run-dir <run> --verify-evidence` показывает current requirements и проверяет raw node evidence. Без --plan managed v2 использует structured planner также при cap1. [Формат и ограничения](VERIFIED_TASK_FLOW_RU.md).

`work mission-update --run-dir <run> --contract <new.yaml> --reason <explicit-change>` сохраняет immutable successor mission без model call. `work resume --run-dir <run> --plan <new-plan.yaml>` продолжает новое поколение, сохраняя старые budgets/usage и проверяя новую mission binding.

`work benchmark task-flow-experiment prepare|verify|aggregate --help` подготавливает source-bound matched arms и агрегирует будущие independent reports без запуска моделей. [Входы, ограничения и примеры](TASK_FLOW_PREPARATION_RU.md).
