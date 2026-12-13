# История изменений

## 1.8.1

- Приёмка native-задачи требует подтверждения исполнения. После раннего прерывания `resume` проверяет исходники и запускает пропущенную работу. Запрос остановки во время gate учитывается до публикации результата.
- Восстановление managed-задач обрабатывает прерывание на `FREEZING` и явный повтор остановленного исполнителя после `NO_PROGRESS`. Необязательная проверка не определяет причину ремонта.
- Контракты отклоняют критерии чужого формата отчёта. Gate сверяет состав и содержимое квитанций под блокировками для всей цепочки зависимостей. Общие узлы повторно используются в пределах одного обхода.
- Память учитывает неполный поиск отменённых фактов. Повтор операции сверяет исходные наблюдения Memory и Ledger. Контрольные точки проверяются до публикации, а дочерний агент с именем `root` получает отдельную сессию.
- Строгая проверка Codex распознаёт доверенные обработчики событий Harness. Блокировку кеша v2 освобождает ОС. Исправлены тайм-аут и коды возврата `work watch`. Рецепты явно задают память и Ledger.

## 1.8.0

- Три режима моделей, проверка доступности перед запуском и смена профиля при продолжении.
- Рецепты задач, ограничения Lua, поиск связанных тестов и независимое ревью после самопроверки.
- Очередь готовых задач, проверяемое восстановление и наблюдение за событиями Codex.
- Групповое хеширование, потоковый протокол Rust, индексы SQLite и ограниченная очистка.
- Общий ZIP и отдельные сборки Windows и Linux x86-64. GitHub Actions проверяет отсутствие тестов Harness в пользовательских архивах и пакетах Python.

- OpenCode guard проверяет живые MCP и при штатной отмене чтения после terminal
  SSE, а не только при сетевом EOF. Ошибка потока, отказ отмены или disconnect
  не создают успешную response-квитанцию. Требования matching catalog audits,
  native stop, exit 0 и остановки дерева процессов сохранены.
- Добавлены семь регрессионных Web Streams сценариев. Связанный набор с
  настоящим OpenCode и локальным scripted provider: 76 PASS, 1 SKIP.
- Устранена гонка fake Codex RPC peer: barrier и trailing partial JSON теперь
  попадают в pipe одной ограниченной записью. Recovery assertions и runtime
  сохранены; исходный полный FAIL и результаты адресного повтора разделены в notes.
- Реальная связка OpenRouter Hydrogen/Flex → Serena + Context7 прошла после
  исправления: tool results, финальный каталог и cleanup проверены. Это
  наблюдённый scoped smoke, а не приёмка произвольной инженерной задачи.
- README, operator runbooks и редактируемые draw.io/SVG схемы разделяют
  переносимые команды, локальные helpers, источник модели и host-side tools.

Эти изменения находятся в исходниках после тега `v1.7.0`. Опубликованный ZIP
1.7.0 не заменяется. Следующая поставка описана в
[подготовленных заметках](docs/RELEASE_NOTES_NEXT.md); новый тег не опубликован.

## 1.7.0 — 2026-11-17

- Optional Strict YAML Tool Profiles: role/tool allowlists, mandatory readiness,
  runtime catalog/provenance и fail-closed drift checks без изменения baseline.
- Отдельный OpenCode V2 managed leaf adapter, exact session resume и общие с
  Codex лимиты supervisor: 12 sessions, 3 reviewers, scopes, checks и final gate.
- Изолированные per-worktree Serena и Context7 launchers; frozen Graphify
  source/index binding; проверяемый ast-grep rewrite; finite Playwright runner
  с независимым regression test. Docling исключён из подключения.
- Experimental strict Codex transport через owned stdio app-server, native
  allow/deny и same-session recovery. Paid Codex workload не квалифицирован.
- JSONL receipts и закрытые schema variants сохраняют tool identities и
  readiness; прежние contract/checkpoint digests и default Codex/baseline сохранены.
- Русские operator runbooks, техническая матрица capabilities и draw.io/SVG схемы.
- Linux regression baseline: 1370 passed, 75 skipped, 0 failed на d58aac54;
  release version delta проверяется отдельно. Skipped не объявляются PASS.

[Заметки о выпуске 1.7.0](docs/RELEASE_NOTES_1.7.0.md).

