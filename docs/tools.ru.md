# Справочник инструментов

Все инструменты возвращают JSON-словарь. У каждого есть необязательный
`target` (имя из `PODKOP_MCP_TARGETS`; без него — target по умолчанию).
Изменяющие инструменты по умолчанию работают в **dry-run**: возвращают diff,
предпросмотр и предупреждения, ничего не записывая до `apply=true`.

Успешная запись возвращает:

```json
{
  "applied": true,
  "backup_id": "20261029T012345Z-domains-add.uci",
  "changes": [ ... ],
  "service": {"running": 1, "status": "running & enabled"},
  "health": { ... }
}
```

## Актуальность снимка конфига

Чтения отвечают из разобранного снимка UCI, но каждый вызов инструмента
проверяет снимок по роутеру, прежде чем использовать его повторно. Сервер
сравнивает дешёвый отпечаток `/etc/config/<package>`: `md5sum`, затем POSIX
`cksum` и только в крайнем случае размер файла плюс mtime из `ls -l` (`stat`
есть не на всех образах OpenWrt). Поэтому правка, сделанная в обход
MCP-сервера (`uci` по SSH, LuCI, другой процесс), видна уже следующим вызовом:
перезапуск и вызов `podkop_doctor` не нужны. При промахе кэша отпечаток и
данные UCI забираются одним SSH-вызовом.

Внутри одного вызова инструмента отпечаток переиспользуется
`PODKOP_MCP_CONFIG_FINGERPRINT_TTL` секунд (по умолчанию `1`), потому что
`config()` дергают несколько хелперов; `0` — проверять при каждом вызове
`config()`. Новый вызов инструмента проверяет отпечаток заново, поэтому это
окно никогда не скрывает внешнюю правку между двумя чтениями.

Инструменты чтения состояния конфига (`podkop_config_get`,
`podkop_sections_list`, `podkop_section_get`, `podkop_domains_list`,
`podkop_domains_find`, `podkop_domains_suggest`, `podkop_connections_config`)
возвращают:

- `config_revision` — отпечаток, с которого снят ответ (`null`, если отпечаток
  прочитать не удалось);
- `stale` — `true`, когда снимок не удалось подтвердить по файлу роутера:
  отдан кэшированный снимок после сорванного свежего чтения или отпечатка нет
  вовсе. `warning` в этом случае называет файл и ошибку;
- `warning` — причина, если она есть.

Снимок без отпечатка не кэшируется, поэтому следующее чтение снова идёт на
роутер; уже заполненный кэш сохраняется, пока отпечаток не читается, и
отдаётся с `stale`, чтобы временный сбой SSH не превращал чтения в ошибки. При
самом первом чтении снимка ещё нет, поэтому сбой SSH/`ubus` возвращается
ошибкой. `apply=true` и восстановление бэкапа по-прежнему сразу сбрасывают
кэш.

## Система и диагностика

### `podkop_doctor(target=None)`

Проверяет конфигурацию MCP, SSH, определённый бэкенд (Forkop 1.x/2.x или
Podkop), UCI-пакет и число секций. Принудительно перечитывает профиль, поэтому
замечает обновление роутера без перезапуска MCP. Вызывать первым при проблемах.
Не пишет.

### `podkop_status(target=None)`

Статус сервиса, sing-box, Zapret2 (если установлен), версии и сведения об
OpenWrt. Неподдерживаемые подкоманды попадают в `skipped`, а ненулевой код — в
`errors`, а не в usage-дамп. Только чтение.

### `podkop_core_features(target=None)`

`forkop get_core_features`: теги сборки sing-box и доступные возможности
(WireGuard, uTLS, QUIC, OpenVPN, Tailscale, …). Только чтение.

### `podkop_import_check(path, target=None)`

Проверяет конфиг Forkop через `import_config_check` без применения. `path` —
абсолютный путь на роутере без `..`. Только чтение.

### `podkop_installer_status(target=None, offset=0)` / `podkop_installer_log(target=None)`

Статус/лог последнего запуска установщика Forkop. Только чтение.

### `podkop_system_info(target=None)`

Модель, версия OpenWrt/ядра, load average, память, диск, интерфейсы, WAN,
процессы прокси. Только чтение.

### `podkop_health(target=None, full=False, timeout=60)`

Доступные read-only проверки. Forkop 2.0 использует `check_service`,
`check_dns`, `check_traffic` и `check_servers`; Forkop 1.x — старые
`check_sing_box`/nft/FakeIP. Неподдерживаемые проверки попадают в `skipped`;
`ok` относится к выполненным, `complete=true` только если ничего не пропущено.
`full=true` добавляет `global_check`, если он есть (сеть, до минуты).

### `podkop_logs(target=None, source="forkop", lines=80, filter=None)`

