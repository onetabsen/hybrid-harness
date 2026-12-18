# Зависимости и уведомления

Для собственного кода Hybrid Harness лицензия владельцем не назначена. Сторонние пакеты устанавливаются как отдельные дистрибутивы. В wheel Hybrid Harness не встраиваются их исходники или бинарные файлы. Сведения ниже получены из метаданных установленных версий и их файлов лицензий. Файлы фиксации версий — `requirements.lock`, `requirements-sandbox.lock` и `requirements-dev.lock`.

| Дистрибутив | Версия | Лицензия | Назначение |
|---|---|---|---|
| annotated-types | 0.8.0 | MIT | сборка и тесты |
| anyio | 4.16.0 | MIT | основная |
| attrs | 26.1.0 | MIT | основная |
| build | 1.3.0 | MIT | сборка и тесты |
| certifi | 2026.11.20 | MPL-2.0 | основная |
| cffi | 2.1.1 | MIT-0 | сборка и тесты |
| click | 8.5.1 | BSD-3-Clause | сборка и тесты |
| colorama | 0.4.6 | BSD-3-Clause | сборка и тесты |
| cryptography | 51.0.1 | Apache-2.0 OR BSD-3-Clause | сборка и тесты |
| h11 | 0.16.0 | MIT | основная |
| httpcore | 1.0.9 | BSD-3-Clause | основная |
| httpx | 0.28.1 | BSD-3-Clause | основная |
| httpx-sse | 0.4.3 | MIT | сборка и тесты |
| idna | 3.22 | BSD-3-Clause | основная |
| iniconfig | 2.3.1 | MIT | сборка и тесты |
| jsonschema | 4.26.0 | MIT | основная |
| jsonschema-specifications | 2025.9.1 | MIT | основная |
| librt | 0.17.0 | MIT | сборка и тесты |
| mcp | 1.30.0 | MIT | сборка и тесты |
| mypy | 1.20.2 | MIT | сборка и тесты |
| mypy-extensions | 1.2.0 | MIT | сборка и тесты |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause | сборка и тесты |
| pathspec | 1.1.1 | MPL-2.0 | сборка и тесты |
| pluggy | 1.7.0 | MIT | сборка и тесты |
| pycparser | 3.12 | BSD-3-Clause | сборка и тесты |
| pydantic | 2.14.4 | MIT | сборка и тесты |
| pydantic-core | 2.50.5 | MIT | сборка и тесты |
| pydantic-settings | 2.16.4 | MIT | сборка и тесты |
| pygments | 2.21.0 | BSD-2-Clause | сборка и тесты |
| pyjwt | 2.15.1 | MIT | сборка и тесты |
| pyproject-hooks | 1.3.3 | MIT | сборка и тесты |
| pytest | 9.2.0 | MIT | сборка и тесты |
| pytest-timeout | 2.4.0 | MIT | сборка и тесты |
| python-dotenv | 1.2.4 | BSD-3-Clause | сборка и тесты |
| python-multipart | 0.0.36 | Apache-2.0 | сборка и тесты |
| pywin32 | 312 | PSF | сборка и тесты |
| referencing | 0.37.0 | MIT | основная |
| rpds-py | 2026.9.1 | MIT | основная |
| ruff | 0.17.8 | MIT | сборка и тесты |
| setuptools | 80.9.0 | MIT | сборка и тесты |
| sse-starlette | 4.0.1 | BSD-3-Clause | сборка и тесты |
| starlette | 1.10.0 | BSD-3-Clause | сборка и тесты |
| typing-extensions | 4.16.0 | PSF-2.0 | основная |
| typing-inspection | 0.4.5 | MIT | сборка и тесты |
| uvicorn | 0.58.0 | BSD-3-Clause | сборка и тесты |
| wasi-python | 0.1.8 | Apache-2.0 | изоляция |
| wasmtime | 51.0.0 | Apache-2.0 WITH LLVM-exception | изоляция |
| wheel | 0.45.1 | MIT | сборка и тесты |

## Состав локальной поставки

- В отдельном каталоге `dist/wheelhouse` лежат неизменённые wheel зависимостей времени исполнения и изоляции для проверенных платформ. Сохраните вместе с ними все `*.dist-info/licenses`, `LICENSE*` и `NOTICE*`. Для просмотра откройте нужный wheel как ZIP. Суммы файлов перечислены в `dist/SHA256SUMS`.
- В [wasi-python](https://pypi.org/project/wasi-python/0.1.8/) собственная лицензия Apache-2.0 сопровождается текстами лицензий компонентов WASI, в том числе CPython. Сверяйте `wasi_python/artifacts/MANIFEST`, `LICENSES/`, `SHA256SUMS` и файл `LICENSE` внутри дистрибутива. Самостоятельно собранный гостевой образ Debian и QEMU в поставку не входят.
- CPython, Git и клиент Codex устанавливаются отдельно. Ни учётные данные, ни лицензии на сервисы этой поставкой не передаются. Перед будущим распространением сторонних бинарных файлов сохраните их уведомления и проверьте применимые условия распространения и предоставления исходных текстов. Для первого приватного выпуска приложите только проверенные файлы собственного модуля и контрольные суммы этих файлов.