## 1.6.1 — 2026-11-10

- SessionStart/start/checkpoint/govern используют bounded instruction context без
  рекурсивного snapshot домашнего каталога. Partial provenance не разрешает
  source acceptance или произвольный reuse; full gate остаётся строгим.
- POSIX installer/verify сохраняет точную owned-команду для безопасных алиасов
  одного Python в одном каталоге, без смешения virtualenv и чужих handlers.


- Объединены недостающие recovery/YAML/schema исправления ветки582c5d7.
- Глобальные managed leases:12 model sessions, максимум3 reviewer; budget и
  cancellation проверяются перед reservation/dispatch, включая медленные записи.
- Effort по роли/риску передаётся конкретному exec/resume, mandatory reviewer
  учитывает максимальный риск frozen plan; настройки координатора сохраняются.
- Auto snapshot предпочитает проверенный Rust для любого размера дерева.
  Независимый LSP auto использует Rust/Tokio на Linux/Windows; Windows helper
  запускается suspended и привязывается к private kill-on-close Job до resume.
- Убраны13 устаревших release/review/research Markdown; действующие руководства,
  Mermaid и draw.io/SVG приведены к текущему коду. GitHub Releases сохранены.

- Восстановление local slots на Windows учитывает занятые own leases при
  расширении пула; неполное доказательство исходников запрещает старый replay,
  а повторное применение checkpoint и broken-pipe replay остаются идемпотентными.
- Native bundles пересобираются для версии 1.6.1; installer, политика и текущие
  руководства используют ту же версию. README упрощён и актуализирован.

[Заметки о выпуске 1.6.1](docs/RELEASE_NOTES_1.6.1.md).
Опубликованный v1.6.0 и его assets остаются неизменными.

## 1.6.0

- SessionStart добавляет короткий начальный контекст и связывает продолжение сессии
  с сохранённой целью, квитанциями и явной проверкой актуальности.
- Проверка плана, исполнение узлов и итоговое ревью связаны с одним кандидатом.
  Восстановление сохраняет дедлайны, счётчики и доказательства предыдущих вызовов.
- На Windows сравнивается физическая идентичность каталогов с учётом коротких имён.
  Подготовка benchmark сохраняет Git-байты при CRLF, а компактные пакеты учитывают
  длинные пути и разные диски в прежнем лимите.
- Захват журнала и его проекций согласован между процессами. Кэш проверяет байты
  перед повторным использованием, а восстановление сверяет маркер до записи.
- Полный набор Python-тестов выполняется четырьмя непересекающимися частями
  для каждой пары ОС и версии Python.

[Заметки о выпуске 1.6.0](docs/RELEASE_NOTES_1.6.0.md).

### Нативная файловая система и опциональный Linux LSP

- Существующий native executable использует переиспользуемую library/dispatch.
  Legacy snapshot/repomap/info v1 сохранены; явный wire v2 добавляет ограниченный
  закрытый capabilities contract с проверкой duplicate keys и типов.
- Linux snapshot/RepoMap используют общее anchored read/hash ядро: bounded
  two-pass reads, streamed SHA-256, deadline/cancel и identity checks. Добавлены
  compiled race regressions и Python/native conformance gate.
- Linux Tokio LSP stream mode обслуживает одну полную Session с bounded IO,
  Content-Length framing, cancellation и owned process-group cleanup. Python
  сохраняет semantic policy. Default transport — Python; native выбирается явно
  через `AGENT_HARNESS_LSP_BACKEND`, без повторного запуска при ошибке.
- Python verified core, файловые consumers, runner, Codex adapter, installer и
  WindowsJob сохраняются. Windows/macOS strict filesystem и native LSP
  qualification, общий кроссплатформенный релиз и улучшение качества модели
  этой записью не заявлены.
- Общий regression gate выявил унаследованный разрыв frontier независимых nodes.
  После интеграции перепроверяются все завершённые nodes на текущем candidate;
  bounded repair выполняется до интеграции остальных сохранённых результатов
  волны. Строгий root gate сохранён, completion replay не создаёт новый вызов.

## 1.5.1 — 2026-11-02