Логи Forkop/Podkop, sing-box или системы. Секреты в URL маскируются, ANSI-
последовательности удаляются. `lines` — 1..500.

### `podkop_cli(command, args=None, target=None, parse_json=True, reveal_secrets=False, timeout=45)`

Запускает **read-only** команду из allowlist Forkop/Podkop. Изменяющие
команды (`start`, `stop`, `reload`, `list_update`, `subscription_update`,
component actions, …) запрещены — для них есть отдельные инструменты с
бэкапом и откатом. `show_config raw` заменяется на `masked`, если не указан
`reveal_secrets=true`.

## Конфигурация и бэкапы

### `podkop_config_get(target=None, package=None, reveal_secrets=False, include_raw=False)`

Полный UCI-конфиг как JSON. Анонимные секции показываются как
`@subscription_url[0]` (как в `uci show`), исходные имена `cfg...` — в
`aliases`. Секреты маскируются, если не `reveal_secrets=true`. Ответ содержит
`config_revision`, `stale` и, когда есть причина, `warning` (см. «Актуальность
снимка конфига»). У каждой top-level `section` есть `order` — позиция среди
top-level блоков `config section` (1-based), то есть порядок правил; его видно
из одного ответа (`order_source: "config_file"`,
`evaluation: "first matching section wins"`).

### `podkop_config_export(target=None, mode="masked", reveal_secrets=False)`

UCI-экспорт текстом. `mode="raw"` требует `reveal_secrets=true`.

### `podkop_option_get(path, target=None, reveal_secrets=False)`

Чтение одной опции: `forkop.main.domain`, `forkop.settings.log_level`,
`forkop.@subscription_url[0].url`. Возвращает значение, `is_list`, `exists`.

### `podkop_option_set(path, value, target=None, value_type="auto", apply=False, reason="option-set")`

Запись опции или списка. `value_type="auto"` считает значением список, если
передан list. Пакет — только `forkop`/`podkop`.

### `podkop_option_delete(path, target=None, apply=False, reason="option-delete")`

Удаление опции с бэкапом и reload при `apply=true`.

### `podkop_backup_create(target=None, reason="manual", apply=False)`

Создаёт `/etc/podkop-mcp/backups/<UTC>-<reason>.uci` с sha256. По умолчанию
dry-run.

### `podkop_backup_list(target=None, limit=50)`

Список бэкапов на роутере.

### `podkop_backup_restore(backup_id, target=None, apply=False)`

Восстановление бэкапа, commit и reload. `backup_id` — из `podkop_backup_list`.

## Секции

### `podkop_sections_list(target=None, include_children=False, reveal_secrets=False)`

Обзор: имя, order, label, action, enabled, число доменов/сводка, community
lists, число дочерних элементов. `order` — позиция top-level секции среди
блоков `config section` (1-based), то есть порядок правил; `order_source: "config_file"` и
`evaluation: "first matching section wins"` объясняют, как это читает
sing-box. Содержит `config_revision` и `stale`. `include_children=true`
возвращает подписки, URLTest, ссылки и туннели (URL маскируются).

### `podkop_section_get(section, target=None, reveal_secrets=False, include_children=True)`

Все опции и дочерние элементы секции + нормализованные домены. `order` есть у
top-level секций и равен `null` у дочерних элементов. Содержит
`config_revision` и `stale`.

### `podkop_section_clone(from_section, name, copy_domains=True, copy_children=True, options=None, target=None, apply=False)`

Клонирует секцию в `name` (имя свободно и состоит из `[A-Za-z0-9_]`: дефис
ломает разбор UCI). Копируются опции секции, домены в формате бэкенда
(`destinations` на Forkop 2.x, `domain` на Forkop 1.x, `user_domains` на
Podkop; `copy_domains=false` — без них) и `community_lists`.
При `copy_children=true` копируются дочерние `subscription_url` (URL, список
`header` и опции обновления/агента) и `urltest`. Имена групп URLTest делаются
уникальными (`<старое>-<новая секция>`, затем `<старое>-2`, …) и перечисляются
в `urltest_renamed`. URL подписок и заголовки копируются на роутере и не
возвращаются: в ответе только счётчики `copied`. Новая секция добавляется в
конец файла, порядок существующих секций не меняется. По умолчанию dry-run.

### `podkop_section_create(name, action="connection", options=None, target=None, apply=False)`

Создаёт top-level секцию с минимальными дефолтами бэкенда. Forkop 2.0
принимает `action="connection"` или `"dns"`; старые `zapret2`/`byedpi`
запрещены. Для `action="zapret2"` на Forkop 1.x передайте `nfqws2_opt`, иначе
ядро отклонит конфиг. Секции connection нужен источник подключения —
инструмент предупреждает об этом. Новая секция дописывается в конец
`/etc/config/<pkg>`; чтобы поставить её перед более ранней секцией (например
`main`), используйте `podkop_section_reorder`.

