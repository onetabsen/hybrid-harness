# Hybrid Harness 0.1.4rc1

Кандидат в отдельной ветке. Новые пакеты MCP получают число исполнителей из параметра `serve --workers` (по умолчанию 30). Для прежнего предела запусти `serve --workers 5`. Не запускай второй диспетчер с той же базой. Старые записи не изменяются. Внешний планировщик задач и инструкция обновления находятся в [extensions/e30_loop](extensions/e30_loop/README.md). Он подключается отдельно и не активируется установкой wheel.

### Предыдущая стабильная версия

Для установки без сети скачайте [офлайн-комплект 0.1.3 для x64](https://github.com/onetabsen/hybrid-harness/releases/tag/v0.1.3) и сверьте SHA-256 с `SHA256SUMS` релиза. Распакуйте ZIP в новую папку и откройте `README_OFFLINE_RU.md`. Внутри есть зависимости для Windows x64 и Linux x86_64 с glibc. Перед обновлением сохраните [копию данных и прежний пакет](docs/release.md#миграция-и-возврат).

Локальный диспетчер для Git-проектов и Codex. Задачи хранятся в SQLite. Исполнитель предлагает структурированные правки, диспетчер проверяет их в отдельном рабочем дереве Git и передаёт на ревью. Исправление проверяется заново. Итоговый `candidate.patch` можно изучить без изменения рабочей ветки. Сервис запускается в терминале обычного пользователя.

**Первый результат за один запуск.** В учебном магазине пять задач создают правила, шестая собирает сводку. Имитатор намеренно предлагает скидку 6 вместо 5. Независимый тест отклоняет её, выдаёт замечание и принимает исправление. В отчёте будет 6 принятых задач, 7 попыток и 0 HTTP-запросов. Для демонстрации ключ не нужен.

У приложения и исходного [Hybrid Relay](BRIDGE_RU.md) отдельные очереди и настройки. Команды `START_MOCK.cmd` и `START_DEEPSEEK.cmd` относятся к исходному мосту. Действующее разрешение моста не включает платный режим `hybridctl`.

## Windows и PowerShell

Нужны Git в PATH, 64-разрядный Python 3.12 или 3.13 и каталог локальной поставки. Для готовой среды разработки из этого каталога достаточно `.\.venv\Scripts\hybridctl.exe serve`. В командах второго терминала тогда задайте `$ctl = (Resolve-Path .\.venv\Scripts\hybridctl.exe).Path`.

### Установка конкретного wheel без сети

Запустите из папки, содержащей `dist` и файлы зависимостей. Сначала сверьте хеш wheel с хешем, полученным из доверенного отчёта. Команды проверяют все файлы локального манифеста и создают отдельное окружение вне подключаемых проектов. Дистрибутивы зависимостей должны соответствовать версии Python, ОС и архитектуре. Установка в новую папку позволяет сохранить прежнюю версию для отката.

```powershell
$ErrorActionPreference = 'Stop'
$dist = (Resolve-Path .\dist).Path
$wheel = Join-Path $dist 'hybrid_harness-0.1.3-py3-none-any.whl'
Get-FileHash -LiteralPath $wheel -Algorithm SHA256
$verified = @{}
foreach ($line in Get-Content -LiteralPath (Join-Path $dist 'SHA256SUMS')) {
    if ($line -notmatch '^([a-f0-9]{64})  ((?:wheelhouse/)?[a-zA-Z0-9._+-]+\.(?:whl|tar\.gz))$') { throw 'Invalid manifest' }
    $name = $Matches[2]
    $expected = $Matches[1]
    $file = Join-Path $dist $name
    if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $expected) { throw $name }
    $verified[$name] = $true
}
if (!$verified[(Split-Path -Leaf $wheel)]) { throw 'Wheel missing from manifest' }
foreach ($item in Get-ChildItem -LiteralPath (Join-Path $dist 'wheelhouse') -Filter *.whl) {
    if (!$verified['wheelhouse/' + $item.Name]) { throw $item.Name }
}
$envDir = Join-Path $env:LOCALAPPDATA 'HybridTools\0.1.3'
if (Test-Path -LiteralPath $envDir) { throw 'Choose a new venv directory' }
python -m venv $envDir
if ($LASTEXITCODE) { throw 'venv' }
$py = Join-Path $envDir 'Scripts\python.exe'
& $py -I -m pip install --no-index --only-binary=:all: --find-links "$dist\wheelhouse" -r .\requirements-sandbox.lock $wheel
if ($LASTEXITCODE) { throw 'pip install' }
& $py -I -m pip check
if ($LASTEXITCODE) { throw 'pip check' }
$ctl = Join-Path $envDir 'Scripts\hybridctl.exe'
& $ctl doctor --prepare-sandbox
& $ctl serve
```

Для работы только с данными замените `requirements-sandbox.lock` на `requirements.lock` и используйте `doctor` без подготовки WASI. Проверка кода без изоляции даст `BLOCKED`. Для установки с доступом к реестру используйте `& $py -m pip install --only-binary=:all: -r .\requirements-sandbox.lock $wheel`. Инструкции по сборке из исходников и подготовке локальных зависимостей есть в [проверке поставки](docs/release.md).

### Второй терминал

Дождитесь `status=ready` в первом терминале. Данные по умолчанию сохраняются в `%LOCALAPPDATA%\HybridHarness`. Если задаёте `HYBRID_HOME`, используйте один абсолютный путь в обоих терминалах, отдельно от каталогов репозиториев. Имена проектов в примере предназначены для первого запуска. При повторном запуске пропустите `demo init` уже зарегистрированных проектов или укажите новые ID.

```powershell
$ctl = Join-Path $env:LOCALAPPDATA 'HybridTools\0.1.3\Scripts\hybridctl.exe'
$demo = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
& $ctl demo init --project demo-a --root (Join-Path $demo 'Demo A') --scenario shop
& $ctl demo init --project demo-b --root (Join-Path $demo 'Тест Б') --scenario load
$shop = & $ctl demo run --project demo-a --provider mock --workers 5 --wait --timeout 300 | ConvertFrom-Json
$shop | Select-Object run_id, status, counts, mock_calls, mock_peak, http_calls
& $ctl status --run $shop.run_id --json
& $ctl cost --run $shop.run_id
& $ctl report --run $shop.run_id
& $ctl integrate --run $shop.run_id --dry-run
$candidate = & $ctl integrate --run $shop.run_id --apply | ConvertFrom-Json
$candidate | Select-Object path, patch_sha256, merged
$view = & $ctl monitor --project demo-a | ConvertFrom-Json
Invoke-Item -LiteralPath $view.path
& $ctl codex install --project demo-a --dry-run
& $ctl demo run --project demo-b --provider mock --workers 30 --wait --timeout 300
& $ctl demo run --project demo-b --provider mock --workers 5 --wait --timeout 300
& $ctl status --project demo-b --json
```

Оба запуска проекта B используют по 30 задач. Поля `mock_peak` и `barrier` отражают реальный вход в имитатор. Первая проверка требует 30 слотов диспетчера. Для медленных машин увеличьте `--timeout`. Если истекло только ожидание клиента, продолжайте по `run_id`. Вкладка монитора работает с локальным HTML. Для наблюдения в терминале используйте `status --project demo-a --watch`.

Третий независимый пример с ошибкой на верхней границе диапазона требует подготовленного WASI.

```powershell
& $ctl demo init --project demo-python --scenario python --root (Join-Path $demo 'Python')
& $ctl demo run --project demo-python --provider mock --workers 1 --wait --timeout 300
```

## Linux

Выполните из того же каталога поставки. `python3` должен поддерживать `venv`. Для работы без сети здесь предполагаются совместимые Linux wheel в `dist/wheelhouse`. Сверьте хеш wheel с доверенным отчётом и убедитесь, что в каталоге зависимостей только файлы поставки.

```sh
set -eu
( cd dist && sha256sum -c SHA256SUMS )
envdir="$HOME/.local/share/hybrid-tools/0.1.3"
test ! -e "$envdir"
python3 -m venv "$envdir"
"$envdir/bin/python" -I -m pip install --no-index --only-binary=:all: \
  --find-links dist/wheelhouse -r requirements-sandbox.lock dist/hybrid_harness-0.1.3-py3-none-any.whl
"$envdir/bin/python" -I -m pip check
"$envdir/bin/hybridctl" doctor --prepare-sandbox
"$envdir/bin/hybridctl" serve
```

Во втором терминале выполните команды ниже. Состояние по умолчанию находится в `$XDG_STATE_HOME/hybrid-harness` или `$HOME/.local/state/hybrid-harness`. Выбранный каталог должен принадлежать пользователю и иметь права 0700.

```sh
set -eu
ctl="$HOME/.local/share/hybrid-tools/0.1.3/bin/hybridctl"
demo="$(mktemp -d)"
"$ctl" demo init --project demo-a --root "$demo/Demo A" --scenario shop
"$ctl" demo init --project demo-b --root "$demo/Тест Б" --scenario load
"$ctl" demo run --project demo-a --provider mock --workers 5 --wait --timeout 300
"$ctl" status --project demo-a --json
"$ctl" cost --project demo-a
"$ctl" monitor --project demo-a
"$ctl" codex install --project demo-a --dry-run
"$ctl" demo run --project demo-b --provider mock --workers 30 --wait --timeout 300
"$ctl" demo run --project demo-b --provider mock --workers 5 --wait --timeout 300
"$ctl" status --project demo-b --json
```

## Подключить свой Git-проект

В следующем примере `hybridctl` доступен в отдельном окружении. Для Windows можно использовать `& $ctl` вместо `hybridctl`. Откройте корень следующего Git-репозитория с начальным коммитом. Сервис должен работать.

```powershell
hybridctl doctor
hybridctl init --project next-project --root .
hybridctl codex install --project next-project --dry-run
```

Просмотрите `changes`, путь к программе, привязку проекта и изменения `.codex/config.toml`, `.codex/agents`, `AGENTS.md`. При согласии выполните `hybridctl codex install --project next-project --apply`. По умолчанию профиль `compact` добавляет две роли. Для шести ролей укажите `--profile full` в обеих командах. Количество доступных потоков определяет клиент.

Откройте новую локальную сессию Codex в этом проекте. Проверьте `/mcp` и вызовите `capabilities` у `hybrid`. В ответе должен быть именно `next-project`. Сверить данные из терминала можно командой `hybridctl call --project next-project capabilities`. Для ручной настройки в приложении используйте имя `hybrid`, STDIO, полный путь к `hybridctl.exe` либо `hybridctl` и три аргумента `mcp`, `--project`, `next-project`. Если меняли `HYBRID_HOME`, укажите то же значение для сервера. Не передавайте ключ провайдера в MCP. Подробнее в [инструкции по совместимости](docs/compatibility.md).

### Первый запрос в Codex

> Проверь возможности подключённого hybrid для текущего проекта и состояние очереди. Сначала покажи фактических провайдеров, ограничения отправки данных и бюджет. Раздели задачу на независимые участки с владельцами файлов и проверками. Подключи необходимые руководящие роли Codex. Передай разрешённые рутинные задачи в очередь DeepSeek, а при выключенном API используй имитатор только для проверки контура. Не называй имитацию реализацией задачи. Проверь реальные патчи и тесты, верни конкретные замечания, привлеки Astra для рискованных решений и подготовь одного локального кандидата. Покажи, что проверено, какой был пик параллельности, сколько потрачено и что мне осталось принять. Не публикуй изменения.

## Режимы работы и диагностика

- `hybridctl serve` запускает автономный имитатор. Он воспроизводит известные учебные случаи. Для произвольной задачи может потребоваться контекст или реальный исполнитель. Автоматическое положительное mock-ревью относится только к плану `demo run`.
- `hybridctl submit --project demo-a --file examples/discount.json --dry-run` покажет читаемые файлы, размеры и хеш. Уберите `--dry-run` для постановки. Для обычной задачи требуется отдельное решение по хешу. Результаты можно забирать после повторного подключения по `run_id`.
- Для платного провайдера сначала изучите [порядок выдачи согласия и лимитов](docs/operations.md). Он требует отдельного конфигурационного файла владельца вне Git, точных разрешений, срока действия, ставки и ключа только в процессе диспетчера. Параметр `--live-config` включается явно. Автоматически расходы не включаются.
- Скрытые проверки небольших числовых Python-функций устанавливает владелец через `hybridctl profile add`. Выберите `--dry-run` до `--apply`. Профиль связан с проектом и одним путём. Для произвольных сборочных команд разрешения нет. [Профили, CLI и монитор](docs/usage.md) описывают точный формат.

## Остановка и восстановление

`hybridctl stop` завершает текущий диспетчер. Для продолжения запустите `hybridctl serve` с тем же каталогом данных и вызовите `hybridctl status --run RUN_ID`. Сохранённый ответ повторно проверяется локально. При `usage_unknown` сначала сверьте расход у провайдера. Подробности приведены в [эксплуатации](docs/operations.md).

Чтобы отключить проект, при ещё работающем диспетчере выполните `hybridctl codex uninstall --project next-project --dry-run`. После просмотра примените `hybridctl codex uninstall --project next-project --apply`. Нестандартные изменения в управляемых блоках требуют ручного разбора. Перезапустите сессию Codex и убедитесь, что привязка исчезла. Удаление подключения сохраняет историю, данные проекта и установленный пакет. После отключения всех проектов можно остановить диспетчер и убрать пакет из его отдельного venv командой `python -m pip uninstall hybrid-harness`, выбрав интерпретатор именно этого окружения. Сначала сохраните закрытую резервную копию.

## Материалы

[Архитектура и границы доверия](docs/architecture.md) · [Инструкции владельца](docs/operations.md) · [Версии, сборка и откат](docs/release.md) · [Матрица проверок](docs/test-matrix.md) · [Проверка LIVE](docs/live-check.md) · [Безопасность](SECURITY.md) · [Зависимости и лицензии](THIRD_PARTY.md) · [Изменения](CHANGELOG.md)