Первый самостоятельный patch release после 1.5.0. Включает исправления
независимого аудита A1–A11 и последующие регрессии по Windows JSON-state.
Старые теги и вложения v1.5.0 сохранены. Подробности:
[release notes 1.5.1](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/RELEASE_NOTES_1.5.1.md).

- Acceptance core, workspace lock и report теперь связаны с одним candidate;
  ранний managed resume создаёт core только после staging, старый mismatch
  не подтверждает прежний PASS. Read-only status не воссоздаёт ownership.
- POSIX cleanup выполняется и после завершения leader. Слот освобождается
  только при подтверждённом завершении owned tree; uncertain outcome не
  превращается в свободный slot из-за отсутствующего PID лидера.
- Usage требует обоих nonnegative integer counters. Пустой/неполный usage
  блокирует token-capped запуск; legacy aggregates без доказанной полноты
  не подтверждают старую приёмку при заданном `max_tokens`.
- Repairable model failure проходит законный finite repair переход;
  resolved managed environment blocker возвращает задачу через preflight.
- Bounded Python inventory сообщает неполноту сразу при остановке обхода.
  Ledger govern учитывает отзыв/supersession; verified memory требует
  уникального полного покрытия evidence IDs действующими receipts.
- Linux rename проверяет inode flags через descriptor/ioctl и отклоняет
  неподдерживаемые flags и inherited ACL до изменения originals. Все backup
  и replacement copies проверяются до первой замены.
- Длинные обычные local paths не считаются одним credential token; known/env
  secrets и opaque components продолжают проверяться. Ошибка Ledger не
  теряет checkpoint уже завершённого model process.
- Failure diagnostics сохраняются отдельным immutable YAML packet с digest;
  Ledger хранит краткий факт и evidence pointer, а exact resume получает
  диагностический sample. Для обычного traceback/compiler diagnostic допускается
  проверка компонентов существующего пути внутри candidate или private run;
  проверка исходного текста на known/env secrets выполняется до этого шага.
- Интеграционная проверка дополнительно закрыла гонку создания общего private
  каталога параллельными workers: тип созданного объекта проверяется повторно.
- После двух Windows CI дополнительно исправлена атомарная запись JSON state:
  reader открывает `FILE_SHARE_DELETE`, writer заменяет поколение через Win32
  `FileRenameInfoEx` с POSIX semantics. Старый `os.replace` всё ещё отказывал
  даже с новым reader; удержанное чтение и замена проверяются отдельно.
  Владение native handle/descriptor и закрытие явные; права, writer lock,
  реальная ошибка записи и семантика cancellation не меняются.

Подробности и воспроизводимые проверки: [A1–A11](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/AUDIT_FIXES_1_5.md).
Model/provider/permissions, compaction 500000 и cap5 не менялись.

## 1.5.0 — 2026-11-02

- Foreground Execution Supervisor с настоящим Codex exec/exact resume,
  независимым freeze/check/gate, finite repair, stop/recovery и global writer registry.
- Strict YAML, pinned vendored parser/license/hash, durable journal/checkpoints,
  backward-compatible JSON receipts и reversible migration.
- Evidence-bound Ledger, opt-in three-tier memory, context reducer, conservative
  cache и четыре RepoMap query; real format A/B и automatic JSON/TOON selection.
- Validated structured DAG/critical path, managed worktrees, глобальные cap5,
  process birth identity и serial staging integration.
- Documentation Author/Reviewer, style50, guides/diagrams, reproducible ZIP_STORED
  и extracted fresh install/verify/reinstall/rollback checks.
- Установка сохраняет пользовательские model/provider/reasoning/permissions,
  compaction500000 и явно выбранный native child cap5.

Детали, migration, наблюдаемые ограничения и pilot results:
[release notes](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/RELEASE_NOTES_1.5.0.md).

Документация 1.5.0 дополнена редактируемыми draw.io схемами и SVG-экспортами.
Уточнены declared inputs, сохранение token budgets при recovery и передача
accepted managed candidate из staging. Cache v3 требует доказанного конечного
Windows runtime; ordinary global/venv/POSIX Python и unsupported checks дают
miss, v1/v2 records остаются историей. Это не меняет fresh final runner/gate.

## 1.4.2 — 2026-11-01

