# Как работает система «АЗС Бонус»

Документ описывает текущую реализацию проекта: основные части системы, путь запроса и ключевые бизнес-процессы. Диаграммы написаны на Mermaid; их можно просматривать в Markdown Preview редактора, поддерживающего Mermaid.

## 1. Система целиком

```mermaid
flowchart LR
    subgraph Users["Пользователи"]
        Cashier["Кассир"]
        Client["Клиент"]
        Admin["Администратор"]
    end

    subgraph Clients["Клиентские приложения"]
        CashUI["Кассовый веб-интерфейс"]
        MobileUI["Мобильный веб-интерфейс / PWA"]
        TWA["Android-приложение (Trusted Web Activity)"]
        AdminUI["Админка и отчёты"]
    end

    subgraph Runtime["Серверная часть"]
        Caddy["Caddy — HTTPS (опционально)"]
        FastAPI["FastAPI\nHTML-страницы + JSON API"]
        Services["Сервисы бизнес-логики\nбонусы, авторизация, SMS, QR"]
        Worker["Celery worker"]
        Beat["Celery beat"]
        Fallback["Встроенная задача истечения бонусов\nрезервный запуск раз в час"]
    end

    subgraph Storage["Хранилища и внешние сервисы"]
        PostgreSQL[("PostgreSQL\nклиенты, чеки, правила, журналы")]
        Redis[("Redis\nочередь Celery и временные коды")]
        SMS["SMS-провайдер\nесли настроен"]
    end

    Cashier --> CashUI
    Client --> MobileUI
    Client --> TWA
    Admin --> AdminUI
    CashUI --> Caddy
    MobileUI --> Caddy
    TWA --> Caddy
    AdminUI --> Caddy
    Caddy --> FastAPI
    CashUI -. без HTTPS-режима .-> FastAPI
    MobileUI -. без HTTPS-режима .-> FastAPI
    AdminUI -. без HTTPS-режима .-> FastAPI
    FastAPI --> Services
    Services --> PostgreSQL
    Services --> Redis
    Services --> SMS
    Beat --> Redis
    Redis --> Worker
    Worker --> Services
    Worker --> PostgreSQL
    FastAPI --> Fallback
    Fallback --> PostgreSQL
```

Кассовый интерфейс, мобильные страницы/PWA и админка обслуживаются одним приложением FastAPI. Android TWA открывает веб-приложение; отдельная реализация бизнес-логики внутри Android-клиента не используется. Caddy добавляется HTTPS-конфигурацией `docker-compose.https.yml`; в обычной конфигурации приложение доступно на порту `8000`.

## 2. Запуск и запросы

```mermaid
flowchart TD
    Start["docker compose up"] --> DB["PostgreSQL"]
    Start --> Cache["Redis"]
    Start --> Migration["Сервис migrate\nalembic upgrade head"]
    DB --> Migration
    Migration --> API["Сервис app\nFastAPI / Uvicorn"]
    DB --> API
    Cache --> API
    API --> Pages["HTML-шаблоны и статические файлы"]
    API --> Endpoints["API-маршруты"]
    Endpoints --> Auth["Проверка сессии, смены или JWT"]
    Auth --> Logic["Сервис бизнес-логики"]
    Logic --> DB
```

1. PostgreSQL и Redis запускаются как отдельные контейнеры.
2. Контейнер `migrate` применяет миграции Alembic к PostgreSQL.
3. После успешной миграции запускается приложение FastAPI.
4. FastAPI отдаёт HTML-страницы и статические файлы, а также обслуживает API.
5. Запросы с изменением данных передают работу сервисам приложения; данные сохраняются в PostgreSQL.
6. При включённом HTTPS перед FastAPI работает Caddy.

## 3. Начисление бонусов на кассе

```mermaid
sequenceDiagram
    actor Cashier as Кассир
    participant UI as Кассовый интерфейс
    participant API as FastAPI /api/cash
    participant Auth as Проверка кассира и открытой смены
    participant Tx as Сервис transactions/accrual
    participant DB as PostgreSQL

    Cashier->>UI: Указывает телефон и данные чека
    UI->>API: POST /api/cash/accrue
    API->>Auth: Проверить кассира и открытую смену
    Auth-->>API: Контекст кассира
    API->>Tx: Начислить бонусы
    Tx->>DB: Проверить check_id и найти/создать клиента
    Tx->>DB: Получить подходящее правило и активную акцию
    Tx->>Tx: Рассчитать бонусы
    Tx->>DB: Записать транзакцию, новый баланс,\nсрок сгорания и уровень клиента
    API->>DB: Записать действие кассира и подтвердить изменения
    API-->>UI: Номер транзакции и сумма бонусов
```

Для начисления используется полная сумма чека при проверке минимальной покупки. Если правило процентное, процент рассчитывается от денежной части оплаты; при правиле «бонусы за литр» используются литры топлива. Активная кампания может увеличить начисление множителем. Повторный `check_id` не должен создавать повторное начисление.

## 4. Списание бонусов

```mermaid
sequenceDiagram
    actor Cashier as Кассир
    participant API as FastAPI /api/cash/redeem
    participant Auth as Проверка кассира и открытой смены
    participant Tx as Сервис transactions
    participant Expiry as Сервис сроков бонусов
    participant DB as PostgreSQL

    Cashier->>API: Телефон, чек, сумма покупки,\nколичество бонусов к списанию
    API->>Auth: Проверить активную смену
    Auth-->>API: Кассир подтверждён
    API->>Tx: Выполнить redeem
    Tx->>DB: Проверить check_id и заблокировать клиента
    Tx->>Expiry: Обновить доступные бонусы,\nсгоревшие бонусы исключить
    Expiry->>DB: Сверить сроки действия и баланс
    Tx->>Tx: Ограничить списание балансом клиента\nи лимитом процента от чека
    Tx->>DB: Записать списание и уменьшить баланс\nFIFO — сначала бонусы с ближайшим сроком
    API-->>Cashier: Результат списания
```

