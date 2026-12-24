# Forest Fair: независимый OK REST Publisher

Модуль не заменяет `ok_api.py` / `ok_bot.py` (Graph API). По умолчанию выключен. Telegram, VK, сайт, авторизация и корзина не зависят от его настроек.

## Переменные окружения

См. `.env.ok-publisher.example`. Реальные ключи передаёт владелец через защищённое окружение процесса, не через аргументы CLI, не через Git. Приложение использует API-ключ, access_token и приложение-секрет для REST-подписи. Не путать с существующим Graph bot token. Не выводить окружение процесса в журнал. Права на каталог состояния и предварительных просмотров ограничить владельцем службы.

## Блог

Существующий `auto_blog_scheduler` вызывает OK после TG и VK. Ручной `/blog` может вызвать OK только для сохранённого ADMIN_CHAT_ID. Режимы:
- `off`: отсутствие запросов и новых файлов.
- `dry-run`: локальные JSON-превью допустимого чайного материала с именем post-<SHA256>.json.
- `live`: на ручном вызове отправляет не более одного ранее одобренного превью. В `OK_PUBLISHER_APPROVED_POSTS` передаются хеши (через запятую) после просмотра целевой группы, точного текста, ссылки и картинки. Версия 2 хеша включает ID группы и домен формата; старые превью/хеши v1 не принимаются и не конвертируются. Список старых хешей очищается владельцем только при будущей настройке; получить новое превью с правильным OK_PUBLISHER_GROUP_ID и заново одобрить. Сгенерированный произвольный текст не уходит сам по себе. Только чайный контент, один безопасный ссылка-блок на чайный раздел; смешанный магазинный footer и промокод не экспортируются. Хеш меняется при изменении изображения. Повтор текста с другой обложкой блокируется отдельным ключом идемпотентности.

### Плановые статьи: новая интеграция (включать только после аудита)

Плановый цикл перед генерацией резервирует слот в отдельной SQLite BLOG_SCHEDULE_DB. Следующий слот хранится на диске (12:00 Asia/Tomsk, каждые 3 дня); просроченные слоты не догоняются. При первом запуске после развертывания передать BLOG_SCHEDULE_FIRST_RUN с точной датой из журнала работающего планировщика; при существующей строке schedule параметр игнорируется. Ручной /blog и публикации TG/VK используют прежние функции. Для плановой статьи TG, VK и OK выполняются независимо, одна генерация, один индекс обложки. Слот и отправки с неопределенным исходом повторно не запускаются; проверять внешний результат вручную. Не удалять ledger для повторной отправки. Отдельное резервирование текста ограничивает точные дубли TG/VK между слотами. Перед первой отправкой сохраняется исходная статья, адаптации TG/VK, индекс и контрольная сумма изображения, целевые площадки и режим OK. При перезапуске возобновляется только последний незавершенный цикл до следующего планового слота, только для площадок без записи о резервировании. Done/pending не повторяются. Если процесс остановился до фиксации плана, повторная генерация блокируется; изменение целей, изображения или режима OK блокирует соответствующую невыполненную отправку.

OK_PUBLISHER_MODE=off по умолчанию. dry-run сохраняет JSON и автономный HTML текущей статьи без HTTP/секретов. Без OK_PUBLISHER_AUTO_BLOG=1 плановый live отправляет лишь текущий материал с явно согласованным v2 хешем, не отправляет ранее одобренные посты из очереди. OK_PUBLISHER_AUTO_BLOG=1 в сочетании с live является отдельным разрешением на автоматическую отправку допустимых чайных статей. Нечайный, медицинский, рекламный и неоднозначный материал пропускается; фильтр консервативный, не гарантия соблюдения всех правил. Ссылка только на чайный каталог, фото из доступного чайного ассортимента. Если нет доступных чаев, OK пропускается. Не менять существующие товары, приветственные и обзорные посты. Первоначально dry-run изучить несколько циклов, затем отдельно согласовать live. Не включать автоматический режим до аудита.