Полная актуализация документации и релизной поставки поверх исправлений R01–R14.
Алгоритмы runtime, schemas и dependencies сохранены. Переносимый default
`agents.max_concurrent_threads_per_session` повышен с 4 до **5**. Более строгий
пользовательский cap и сохранённое preference overlay не повышаются автоматически;
для установленного профиля есть явный `install --max-child-threads 5`.
Model/provider/reasoning, permissions и compaction 500000 не меняются.

- Подробный README: состав, установка, настройки моделей, Rust/RepoMap/LSP,
  экономия контекста, долгие задачи, приёмка, обновление и диагностика.
- Новые индекс документации, архитектурный справочник, config reference и
  полный каталог CLI с аргументами, defaults, единицами лимитов и exit codes.
- Обновлены POSIX/PowerShell инструкции, update/rollback/recovery,
  autoload, optional MCP/plugin и границы локального Codex/hosted Work.
- Встроенные Mermaid-схемы объясняют исполнение, загрузку инструкций, путь
  контекста, backend routing, попытки, gate и транзакции rename/установки.
- Добавлен воспроизводимый локальный managed-run пример с реальными receipts,
  accepted verdict, stale detection и новой attempt.
- Уточнены короткие workflows/roles/skills/templates: references установленного
  пакета, актуальность evidence, ограничения outputs и сохранение recovery state.
  Объём bootstrap и skills не увеличен ради подробных справочников.
- Отдельный Harness Assistant plugin обновлён до 1.3.1 вместе со своими skills;
  его независимая версия не подменяется номером всего harness.
- Старые аудиты и исследования отмечены как датированные snapshots; прежние
  числа проверок и измерений не переобъявлены результатами нового релиза.
- Версии Python/installer/native согласованы на 1.4.2. Релизный ZIP содержит
  соответствующие native bundles, инструкции применения, patch, checksums,
  verification manifest и автономную галерею диаграмм.

Подробности: [релиз 1.4.2](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/RELEASE_1_4_2.md),
[индекс документации](docs/INDEX.md).

## 1.4.1 — 2026-11-01

Исправления всех R01–R14 из повторного аудита. Подробности и границы проверки —
[отчёт 1.4.1](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/REVIEW_1_4_1.md).

- Evidence: JSON boolean больше не равен number, включая вложенные значения;
  GoogleTest `notrun`/`suppressed` не удовлетворяет обязательный test case.
- Runner: attempt и workspace lease согласованы до запуска команды; gate
  повторно проверяет точное состояние под lock перед публикацией acceptance.
  Исчезновение ранее принятого optional receipt делает evidence устаревшим.
- Install/rollback: сохраняются Linux ACL/xattrs и поддерживаемые Windows DACL;
  вся транзакция проходит metadata preflight, обнаруженные чужие изменения
  сохраняются, неизвестное восстановление отражается в recovery state.
- LSP navigation повторяет запрос на открытых снимках целевых документов.
  Rename проверяет backup до компенсации и результат после неё; ограниченный
  ответ сохраняет статус, counts, digest и recovery receipt. Минимальный ответ
  проверяется до записи исходников.
- Чтение context packets и установочных файлов ограничено по размеру,
  использует nonblocking open и проверяет тип/идентичность открытого файла.
  На Windows второе bounded чтение выявляет изменение содержимого даже при
  задержке обновления file timestamps; scanner/snapshot не меняет свой путь I/O.
- Rust scanner: исправлена совместимость character classes с Python fnmatch;
  оба backend сохраняют пробельные символы в имени Git-root.
- Native build явно выбирает host target, связывает source fingerprint с
  собранным и скопированным бинарником, сохраняет прежний bundle при неудачном
  восстановлении. Реальная offline Cargo-проверка включена в native CI.
- Порог compaction 500000, model/provider/reasoning и permissions сохранены.
  Сервер, база данных и новые runtime dependencies не добавлены.

## 1.4.0 — 2026-11-01

Работающие локальные инструменты для больших репозиториев.

- Scanner/snapshot перенесён в Rust: inventory, metadata, SHA-256 и canonical
  manifest. Python backend сохранён для совместимости и прямого A/B; отсутствие
  native helper допускает fallback, найденная ошибка native — нет.