Лимит списания задаётся параметром `MAX_REDEMPTION_PERCENT`. Отрицательный остаток не создаётся: сумма списания ограничивается доступным балансом и лимитом от суммы покупки.

## 5. Вход клиента в мобильный интерфейс

```mermaid
sequenceDiagram
    actor Client as Клиент
    participant UI as Мобильный интерфейс
    participant API as FastAPI /api/mobile
    participant SMS as SMS-сервис
    participant Redis as Redis или временное хранилище
    participant DB as PostgreSQL

    Client->>UI: Вводит номер телефона
    UI->>API: POST /api/mobile/auth/send-code
    API->>DB: Найти или создать клиента
    API->>Redis: Сохранить код, срок действия,\nограничения повторной отправки
    API->>SMS: Отправить код через настроенный провайдер
    SMS-->>Client: SMS с одноразовым кодом
    Client->>UI: Вводит код
    UI->>API: POST /api/mobile/auth/verify
    API->>Redis: Проверить код и число попыток
    API->>DB: Отметить телефон подтверждённым
    API-->>UI: JWT access token
    UI->>API: Профиль, история операций,\nQR-код, новости и правила (с JWT)
    API->>DB: Прочитать данные клиента
    API-->>UI: Данные мобильного приложения
```

После подтверждения номера клиент может настроить пароль; для последующих входов предусмотрен вход по паролю. Сервис SMS поддерживает настраиваемые провайдеры и заглушку для разработки. OTP хранится с ограниченным временем действия; при недоступности Redis текущая реализация использует временное хранилище в памяти процесса.

## 6. Истечение срока бонусов

```mermaid
flowchart LR
    Beat["Celery beat\nкаждый день в 02:00"] --> Queue["Redis\nзадача expire_bonuses_task"]
    Queue --> Worker["Celery worker"]
    Worker --> Expire["Найти просроченные остатки бонусов"]
    Expire --> Zero["Обнулить просроченные остатки"]
    Zero --> Recalc["Пересчитать баланс клиента\nпо активным остаткам"]
    Recalc --> DB[("PostgreSQL")]
    Fallback["Если beat не выполняет задачу:\nвстроенный резервный запуск раз в час"] --> Expire
```

При начислении создаётся отдельная запись со сроком действия бонусов. При списании записи уменьшаются по FIFO — первыми используются бонусы с ближайшим сроком сгорания. В конфигурации есть `BONUS_EXPIRY_MONTHS`; администратор также может управлять сроком через настройки приложения. Celery beat запускает задачу ежедневно в 02:00, а FastAPI содержит резервную проверку раз в час.

## 7. Основные данные

| Сущность | Для чего нужна |
|---|---|
| `Client` | Телефон, данные профиля, уровень, общий расход и текущий баланс |
| `Transaction` | Начисление или списание бонусов по чеку |
| `BonusExpiry` | Остаток начисления и дата его сгорания |
| `AccrualRule` | Правила начисления по месту покупки, типу и периоду действия |
| `Campaign` | Дополнительный множитель начисления с ограничениями по дате/времени |
| `Cashier`, `CashierShift` | Учёт кассиров и открытых/закрытых смен |
| `FuelSale` | Продажи топлива для отчётности |
| `ReceiptCancellation` | Отмена ранее обработанного чека |
| `ActionLog` | Аудит действий администратора, кассира и клиента |
| `NewsItem`, `FuelPrice` | Новости и цены на топливо, отображаемые в интерфейсах |
| `AppSetting` | Настройки приложения, хранящиеся в базе |

## 8. Интерфейсы и важные маршруты

| Назначение | Основные маршруты |
|---|---|
| Касса | `/cashier`; `/api/cash/accrue`, `/api/cash/redeem`, `/api/cash/client-info` |
| Смены кассиров | `/api/cashiers/login`, `/api/cashiers/shift/open`, `/api/cashiers/shift/close` |
| Мобильный клиент | `/mobile`; `/api/mobile/auth/*`, `/api/mobile/profile`, `/api/mobile/transactions`, `/api/mobile/qrcode`, `/api/mobile/news`, `/api/mobile/rules` |
| Администратор | `/admin`; `/api/admin/login`; `/api/admin/*` |
| Отчёты | `/reports`; `/api/reports/*` |
| PWA / Android TWA | `/manifest.webmanifest`, `/sw.js`, `/.well-known/assetlinks.json` |

## 9. Состав Docker-развёртывания

```mermaid
flowchart TB
    Internet["Браузер / Android TWA"] -->|HTTPS| Caddy["caddy\nтолько при HTTPS-конфигурации"]
    Caddy --> App["app\nFastAPI"]
    App --> Postgres["postgres\nосновные данные"]
    App --> Redis["redis\nOTP и очередь задач"]
    Migrate["migrate\nAlembic"] --> Postgres
    Beat["celery-beat\nрасписание"] --> Redis
    Redis --> Worker["celery-worker\nфоновые задачи"]
    Worker --> Postgres
```

Основные файлы для изучения реализации: `app/main.py` — сборка приложения и маршрутов; `app/api/` — API; `app/services/` — бизнес-правила; `app/db/models.py` — модели данных; `app/tasks.py` и `app/celery_app.py` — фоновые задачи; `docker-compose.yml` и `docker-compose.https.yml` — развёртывание.
