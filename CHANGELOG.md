# Changelog

Формат — [Keep a Changelog](https://keepachangelog.com/), версии — SemVer.

## [Unreleased]

## [0.3.2] - 2026-12-08

### Fixed

- Удалён фоновый reader `stdin` на Windows, добавленный в 0.3.1: он перехватывал
  MCP `initialize`, из-за чего сервер не отвечал клиенту и задерживал запуск DSH.
  Завершение по EOF снова обрабатывается штатным stdio-транспортом; добавлен
  интеграционный тест `initialize → tools/list → EOF → выход процесса`.

## [0.3.1] - 2026-12-04

### Fixed

- Добавлено корректное завершение MCP-сервера: на Windows закрытие stdin
  инициирует `lifespan` cleanup перед завершением процесса, на Unix/Linux
  обрабатываются `SIGTERM` и `SIGINT`. Это предотвращает накопление
  orphaned `podkop-mcp` процессов при закрытии DSH-сессии.

## [0.3.0] - 2026-11-11

### Added

- Кэш конфига валидируется дешёвым отпечатком `/etc/config/<package>`
  (`md5sum`, затем POSIX `cksum`, в крайнем случае размер и mtime): при промахе
  кэша отпечаток и данные UCI читаются одним SSH-вызовом. Внутри одного вызова
  инструмента отпечаток переиспользуется
  `PODKOP_MCP_CONFIG_FINGERPRINT_TTL` секунд (по умолчанию 1), каждый новый
  вызов проверяет его заново.
- `config_revision`, `stale` и `warning` в ответах `podkop_config_get`,
  `podkop_sections_list`, `podkop_section_get`, `podkop_domains_list`,
  `podkop_domains_find`, `podkop_domains_suggest`, `podkop_connections_config`.
- `docs/troubleshooting.md`: раздел «чтения показывают старый снимок».
- `podkop_section_reorder`: явная перестановка top-level секций в
  `/etc/config/<pkg>` (`position`/`before`/`after`, dry-run, бэкап, атомарная
  перезапись и откат при неудачном reload). sing-box матчит правила по первому
  совпадению, поэтому порядок секций определяет, какая из них сработает.
- Порядок правил в ответах: `order` у top-level секций в
  `podkop_sections_list`, `podkop_section_get` и `podkop_config_get`, а также
  `order_source: "config_file"` и `evaluation: "first matching section wins"`.
- `podkop_subscription_add(copy_from=…)` копирует существующую подписку на
  роутере: URL и список `header` переносятся дословно и по порядку, но не
  возвращаются в ответе, diff или preview. `copy_from` разрешается по имени
  child-секции, `@subscription_url[N]`, индексу, tag или имени секции.
- `podkop_section_clone(…)` клонирует секцию с опциями, доменами в формате
  бэкенда, `community_lists`, подписками и `urltest`; имена групп URLTest
  делаются уникальными и перечисляются в ответе.
- `PlanBuilder.mask_fully(…)` — полное маскирование выбранных опций в diff и
  preview; используется серверным копированием секретов.

### Fixed

- Read-инструменты больше не отдают молча устаревший снимок конфига после
  правки в обход MCP (`uci` по SSH, LuCI, другой процесс): изменившийся
  отпечаток файла вызывает перечитывание. `config_version` — версия
  бэкенда/схемы, поэтому TTL-ревалидация профиля такие правки не замечала.
- Если отпечаток снять или конфиг перечитать не удалось, ответ помечается
  `stale: true` с `warning`, где указаны файл и ошибка; при недоступном
  отпечатке кэш отключается. Молчаливый старый снимок и исключение больше не
  используются.
- `podkop_domain_check` распознаёт IPv6 FakeIP из `2001:2::/112`: Forkop master
  после 2.0.0 вынес FakeIP из `fc00::/7`, потому что Chromium считает эту сеть
  локальной и не пускает на неё страницу. Прежние `198.18.0.0/15` и `fc00::/18`
  по-прежнему распознаются.

## [0.2.2] - 2026-11-01

### Fixed

- Шаблон-детектор вложенных квантификаторов больше не содержит неоднозначной
  альтернативы: `[^()]` включал обратную косую черту наравне с `\\.`, из-за чего
  сам детектор мог отрабатывать экспоненциально на шаблоне из экранированных
  символов (CodeQL `py/redos`).

## [0.2.1] - 2026-11-01

### Fixed

- Проверка доменного имени переписана без регулярного выражения с вложенным
  квантификатором: линейный проход по меткам вместо одного шаблона
  (CodeQL `py/redos`). Поведение валидации не изменилось.

## [0.2.0] - 2026-11-01

Первый публичный выпуск: репозиторий подготовлен к открытию, поведение
инструментов не менялось.

### Added

- CLI: `podkop-mcp --help` и `podkop-mcp --version`; без аргументов
  запускается stdio-сервер, как раньше.
- Полный справочник переменных `PODKOP_MCP_*` в README (все 23) и пример
  мультироутерной конфигурации.
- `.gitleaks.toml` и workflow `gitleaks` в CI, Dependabot для `pip` и
  `github-actions`.
- Community-файлы: `CODE_OF_CONDUCT.md`, шаблоны bug report и feature request,
  `pull_request_template.md`, `config.yml`.
- `mcp.json.posix.example` и POSIX-путь в troubleshooting.
- `server.json` для MCP Registry и релизный workflow.

### Changed

- README для публичной аудитории: бейджи, маркер `mcp-name`, оговорка
  «not affiliated», абсолютные ссылки на docs.
- CONTRIBUTING и SECURITY двуязычные: английские версии основные, русские —
  `*.ru.md`.
- Метаданные пакета: SPDX `license = "MIT"`, `[project.urls]`, версия из
  `__init__.py`, явный include для sdist.
- CHANGELOG разложен по выпускам 0.1.0 и 0.1.1.
- CI: `permissions`, `concurrency`, таймауты, job `build` с `twine check`.

### Fixed

- MCP-сервер сообщает версию пакета, а не захардкоженную `0.1.0`.
- Примеры конфигурации используют `PODKOP_MCP_TARGET_NAME` вместо
  несуществующей `PODKOP_MCP_DEFAULT_TARGET`.

### Security

- Фикстуры и live-тест обезличены: домашняя подсеть заменена на RFC 5737,
  модель роутера убрана из документации и тестов.
- Вся история проверена gitleaks — реальных секретов нет.

## [0.1.1] - 2026-10-30

### Added
- Forkop 2.0: `podkop_tunnel_create`, `podkop_child_create` для tunnel/
  urltest/fallback_group/link/interface/json; read-only `podkop_core_features`,
  `podkop_import_check`, `podkop_installer_status`, `podkop_installer_log`.
- `PODKOP_MCP_PROFILE_TTL` (по умолчанию 30 с): профиль бэкенда перепроверяется
  по `config_version` и пересобирается после обновления роутера.

### Fixed
- Профиль бэкенда больше не залипает на старой схеме после обновления
  Forkop 1.x → 2.x: TTL-проверка `config_version`, принудительный rescan в
  `podkop_doctor`, сброс кеша конфига.
- Поле доменов определяется по фактическому конфигу: `destinations` приоритетнее
  legacy `domain`; запись в отсутствующее поле для Forkop 2.0 запрещена.
- `podkop_health` для Forkop 2.0 агрегирует `check_service/check_dns/check_traffic/
  check_servers`, возвращает `skipped`/`complete`; старый Forkop 1.x сохранён.
- `podkop_status` больше не отдаёт usage-дамп как данные: ненулевой CLI-код
  попадает в `errors`, неподдерживаемые команды — в `skipped`.
- `podkop_subscription_update` без `apply` возвращает структурный dry-run.
- `podkop_section_create` для Forkop 2.0 разрешает только `connection`/`dns` и
  отклоняет legacy `zapret2`/`byedpi`.
- Исправлены регрессии из постмортема 30.10.2026 (кеш схемы, пустой domain-list,
  потеря health-проверок, ошибки CLI в `text`).

## [0.1.0] - 2026-10-29

### Added
- MCP-сервер `podkop-mcp` для Podkop и Forkop на OpenWrt по SSH.
- Чтение/запись UCI через `ubus`/`uci` с сохранением типа опций.
- Семантические операции с доменами для Forkop 1.x, Forkop 2.x и Podkop.
- Управление секциями, community lists, подписками.
- Мониторинг: статус, здоровье, логи, соединения, трафик, прокси.
- Dry-run по умолчанию, бэкапы и автоматический откат при ошибке reload.
- Маскирование секретов, read-only режим, allowlist CLI.
- Тесты на фикстурах и live read-only проверки.
- OpenWrt в Docker: реальный userland `openwrt/rootfs`, `ubus`/`rpcd`/`dropbear`,
  SSH и UCI; тесты `docker` (chroot/exec) и `docker_ssh` (SSH + apply).

### Security
- Закрыта shell-инъекция через параметр `package` в `podkop_config_get`:
  разрешён только текущий backend-пакет, путь в `uci export`/`uci commit`
  экранируется.
- `podkop_cli` парсит JSON из уже замаскированного текста — поле `json`
  больше не обходит redaction.
- Read-only блокирует runtime-переключение прокси и закрытие соединений.
- Маскирование proxy-ссылок по значению, UUID и `token=`/`uuid=` в логах;
  ключи секретов сравниваются без учёта регистра.
- `podkop_backup_list` больше не создаёт каталог на роутере в read-only.
- HTTP-probe домена не ходит на приватные/loopback/link-local адреса (SSRF);
  regex-правила ограничены по длине и вложенным квантификаторам.
- Примеры MCP используют `PODKOP_MCP_HOST_KEY_POLICY=reject` (TOFU только
  осознанно).
- Пустые `add_list`/`del_list` не создают «холостой» commit+reload.

### Fixed
- Forkop 2.0: subscription child получает обязательный `tag`, иначе core
  отказывается запускаться («subscription has no name»).
- Forkop 2.0: Clash API возвращает `{status, body}` с JSON-строкой — тело
  разворачивается; `podkop_proxies_list` и мониторинг снова работают.
- Forkop 2.0: обновление подписок через Clash `proxy-providers`, списков —
  через `rule-providers`, если CLI-команд обновления нет.
- `apply=true` при изначально остановленном сервисе коммитит конфиг и
  возвращает предупреждение вместо ложного отката; запуск — отдельным
  `podkop_service_action`.
- SSH-скрипты передаются в `stdin`, значения экранируются `shlex`; `base64`
  на роутере больше не требуется.
- Проверено end-to-end на реальном Forkop 2.0 в Docker: подписка (50 прокси),
  FakeIP, domain apply, backup/restore, другой egress IP через прокси.
- Проверено на реальном Podkop 0.7.24 в Docker: detect/config/domains/service,
  VLESS proxy_string, FakeIP; исправлен обязательный `user_domain_list_type=dynamic`.
- Отдельно проверен один VLESS WS/TLS URL из подписки: установлен как локальная
  подписка Forkop 2.0, core поднялся, egress IP через прокси отличался от прямого.