### `podkop_tunnel_create(section, name, kind, label=None, options=None, target=None, apply=False)`

Создаёт `tunnel`-ребёнка Forkop 2.x (`warp`, `wireguard`, `amneziawg`,
`tailscale`, `openvpn-client`, `openconnect`, `json`). Дополнительные опции
(`warp_profile_*`, `detour_section`, …) передаются как есть; секреты в preview
маскируются. По умолчанию dry-run.

### `podkop_child_create(section, child_type, name, label=None, options=None, target=None, apply=False)`

Низкоуровневое создание `urltest`, `fallback_group`, `link`, `interface`,
`json` или `tunnel_peer`. Для подписок и туннелей есть отдельные инструменты.
По умолчанию dry-run.

### `podkop_section_update(section, options, target=None, apply=False)`

Частичное обновление опций секции. Для доменов используйте domain-инструменты:
они сохраняют формат хранения.

### `podkop_section_delete(section, target=None, cascade=True, allow_main=False, apply=False)`

Удаление секции и (при `cascade=true`) её дочерних элементов. Для `main`
нужен `allow_main=true`.

### `podkop_section_enable(section, enabled, target=None, apply=False)`

Включить/выключить секцию, не удаляя её.

### `podkop_section_reorder(name, position=None, before=None, after=None, target=None, apply=False)`

Переставляет top-level секцию в `/etc/config/<pkg>`. Порядок правил равен
порядку блоков `config section`, а sing-box проверяет их сверху вниз по
принципу **первое совпадение выигрывает**: секция после `main` может никогда
не сработать, если `main` перехватывает те же домены.

Укажите ровно один селектор: `position` (итоговая позиция среди top-level
секций, 1-based), `before` или `after` (имя другой top-level секции). Оба или ни одного — `ConfigError`,
как и неизвестное имя, позиция вне диапазона и перестановка относительно самой
себя. Dry-run (по умолчанию) возвращает `old_order`, `new_order`, `changed` и
`uci_export_order` (порядок, перечитанный из переписанного текста) и ничего не
пишет; `changed=false` — порядок уже совпадает, и запись не выполняется даже
при `apply=true`.

`apply=true` создаёт бэкап (`/etc/podkop-mcp/backups`), отказывается работать
при непустом `uci changes <pkg>`, атомарно переписывает файл (`mktemp` рядом с
целевым, права и владелец копируются с оригинала, затем `mv`), перезагружает
сервис и восстанавливает бэкап, если reload или проверка не удались. Меняется
только порядок: каждый блок `config` остаётся байт в байт прежним, а дочерние
блоки (`subscription_url`, `urltest`, `link`, …) переезжают вместе с родителем,
а блоки остальных секций остаются на местах. Анонимные отображаемые имена вида
`@subscription_url[0]` вычисляются по новому порядку файла, поэтому сохранённый
ранее идентификатор может указывать на другой блок; внутренние имена `cfg...`
не меняются.

## Домены

### `podkop_domains_list(section="main", target=None)`

Нормализованные записи, сырое значение, тип хранения (`option_text`,
`option_multiline`, `list`), невалидные строки и сводка по видам. Поле берётся
из фактической секции (`destinations` приоритетнее legacy `domain`), а не из
закешированной схемы. Содержит `config_revision` и `stale`.

### `podkop_domains_add(section, domains, target=None, apply=False, verify=True)`

Добавляет записи, убирает дубли, отклоняет невалидные. Forkop 1.x хранит
`section.domain` одной строкой через пробел; Forkop 2.x — многострочный
`destinations`; Podkop — список `user_domains`. При `apply=true` первый
добавленный домен проверяется через DNS роутера на FakeIP
(`verify=false` отключает).

### `podkop_domains_remove(section, domains, target=None, apply=False)`

Удаляет записи; отсутствующие возвращаются в `not_found`, это не ошибка.

### `podkop_domains_replace(section, domains, target=None, apply=False)`

Заменяет весь набор. Пустой список запрещён — для очистки используйте remove.
Комментарии/пустые строки Forkop 2.x по возможности сохраняются.

### `podkop_domains_find(domain, target=None)`

Где покрыт домен: совпавшие записи секций и вид (`domain`, зона, `full:`,
`keyword:`, `regex:`, IP/CIDR). Выбранные community lists возвращаются как
`possible_lists`, потому что их содержимое серверу неизвестно. Содержит
`config_revision` и `stale`.

### `podkop_domains_suggest(target=None, limit=20, only_direct=True)`

Подсказывает хосты из живых соединений Clash, не покрытые ни одной секцией.
При `only_direct=true` учитываются только соединения, чья цепочка содержит
`direct`. Эвристика: проверяйте перед добавлением. Содержит `config_revision`
и `stale`.