- `context map`: Tree-sitter definitions/references, граф файлов и PageRank с
  приоритетом задачи/выбранных файлов, output budget и content/revision binding.
  Граф живёт в памяти процесса; SQLite, daemon и embedding store отсутствуют.
- `code symbols/definition/references/rename/apply`: LSP по локальному stdio,
  cleanup child tree, UTF-16 positions, digest-bound rename preview и применение
  с проверкой всех входов/компенсацией ошибок.
- `native status/build`, фиксированный Cargo.lock, готовые native bundles и
  notices зависимостей. Обычная работа не требует compiler или скачивания.
- Убраны задержки POSIX subprocess polling; auto оставляет маленькие деревья
  на Python и использует Rust для больших, сохраняя полный rehash inputs.
- Исправлены silent-empty Git inventory/stage failures, слияние разных Unix
  имён с backslash, потеря concurrent permissions при rollback rename, неверный
  fallback повреждённого bundled symlink и пустая карта при слишком подробной
  metadata в бюджете 2 KiB.
- Windows: корректно разбираются encoded drive URI Pyright, сохраняются legacy
  и modern DACL; неизвестный исход восстановления прав не объявляется успешным
  откатом и оставляет recovery receipt с backup.
- CLI/workflows/skills используют готовые возможности по задаче. Existing
  handoff, bounded excerpts, compaction 500000 и пользовательские модели сохранены.
- FIFO/nonblocking, CRLF output cap, running MCP status и snapshot identity guards
  из 1.3 сохранены; native compatibility и command/gate проверяются отдельно.

## 1.3.0 — 2026-11-01

Дополнительное ревью, ограниченные tool outputs и продолжение долгих задач.
Архитектура и границы — [контекст и native core](docs/CONTEXT_AND_NATIVE_RU.md).

- Зарезервированное имя `tool_versions.executable` больше не может затереть
  fingerprint проверяемого executable; validation и runtime отклоняют коллизию.
- Regexp/report validation имеет отдельный timeout и изолированный worker.
  Строго literal assertions без reports остаются в быстром ограниченном пути.
  Таймаут сохраняет неуспешный receipt и закрывает ledger; raw evidence остаются.
- Выполняющаяся проверка без готового `result.json` видна через MCP metadata.
  Неполные/повреждённые evidence не выдаются за passed.
- Добавлены `status --summary`, read-only `handoff` и `context read` с полным
  file hash, проверкой изменения и ограничением реального размера JSON.
- Checkpoint проверяется на integrity и binding. Notes предыдущей попытки
  не переносятся в текущие инструкции. Freshness по умолчанию неизвестна.
- CLI загружает runner только на нужных маршрутах. Snapshot сокращает повторные
  metadata queries и отклоняет изменение объекта во время чтения.
- Nonblocking regular-file reads закрывают зависание при подмене файла на FIFO;
  UTF-8 pagination и Windows CRLF входят в проверки output budget.
- Optional `tool_output_token_limit=4096` описан отдельным примером; автоматически
  не применяется. Compaction 500000, модели, reasoning и безопасность сохранены.

## 1.2.0 — 2026-11-01

[Отчёт 1.2.0](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/REVIEW_1_2_0.md): исправления F01–F11, OS-lock recovery,
обязательные JUnit cases, shared-record IDs, сохранение чужих edits при rollback,
точные executable fingerprints, зависимые задачи и честная свежесть evidence.
Добавлены source packets, review/handoff/wiki/experiment templates и browser
workflow. Локальное ускорение достигнуто сокращением повторных Git/probe/hash
операций; provider/model/effort и порог 500000 сохранены.

## 1.1.1 — 2026-11-01

Исправления по аудиту исходного `main` и сокращение повторяющихся инструкций.
Подробности проверки — [отчёт 1.1.1](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/REVIEW_2026-11-01.md).

- Старый JUnit/JSON report не подтверждает новый запуск; обновлённый отчёт с теми
  же байтами допустим. Ошибки parsing/copy/snapshot сохраняют failed evidence и
  завершают запись процесса.
- `resume` проверяет принятое evidence и всю цепочку зависимостей общим валидатором.
  Новая attempt не увеличивает max_attempts и не отменяет/продлевает deadline.
- Native capacity учитывает явный `root_counts`: лимит только потомков Codex
  поддержан вместе с общим лимитом. Допустим один owner; checkout распознаётся
  по настоящим Git metadata, включая linked worktrees.