Для независимого OK-only предпросмотра (без TG/VK): `python -B ok_publisher.py --preview-file article.txt [--photo allowed.jpg]`. После отдельного согласования точного превью и хеша: `python -B ok_publisher.py --send-approved APPROVED_POST_HASH` (требуется live и хеш в OK_PUBLISHER_APPROVED_POSTS).

В случае неясного исхода записи (таймаут, разрыв, нераспознанный ответ) ключ остаётся pending. Не повторять автоматически. Сначала проверить результат в группе, затем отдельно согласовать сверку состояния SQLite. Ни raw response, ни токены фото/сессии не сохраняются.

## Каталог

```powershell
python -B ok_market.py --root .
# Следующий этап, только с переданными переменными окружения:
python -B ok_market.py --root . --online
# Только после отдельного разрешения на реальный этап и просмотра точного плана:
# OK_PUBLISHER_MODE=live; python -B ok_market.py --root . --apply APPROVED_PLAN_HASH
```

Первая команда не обращается к API, не открывает БД, не меняет ничего. Реальная read-only проверка 23.12.2026 подтвердила формат SHORT_PRODUCT.1: для пустой выборки сервер вернул ровно {"inconsistent": false} без has_more/short_products. Принимается только этот точный ответ на первой странице без etag/anchor и с явным флагом; для PRODUCTS требуется нулевой размер всех каталогов, для getByCatalog - нулевой size соответствующего каталога. Положительный size, неопределённые/неполные/повторные страницы блокируют запись. Предварительный план online выполняет только market.getCatalogsByGroup, market.getProducts, market.getByCatalog, market.getByIds и сверяет каталоги, идентификаторы, ссылки, статусы. Для первого одного товара используйте повторяемый аргумент `--sku <SKU>` и при preview, и при apply; фильтр включён в хеш. Применение плана v3 повторяет проверку под локальной эксклюзивной блокировкой и сверяет хеш. Перед market.add после фото повторно перечитывается инвентарь и сверяется создание; перед market.edit/setStatus проверяются цена, точный текст/название, статус, группа, URL, валюта, срок и доступные идентификаторы/число фото. В edit_then_reopen после edit проверяется уже согласованное новое содержание. Если данные изменились, требуется новое превью. Только безопасно разрешённые SKU, точная сопоставляемая ссылка на товар, цена/наличие из order_catalog.json, заголовок/описание/фото из существующего Product JSON-LD и lead в HTML. Для доступа к HTML и фотографиям укажите актуальную рабочую копию витрины, не произвольный путь или устаревшие файлы.

Сопоставление по точному имени подтверждено реальным API: Китайские чаи (ID 159274639854355, 5 SKU), Грибы и мицелий (ID 159274640247571, 2 обычных пищевых SKU), Таёжные сборы (ID 159274640575251, отложено до проверки состава/допустимости). На момент проверки все размеры и выборки равны нулю; это снимок, не постоянное состояние. Online dry-run успешно сформирован, не одобрен для записи. Детали непустых карточек и getByIds не проверялись из-за отсутствия товаров. Не экспортируются спорные/ограниченные позиции и неизвестные SKU. Фотографии загружаются только при изменениях, без отдельного photosV2.commit. Наличие false: закрывается только управляемая ACTIVE карточка. При восстановлении открывается лишь CLOSED с подтверждённой локальной записью о закрытии синхронизатором. SOLD, ручной CLOSED, AUTO_CLOSED, OUT_OF_STOCK и неожиданная смена статуса блокируются до решения владельца. Перед edit/setStatus повторно проверяется существенное содержание карточки, а не только ID, группа, URL и статус; API не документирует атомарное compare-and-set, поэтому мгновенная параллельная ручная смена между чтением и записью остаётся внешним риском. Никаких market.delete и удаления каталогов. Срок 30 дней запрашивается при add/edit. `estimated_expires_at` - только локальный расчёт, `server_based_estimated_expires_at` - только расчёт из server publication_date_ms и product_lifetime. `server_confirmed_expires_at` остаётся null. `status_ttl_raw` выводится отдельно в timing_observations без допущений об единицах/смысле; он не меняет хеш плана как потенциально динамический показатель. setStatus не сдвигает локальную дату автоматически. Фактическое продление и семантику поля необходимо подтвердить отдельно.