### `podkop_domain_check(domain, target=None, probe_http=True)`

Проверяет домен, резолвит через роутер (`nslookup`), определяет FakeIP,
показывает покрытие секциями и при `probe_http` делает HEAD-запрос
`https://<domain>/` (ошибки curl не выбрасываются). HTTP-проверка приватных,
loopback и link-local адресов запрещена (SSRF-защита).

## Community lists

### `podkop_community_lists_get(section=None, target=None)`

Выбранные списки для одной секции (или всех) и статический каталог известных
имён. `unknown` — выбранные имена вне каталога.

### `podkop_community_lists_update(section, add=None, remove=None, target=None, apply=False)`

Добавляет/удаляет имена в `community_lists` как настоящий UCI-список; сеть не
используется.

## Подключения и прокси

### `podkop_connections_config(target=None, section=None, reveal_secrets=False)`

Подписки, URLTest-группы, ссылки и туннели по секциям. URL и proxy-строки
маскируются, если не `reveal_secrets=true`. Содержит `config_revision` и
`stale`.

### `podkop_subscription_add(section, url=None, copy_from=None, options=None, target=None, apply=False)`

Нужно ровно одно из `url` / `copy_from`; оба или ни одного — ошибка. `url` —
`http(s)://…` или абсолютный путь. Forkop создаёт дочернюю `subscription_url`
(`<section>_sub_N`), Podkop пишет inline-опции `subscription_url`.

`copy_from` копирует существующую подписку на роутере. Порядок разрешения: имя
child-секции (`tiktok_sub_1`), `@subscription_url[N]` (нумерация с 0, как в
`uci show`), индекс среди подписок целевой секции (с 1), `tag`, имя секции
(её единственная подписка; если их несколько — ошибка). URL и список `header`
копируются дословно и по порядку и никогда не возвращаются: в ответе
`copied_from` и `secrets_copied` (`["url", "header"]`), а diff и preview
показывают `url '***'` и `list header '***'`. Опции обновления/агента
копируются по умолчанию и переопределяются через `options`.

### `podkop_subscription_delete(identifier, section=None, target=None, apply=False)`

Удаление по имени child-секции, индексу (с 1), tag или сырому URL.

### `podkop_subscription_update(section=None, target=None, apply=False, wait=True, timeout=180)`

Обновление подписок (запись кеша; нужен `apply=true`). Forkop 1.x использует
`subscription_update` / async-опрос статуса; Forkop 2.x обновляет Clash
`proxy-providers` через Clash API. Без `apply` возвращает структурный
`dry_run` с выбранным режимом. Ограничено `timeout`.

### `podkop_proxies_list(target=None, group=None)`

Группы и узлы Clash: тип, выбранный прокси, последняя задержка. `group`
возвращает состав одной группы.

### `podkop_proxy_select(group, proxy, target=None, apply=False)`

Переключение прокси в runtime (не конфиг). Поддерживается на Forkop 2.x; на
1.x возвращает понятную ошибку.

### `podkop_proxy_test(target=None)`

Read-only `check_proxy` + задержки выбранных групп из истории.

## Мониторинг

### `podkop_monitor_snapshot(target=None, include_connections=True, top=10)`

Сводка одним вызовом: сервис, система, прокси, соединения (top N, count,
totals), выбранные группы и быстрая проверка sing-box. Части падают
независимо и попадают в `check_errors`.

### `podkop_connections_live(target=None, host=None, source_ip=None, chain=None, limit=50)`

Живые соединения с фильтрами. `host`/`chain` — подстрока без регистра;
`source_ip` — точное совпадение или префикс сети. Поля: host, source, chain,
rule, bytes, start.

### `podkop_traffic(target=None, sample_seconds=2.0, top=10)`

Два сэмпла соединений Clash: скорости download/upload (байт/с), дельты по
соединениям и топ потребителей. Блокирует поток на интервал; `sample_seconds`
зажат в 0.5..10.

## Сервис и обновления

### `podkop_service_action(action, target=None, apply=False, wait=True, timeout=45)`

`start`, `stop`, `restart`, `reload`, `enable`, `disable`. По умолчанию
dry-run; `stop` запрещён в read-only.

### `podkop_lists_update(kind="lists", target=None, apply=False, wait=True, timeout=180)`

Обновление встроенных списков, подписок или обоих. Меняет кеш роутера,
поэтому нужен `apply=true`.

## Ошибки

- `ConfigError` — неверный путь, нет секции, невалидное значение.
- `BackendError` — команда не поддерживается бэкендом или reload не удался.
- `SafetyError` — read-only, чужой пакет, неверный id бэкапа.
- `ToolError` — сообщение для MCP; без трассировок и секретов.