- Финальные manifest/active writes входят в установочную транзакцию. Сбой
  компенсируется, orphan targets не дают ложный unchanged/verified.
- Откат TOML проверяет семантику каждого изменения, включая agents keys:
  multiline-инструкции и посторонние настройки не меняются. Legacy cap alias
  переносится в один canonical key с обратимыми metadata.
- `doctor` добавляет read-only инвентаризацию model/provider/effort/context/tool
  output settings с происхождением; содержимое инструкций и credentials не входит
  в этот отчёт. Effective runtime не выводится из наличия файла.
- Bootstrap и процедуры сокращены; самостоятельная задача допускает прямой путь,
  независимые чтения объединяются, неизменные правила и успешные проверки не
  повторяются без причины. Модели, уровни effort и безопасность сохраняются.
- Уточнён приоритет role TOML над spawn effort и модельных defaults потомков.
  Устранены гонка в cancellation fixture и зависимость legacy fixture от LF/CRLF.
- Дополнительный review закрыл откат dotted config без конечного newline,
  включая старые manifests, и ложное принятие изменённого owned файла,
  совпавшего с новой версией package. Native API требуют явной семантики root cap.

- Установщик добавляет корневой порог автоматического сжатия истории Codex
  `model_auto_compact_token_limit = 500000`, сохраняя явное пользовательское
  значение. Поддержаны повторная установка, безопасный откат и прежние manifests;
  окно модели, provider, reasoning и безопасность не меняются.

## 1.1.0 — 2026-10-31

Первый оформленный [GitHub Release](https://github.com/SUKUNA-AI/agent-harness/releases/tag/v1.1.0)
переносимого общего комплекта для локального Codex.

- Глобальное подключение общих правил к новым чатам разных проектов после
  однократной установки в профиль; ручной вызов harness не нужен.
- Полезное распределение содержательных задач между штатными агентами,
  три роли, проверка пересечений файлов и зависимостей, полные брифы и repair.
- Пять устанавливаемых скиллов, включая создание скиллов, экономию контекста,
  интеграции и координацию; процедуры проверки и файлового checkpoint.
- Адресный установщик с dry-run, сохранением пользовательских настроек,
  резервными копиями и откатом; полный source ZIP для другого устройства.
- Отдельные необязательные plugin/MCP-примеры и обзор open source решений.
  БД, Claude-Mem, импорт чатов и фоновые службы не входят в установку.
- [Инструкция переноса](SETUP_RU.md), [границы автозагрузки](docs/AUTOLOAD_RU.md)
  и [фактически выполненные проверки](https://github.com/SUKUNA-AI/agent-harness/blob/v1.6.0/docs/RELEASE_REVIEW.md).

GitHub CI не стартовал из-за биллинга аккаунта; локальная проверка и hosted CI
остаются разными статусами. Native-проверки выполнялись в Windows; полная
native-квалификация Linux/macOS не заявляется.

## 1.0.2 — исходный снимок, 2026-10-31

[Коммит 6b260578](https://github.com/SUKUNA-AI/agent-harness/commit/6b260578649fadd6ecf4150573810d99bd63cfb6)
`Snapshot reviewed portable harness 1.0.2` — начальный снимок переносимого
репозитория. Его сообщение описывает состояние на момент того коммита.
Позднейшие изменения подняли версию до 1.1.0; старые сообщения Git не
переименовываются. GitHub может показывать старое сообщение рядом с файлами,
которые с тех пор не менялись. Версия source checkout указана в пакете и начале
этого changelog; опубликованные releases определяются своими тегами.

## Unreleased correction candidate

- Durable DAG/invocation/completion/integration recovery и usage coverage v3.
- Physical snapshot v2, anchored IO, JUnit consistency и bounded JSON equals.
- Typed memory/evidence lifecycle, goal CAS, bounded retrievable context и inventory fixes.
- Reversible hook installation, observer diagnostics и explicit state migration.
- Strict format applicability и offline benchmark portfolio accounting.

Это перечень изменений кода, не результаты platform/evaluation qualification.
Оставшиеся gates и ограничения: [Стабилизация](docs/STABILIZATION_RU.md).