Не потерять ledger! В нём отдельная SQLite-база WAL (операции, соответствие SKU/remote ID; секретов нет). Состояние pending (в том числе из старой схемы) или sync-lock после аварии требует ручной сверки. Если конфликт или сбой произошёл до отправки market.add/edit/setStatus, текущая резервация становится cancelled без увеличения ревизии; после нового сверенного плана её можно безопасно зарезервировать снова. Уже отправленный запрос записи или частично выполненный edit_then_reopen оставляет pending при неопределённом исходе. Фото-токены, выделенные до отмены, не являются карточкой и не сохраняются; удаление фото не производится. Версия SKU увеличивается атомарно вместе с подтверждением записи; ключ операции включает группу, SKU, версию и хеш строки. Повтор старого плана не допускается, новое законное изменение возможно даже в ту же секунду. Миграция отдельного ledger добавляет revision и closed_by_sync по умолчанию 0: историческое закрытие не считается нашим. Никаких изменений ledger при read-only preview. Отсутствие карты ID не основание создать дубль; проверка уникальности URL выполняется до scope, удалённый ID одного SKU не присваивается другому даже после удаления SKU из источника. Незнакомые удалённые позиции не изменяются. При рассинхронизации снимка/формата API или отсутствии каталога безопасная остановка.

## Источники
- https://apiok.ru/dev/methods/
- https://apiok.ru/dev/methods/rest/mediatopic/mediatopic.post
- https://apiok.ru/dev/examples/photo_upload
- https://apiok.ru/dev/methods/rest/market/
- https://apiok.ru/dev/methods/rest/market/market.setStatus
- https://apiok.ru/dev/methods/rest/market/market.getByIds
- https://apiok.ru/dev/types/mediatopic.MediaTopicBean
- https://apiok.ru/dev/types/mediatopic.MediaTopicBeanFields
- https://apiok.ru/dev/types/mediatopic.MediaBean
- https://apiok.ru/dev/errors
- https://ok.ru/help/zapreshchennye-tovary-i-uslugi
- https://ok.ru/help/razdel-tovary-v-gruppah

Проверка локальных моков не означает подтверждение фактических write-операций платформы. Перед включением требуется сверить обновлённый патч и отдельно согласовать canary. Read-only preflight выполнен для пустой группы; непустые карточки, срок и реальные write-операции не подтверждены. По умолчанию OK REST Publisher off.

## Первый товар: отдельный локальный canary (gaba_tea)

`ok_first_card.py` - локальный операторский инструмент, не включён в VPS deploy. Режим `python -B ok_first_card.py --prepare` полностью offline: сверяет актуальные order_catalog.json и Product JSON-LD, фото и факты описания, подготавливает самодостаточный GABA_RUBY_PREVIEW.html и GABA_RUBY_APPROVAL.json в родительской папке. Описание ГАБА Рубиновой используется и обычным market sync (только для канонического URL), чтобы после согласованного создания не заменять его коротким lead. При изменении фактов источника требуется новая редактура.

В preview JSON нет секретов. Публикация пока запрещена. Только после отдельного явного разрешения владельца на конкретный хеш допустимо запустить локальное окно `pythonw -B ok_first_card.py --publish-approved <SHA256>`. Оно требует существующие публичный ключ Publisher, access_token и секретный ключ приложения, маскирует ввод, поддерживает Ctrl+V и отдельные кнопки, затем требует явного клика подтверждения. Не использовать этот режим для просмотра.

