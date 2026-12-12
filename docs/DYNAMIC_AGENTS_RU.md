# Динамические агенты и DAG — 1.8.0

[Supervisor](EXECUTION_SUPERVISOR_RU.md) · [Координация](ORCHESTRATION_RU.md) · [Приёмка](ACCEPTANCE.md)

Harness использует два отдельных режима. Выбирайте один режим для work task;
native child cap и supervisor global quota имеют разную семантику.

| Режим | Кто управляет model sessions | Ограничение |
| --- | --- | --- |
| `mode: native` | В профильном запуске координатор делает правку. Код проверяет отдельная сессия ревьюера | По одному вызову за раз. Вложенная делегация выключена |
| `mode: managed` | Supervisor запускает отдельные Codex exec/resume в принадлежащих run worktrees | Contract cap 1–12; global active model sessions≤12, включая planner, reviewer и integration owner; reviewers≤3 |

Локальный Python controller не потребляет model slot. Другой managed run с
тем же `--state-dir` использует тот же OS-backed registry. Изолированные
state roots намеренно независимы; для общей квоты используйте один state root.

## План и условный spawn

Для legacy contract v1 cap1 допускает один implicit node. Managed contract v2
требует validated explicit plan либо structured planner также при cap1;
новый managed run дополнительно проходит plan-quality assessment. Cap1
ограничивает конкурентность и не объединяет независимые outcomes автоматически.
Planner вызывается с `--output-schema` по
[`agent-plan.schema.json`](../schemas/agent-plan.schema.json), либо используется
явный `work start --plan PLAN.yaml`. План сохраняется в Strict YAML.

Supervisor проверяет уникальные task IDs, известные dependencies, отсутствие
циклов/self-dependency, acceptance IDs, read/write scopes, read-only reviewer,
исходные budgets и пересечения одновременно editable scopes. JSON syntax и
schema validity не заменяют эту semantic validation.

![Managed v2: DAG и единая приёмка](diagrams/managed-worktrees.svg)

[Редактировать в draw.io](diagrams/managed-worktrees.drawio) · [Все схемы](diagrams/README.md)

<details>
<summary>Mermaid source той же схемы</summary>

```mermaid
flowchart TD
    P["Plan v2: schema / semantic validation + quality gate"] --> Q["Ready set: до 12 model sessions, reviewers ≤3; critical path"]
    Q -->|"независимый scope A"| A["Codex A / owned worktree A"]
    Q -->|"независимый scope B"| B["Codex B / owned worktree B"]
    A --> PA["Worker A: local acceptance, patch + session / receipts"]
    B --> PB["Worker B: local acceptance, patch + session / receipts"]
    PA --> I["Staging: durable integration + integrated node checks"]
    PB --> I
    I --> D["Current node receipts: открыть зависимую работу"]
    D --> Q
    I --> F["Один candidate: coverage, fresh review v3 + core gate"]
    F --> V["Accepted staging candidate / actual cwd в report"]
    I -->|"conflict / scope violation"| C["BLOCKED_AMBIGUOUS: bounded conflict task"]
```

</details>

После завершения исполнителя планировщик пересматривает очередь и запускает
доступные независимые узлы, пока другие продолжают работу. Для зависимого узла
нужно завершить его предпосылки. Интеграцию в итоговую копию выполняет один процесс.
Порядок зависит от длины оставшегося критического пути и влияния изменений.
Observed durations уточняют estimates. Spawn cost может исключить лишний
короткий параллельный node. Это heuristic, не точный ETA и не доказанный
оптимум. Заблокированные dependencies не порождают бесполезные sessions.
Контракт разрешает до 12 одновременных model sessions. Не больше трёх
reviewer могут работать одновременно во всех runs одного state root;
свободные слоты могут занимать другие роли. Меньший contract cap сохраняется.

## Effort managed-ролей

