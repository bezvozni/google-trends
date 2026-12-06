# Google Trends: прямые ручные запросы

Учебный сервер удалён по просьбе пользователя 23.11.2026. Для запросов к Google он не нужен.
Удалены сервер, локальная Postman-коллекция и дубли сохранённых ответов.
Первоначальные ответы в recovery и рабочая SQLite не менялись.

## Проверенный прямой запрос

23.11.2026 обычный curl напрямую, без Hub и аккаунта, получил:

- Стартовая страница Trends: HTTP 200.
- Explore для `ugc creator`, `US`, `today 12-m`: HTTP 200, application/json.
- Виджеты: TIMESERIES, GEO_MAP, RELATED_TOPICS, RELATED_QUERIES.

Это единичная проверка доступности Explore; данные widgetdata в ней не запрашивались.
Cookies и исходный Explore с временными tokens остаются только в игнорируемой .runtime.

Из этой папки в PowerShell:

```powershell
New-Item -ItemType Directory -Force .runtime | Out-Null
curl.exe --noproxy "*" --max-time 20 --cookie-jar .runtime/cookies.txt "https://trends.google.com/trends/?geo=US" --output .runtime/warmup.html
curl.exe --noproxy "*" --max-time 20 --get "https://trends.google.com/trends/api/explore" --cookie .runtime/cookies.txt --cookie-jar .runtime/cookies.txt --data-urlencode "hl=en-US" --data-urlencode "tz=0" --data-urlencode "req@explore-request.json" --output .runtime/explore.txt
```

В `explore-request.json` меняйте `comparisonItem[0].keyword` (фраза), `geo` (US, UA, DE или пустая строка для всего мира) и `time` (например, today 12-m или today 3-m).
Полный JSON кодируется в URL-параметр req через --data-urlencode.

## Postman

Импортируйте live.postman_collection.json. Она обращается прямо к Google.
Collection → Variables: phrase, geo, period. Отправляйте по одному:

1. 00 Warmup (cookies).
2. 01 Explore.
3. 02 Related queries или 03 Multiline.

Explore возвращает widgets. TIMESERIES отвечает за multiline; RELATED_QUERIES — за relatedsearches.
Для следующего запроса нужны request и token именно выбранного виджета, а не исходный Explore req.
Скрипты коллекции сохраняют эти поля автоматически. После смены фильтров повторите Explore.
Не экспортируйте действующие cookies/tokens. Postman здесь не найден; проверялся curl.
При 429 или HTML challenge остановитесь. Текущая успешная проверка не гарантирует дальнейшую доступность.

## Разбор JSON

`parse_response.py` читает файл или stdin, удаляет только начальный XSSI-префикс и разбирает JSON.
В relatedsearches `default.rankedList[0].rankedKeyword` — Top (относительный индекс), `[1]` — Rising (рост в процентах).
Breakout обозначает рост свыше 5000%: [Google Help](https://support.google.com/trends/answer/4355000?hl=en).
В multiline `default.timelineData` содержит time (Unix-секунды), value (значения в порядке исходных фраз) и isPartial.
Настоящий recovery/api-live-response.json содержит 53 недели, 52 полных периода; названия фраз в самом ответе не сохранены.
Для исходного файла:

```powershell
python -X utf8 -B <PC>/earnings/google-trends/manual-api/parse_response.py <PC>/earnings/google-trends/recovery/api-live-response.json
```

## Официальные варианты

Веб-Explore нашего сборщика использует внутренние endpoint сайта. Он не является официальной alpha API.
[Официальная API alpha](https://developers.google.com/search/apis/trends) требует отдельного доступа; публичная страница предлагает заявку.
[BigQuery dataset](https://support.google.com/trends/answer/12764470?hl=en) содержит готовые общие Top/Rising, а не related queries к любой фразе.
Оставлены bigquery.sql и bigquery-dry-run.json как невыполненные шаблоны. dryRun=true проверяет/оценивает SQL без получения строк.
Проект и авторизация BigQuery не настроены; billing не включался.

## Контрольная точка

Сервер остановлен с проверкой владельца процесса, локальный порт закрыт. Производственные сборщик, очередь и VPN Hub не менялись.
Исторические проверки удалённого стенда сохранены в коммите d222006. Текущая проверка — verification.json.
Новых локальных серверов для ручных запросов не создавать без явного поручения пользователя.
Удаление сервера и доказательство GET/POST фиксируются отдельным локальным коммитом после освобождения общего индекса.

## Проверка GET и POST, 23.11.2026

Утверждение «в веб-API только GET» опровергнуто реальным запросом.
Для /trends/api/explore проверены одинаковые параметры в URL:
GET вернул HTTP 200 и четыре виджета; POST с Content-Length: 0 тоже вернул HTTP 200 и четыре виджета.
Первый POST без Content-Length получил HTTP 411; это не запрет метода, сервер потребовал длину.

Воспроизводимая команда из этой папки после warmup:

```powershell
curl.exe --noproxy "*" --max-time 20 --get --request POST --header "Content-Length: 0" "https://trends.google.com/trends/api/explore" --cookie .runtime/direct-cookies.txt --data-urlencode "hl=en-US" --data-urlencode "tz=0" --data-urlencode "req@explore-request.json"
```

GET/POST здесь определяет --request; --get помещает параметры --data-urlencode в URL.
POST использует пустое тело, req остаётся в query string. JSON/form в теле этой проверкой не подтверждены.
Для multiline и relatedsearches в сборщике используется GET; поддержка POST для них здесь не проверялась.
Доказательство: http-method-proof.json. Оно не содержит cookies и widget tokens.
Независимое подтверждение формы запроса: [pytrends _tokens](https://github.com/GeneralMills/pytrends/blob/a9984ffdc9b31d853dde2ab614a77ecbf2bf33a1/pytrends/request.py#L183-L191), где method=POST_METHOD и params=self.token_payload.