Инструмент допускает только SKU gaba_tea, группу 70000062509587, каталог 159274639854355 и действие create. Хеш привязан к группе, каталогу, SKU, цене, весу, названию, тексту, ссылке, SHA256 фото и исходным данным. Используется актуальный market v3 plan со scope одного SKU и проверкой хеша перед применением, после фото происходит повторная проверка API; ещё один независимый guard не разрешает edit/setStatus/delete/posts, другое фото, другой payload или повторную отправку market.add. После подтверждённого add сверяется реальная карточка и принадлежность каталогу через API чтения. Если запись подтверждена, но чтение не удалось, результат обозначается отдельно, автоматического повтора нет. При неоднозначной записи остаётся pending. Фото может быть перекодировано ОК; проверяется SHA256 фактически отправленных исходных байт и количество фото в карточке, но не пиксельное совпадение серверной копии. Атомарный compare-and-set внешним API не гарантирован.

### Ruby copy v2 and dynamic packs
- The approved copy uses plain text, Unicode emoji and line breaks (no Markdown/HTML in the API text block). Actual OK rendering remains unverified until separately approved publication.
- Available weights are read from the matching gaba_tea product presets in BOTH index.htm and index.html; disagreement fails closed. Prices are derived from order_catalog.json basePrice/baseGrams using the same cart.round_ratio pricing function. No duplicate pack amounts in production code. The general sync and single-card manifest use the same rendered description; source changes require a fresh approval hash.

## Local vault (Windows only; no publication authorization)
Publication is paused by the owner. Saving credentials does not permit any write.
Local manager: parent directory ok_secret_manager.py, opened with pythonw.exe.
CurrentUser DPAPI, not LocalMachine. Profile ForestFair/OK/OK_Publisher:
%LOCALAPPDATA%/ForestFair/Secrets/ForestFair/OK/OK_Publisher.dpapi.
The directory and file DACL is protected and checked, allowing only the process
user SID and LocalSystem. The envelope contains ciphertext only; DPAPI
additional entropy binds the project/application/profile identity. Atomic
replacement and a profile lock are used. Corrupt or mispermissioned profiles
fail closed; no automatic overwrite. Only explicit confirmation deletes the
local profile; it does not revoke the OK token.

The manager accepts initial masked input, Ctrl+V, and only changed nonempty
fields on update; existing values are never prefilled or revealed. It checks
permissions read-only and indicates the affected field for known API failures.
Use the local tools normally: ok_permission_check.py --stored and
ok_market_read_check.py --stored read the profile in the local process.
ok_market.py --online and bot Publisher can lazily load the Windows profile
when no explicit credential environment is provided. Partial env is never
merged with saved values. Windows OK_PUBLISHER_USE_LOCAL_VAULT=0 opts out.
Linux/VPS still uses only the existing environment values; the local vault
does not transfer between platforms/accounts and is not deployed.

The publication GUI now retrieves the saved profile only after clicking the
separately approved single-card confirmation. This mechanism does not resume
the paused publication. OP tokens and keys never appear in the report, args,
terminal, Git, plain files, or RDC input. As with all CurrentUser DPAPI, code
running as the same Windows account can decrypt; OS paging and Python memory
cannot be guaranteed wiped. Keep the existing KeePass backup.


### Ручной тест ОК: /blogok

Команда доступна только сохранённому администратору в личном чате бота. /blogok показывает фиксированную нейтральную контрольную статью и реальную очередную обложку из vkpict без сдвига общего индекса; /blogok <текст> создаёт иной чайный предпросмотр. /blogok publish <хеш> отправляет исключительно этот проверенный текст, группу, ссылку и фото, если OK_PUBLISHER_MANUAL_BLOG=1. По умолчанию флаг 0; OK_PUBLISHER_MODE остаётся dry-run, OK_PUBLISHER_AUTO_BLOG=0. Повтор и неопределённый результат блокируются общим журналом Publisher. Команда не генерирует новую статью, не затрагивает VK/Telegram/планировщик, не дренирует старые согласования.

Плановый предпросмотр использует исходную обложку в vkpict, без подстановки фотографий товаров. Для автоматической отправки непроверенной визуально обложки требуется отдельное решение; текущий автоматический режим остаётся выключенным.