В `work start` и `task` с профилем действует [таблица ролей](CLI_REFERENCE_RU.md#профиль-модели).
Её значения имеют приоритет над прежним выбором усилия по риску.
При высоком риске `owner` переходит на маршрут специалиста.
Правила ниже относятся к прежнему контракту без профиля.

Узел плана может задать `reasoning_effort`. Owner/architect/diagnostician
допускают `medium` или `high`, reviewer — `high` или `ultra`. Без override
`risk: high` выбирает `high` исполнителю и `ultra` reviewer; при меньшем риске —
`medium` и `high` соответственно. Параметр передаётся конкретному
`codex exec/resume`; model/provider и effort координатора сохраняются.
Structured planner использует `high`. Mandatory plan-quality и final review
берут максимальный риск frozen plan: `high` выбирает `ultra`, иначе `high`.
Native-роли из TOML и native child cap настраиваются отдельно.


## Подавление рекурсивного native spawn

Управляемые исполнители и профильный координатор получают локальные параметры CLI.

```text
codex -c agents.enabled=false -c features.multi_agent_v2=false exec --json ...
```

Overrides не меняют пользовательский `config.toml`. Флаги в `--help` сами по
себе не доказывают отсутствие native tools. Для managed cap>1 требуется
отдельное наблюдение доступных model tools, привязанное к binary hash, CLI
version, exact thread ID и неизменному JSONL artifact. Proof имеет ограниченную
актуальность; текущая policy — 24 часа. Формат и проверка находятся в
[`managed_execution.py`](../src/agent_harness/managed_execution.py).

```text
python tools/harness.py work start --contract TASK.yaml --cwd /absolute/clean-repo --run-dir /absolute/private/run --state-dir /absolute/private/state --plan PLAN.yaml --native-disabled-proof PROOF.yaml
```

Без проверяемого suppression proof конкурентный запуск прекращается до spawn
со статусом `BLOCKED_ENVIRONMENT`. Доступная альтернатива — native coordinator
или managed cap1. Prompt «не создавай агентов» полезен как task constraint,
но не заменяет проверку tools inventory. Создание sessions через connectors
остаётся запрещённым worker contract; supervisor не заявляет hook над всеми
встроенными tools Codex.

## Worktree isolation и интеграция

Managed mode требует clean исходный checkout. Dirty user tree сохраняется и
даёт blocker; harness не делает reset/stash/forced pull. Run создаёт отдельный
staging worktree и worktree каждого writer от явной base revision.
Mapping task→worktree→base→role сохраняется с ownership token.

Worker возвращает изменения через scoped patch. Untracked файлы включаются
только после проверки scope и исключения secret artifacts. Интегратор
последовательно делает `git apply --check`, затем применяет patch в staging.
Конфликт остаётся явной задачей, а не force overwrite. После объединения
существующий freeze/check/gate проверяет единое дерево заново.

Итоговый candidate остаётся в staging. `work report` показывает actual `cwd`
и original `source_cwd`; successful gate не переносит результат автоматически
в пользовательский checkout и не публикует ветку. Перенос/публикация требуют
действующего основания и отдельной проверки текущего дерева.

Worktree разделяет файловые writers, но не создаёт OS sandbox. Worker
наследует разрешения Codex и получает task scope. Reviewer запускается
read-only; обнаруженный patch reviewer отклоняется. Worktrees и evidence
сохраняются для inspection/recovery; автоматического удаления чужих paths нет.

Recovery сначала проверяет принадлежность staging/worker cwd текущему run:
base revision, role, task, repository common dir и ownership record. Проверка
предшествует resume модели и чтению patch из назначенного worktree. Подмена
сохранённого path внешним checkout не разрешает работать в нём. Потерянный
registry/checkpoint либо ещё живой orphan child сохраняет blocker и слот.

## Lifecycle и сбои

Agent YAML содержит role, contract hash, base/worktree, process creation
identity, exact thread ID, deadline, attempts, heartbeat/progress, log offsets
и checkpoint. Global model lease удерживается до завершения конкретного
process tree; PID-only или записанное `running: false` не освобождает writer.

Это относится и к exceptional path: ошибка сохранения checkpoint после выхода
leader не отменяет завершение его private POSIX process group. Отдельно
подтверждается отсутствие живых members; zombie не является writer. Если
это нельзя доказать (например, `/proc` относится к другому PID namespace),
результат остаётся uncertain, а слот не переиспользуется. Исчезновение leader
само по себе не разрешает reclaimed slot ни в inventory, ни в новом acquire.
Не удаляйте ownership receipts для обхода этой блокировки. Process group не
является защитой от враждебного процесса, намеренно покидающего свою группу.

Timeout/cancel сначала запрашивает мягкое завершение, затем использует
контролируемый terminate. Unknown outcome не считается ready или integrated.
Повторный foreground resume сверяет сохранённые процессы и actual source,
прежде чем разрешить новый writer. Финальные combined-test repairs выполняет
integration owner в прежнем staging cwd через exact session resume.

Планировщик сохраняет process identity и usage до перехода к workers.
При заданном token budget восстановление interrupted wave блокируется,
если полные usage receipts не были сохранены: restart не обнуляет расход.
Обычное восстановление без token cap сохраняет прежние attempts и deadline.

Сравнение single/2/3/5 требует одинаковых задач и учёта planner/spawn/merge/check
costs. До таких измерений дополнительная параллельность не означает ускорение.

## Optional backend/profile на узле

Поле `execution` в contract или узле plan задаёт backend и versioned profile;
узел наследует отсутствующие поля. Например, один узел может явно выбрать
`codex`, другой — `opencode`. Выбор не создаёт дополнительную квоту: оба
используют прежний registry до 12 managed model sessions и до 3 reviewers.
Worktree создаёт harness; `codex --worktree` не используется.

Tool dependency diagnostics выполняются до model admission. Неподдерживаемый
backend, mandatory MCP failure или недоказанное подавление native children
блокируют запуск. OpenCode проходит native pre-turn qualification для выбранного
worktree/роли и проверяет execution-bound catalog перед каждым model request.
Неуспешная qualification остаётся `BLOCKED_NOT_QUALIFIED`. Fixture
интеграции отдельно проверяют смешанный DAG и recovery без платных model calls.
OpenCode internal scheduler/child sessions не приравниваются к managed DAG.

Final reviewer выбирается отдельным `review_execution` с тем же форматом.
Read-only role требует effective tool catalog и отрицательную проверку записи;
шаблон deny или prompt не квалифицирует клиента. Без них допуск BLOCKED.
Профиль `reviewer-readonly` сам по себе не разрешает shell/MCP code execution.
См. [Tool Profiles](TOOL_PROFILES_RU.md), [OpenCode](OPENCODE_RU.md) и
[Tooling acceptance](TOOLING_ACCEPTANCE_RU.md).
