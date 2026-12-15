---
title: 🔢 Номери продукції через API та MCP
order: 80
summary: Ваша програма, скрипт чи агент (Claude Code, Claude.ai, скрипт Altium) розшифровує номер плати чи артикул, підбирає номер за описом виробу й бере наступний вільний — так само, як панель «🔢 Новий номер»; агент через MCP лише пропонує, номер видається після вашого ✓.
where: 🤖 API та скрипти → REST API → 🔑 API ключі (права «🔢 Номери продукції»); 🤖 API та скрипти → 📖 Документація API (розділ 5e); 📁 Проєкти → 🔢 Номери продукції
urls: /admin/api/apikey/, /dashboard/api/docs/, /admin/product_numbers/productnumber/, /admin/agent/agenttask/
roles: адміністратор (ключ), менеджер (перевірка пропозицій агента)
keywords: номери продукції через API, номер плати API, product numbers API, Produktnummer API, /api/v1/product-numbers/, product_numbers:read, product_numbers:write, find_product_numbers, get_product_number, product_number_codes, suggest_product_number, propose_product_number, скрипт Altium номер, взяти номер програмою, наступний вільний номер, розшифрувати артикул, MCP номер плати
related: crm/product-numbers, api/mcp, api/keys, api/key-insight, api/overview, inventory/agent-tasks
---

## Що це

Усе, що вміє сторінка [🔢 Номери продукції](/admin/product_numbers/productnumber/), доступне й програмам:

- **«Що це за номер?»** — розшифровка номера чи артикула (`AN220213-01C-175-MHF1` → `AN220213`), опис, стан,
  клієнт, проєкт, файли, товари на складі й наступний вільний номер групи;
- **підбір за описом** — «BLE AoA anchor test board» → тип, частота, розробник і номер, яким він буде;
- **взяти номер** — наступний вільний, без дублів, навіть коли двоє беруть одночасно;
- **змінити** опис, стан, клієнта, проєкт, файли.

Окремого пункту в меню **«🤖 API та скрипти»** для номерів немає — там ви даєте ключу права й читаєте
документацію, а самі номери живуть у **📁 Проєкти → 🔢 Номери продукції**.

| Де в «🤖 API та скрипти» | Що там про номери |
|---|---|
| [🔑 API ключі](/admin/api/apikey/) | у картці ключа — права **«🔢 Номери продукції — пошук, довідка…»** (`product_numbers:read`) і **«… — взяти номер, змінити опис / стан»** (`product_numbers:write`); **«🔍 Що бачить ключ»** показує адреси номерів |
| [📖 Документація API](/dashboard/api/docs/) | розділ **«5e. Номери продукції»** — усі адреси й поля |
| Ключ з правами «Агент (MCP)» | 5 інструментів номерів з'являються в агента самі, якщо людина ключа має доступ до номерів |

## Як дати програмі доступ

1. [🔑 API ключі](/admin/api/apikey/) → **«Додати»** (або відкрийте наявний ключ).
2. Поставте **«🔢 Номери продукції — пошук, довідка за номером, наступний вільний, підбір»**; щоб програма ще й
   брала номери — **«🔢 Номери продукції — взяти номер, змінити опис / стан»**.
3. У полі **«🤖 Агент (MCP) — від імені кого»** виберіть людину — номери, взяті ключем, будуть записані на неї
   (і «Хто створив» за замовчуванням — її код). Не вибрано — власник ключа.
4. Збережіть і скопіюйте ключ.

> ⚠️ Ключ сайту магазину (прив'язаний до магазину) до номерів доступу не має — завжди `403`.

## REST API — приклади

```bash
# що означає номер чи артикул
curl -H "Authorization: Token <ключ>" {{base_url}}/api/v1/product-numbers/AN220213-01C-175-MHF1/

# усі номери групи AN08 (антени LoRa 868)
curl -H "Authorization: Token <ключ>" "{{base_url}}/api/v1/product-numbers/?q=AN08"

# підібрати номер за описом (нічого не бере; без AI — "ai": false)
curl -X POST -H "Authorization: Token <ключ>" -H "Content-Type: application/json" \
     -d '{"text": "BLE AoA anchor test board"}' {{base_url}}/api/v1/product-numbers/suggest/

# який номер буде наступним у групі TB + 24 + 04 (нічого не бере)
curl -H "Authorization: Token <ключ>" "{{base_url}}/api/v1/product-numbers/next/?type=TB&application=24&creator=04"

# ВЗЯТИ номер → 201 і запис з номером
curl -X POST -H "Authorization: Token <ключ>" -H "Content-Type: application/json" \
     -d '{"type": "TB", "application": "24", "creator": "04", "description": "BLE AoA anchor test board", "project": "P-2026-014"}' \
     {{base_url}}/api/v1/product-numbers/

# змінити стан (id — з відповіді вище)
curl -X PATCH -H "Authorization: Token <ключ>" -H "Content-Type: application/json" \
     -d '{"status": "proto_ordered"}' {{base_url}}/api/v1/product-numbers/123/
```

```python
import requests

API = "{{base_url}}/api/v1/product-numbers/"
H = {"Authorization": "Token <ключ>"}

hint = requests.post(API + "suggest/", json={"text": "антена LoRa 868 для Muster GmbH"}, headers=H).json()
best = hint["options"][0]                      # перший варіант — основний
taken = requests.post(API, headers=H, json={
    "type": best["type"], "application": best["application"], "creator": best["creator"],
    "description": hint["description"], "request": "антена LoRa 868 для Muster GmbH"}).json()
print(taken["number"])                         # напр. AN080402
```

Стани для `status`: `discussion`, `stopped`, `development`, `proto_ordered`, `proto_ready`, `patent_pending`,
`patent_granted`, `released`, `available`, `obsolete` — або текст як у таблиці («Prototypes ordered»).
Довідники кодів — `GET /api/v1/product-numbers/dictionaries/`.

{{api_endpoints:product-numbers}}

## MCP — для Claude Code, Claude.ai та інших агентів

Ключ з правами «Агент (MCP)» ([як підключити](guide:api/mcp)) отримує інструменти:

| Інструмент | Що робить |
|---|---|
| `find_product_numbers` | пошук у реєстрі: номер, група (`AN08`), слова опису, фільтри типу, частоти, розробника, стану, клієнта, проєкту |
| `get_product_number` | що це за номер чи артикул: розшифровка, записи, файли, товари складу, наступний вільний |
| `product_number_codes` | довідники кодів і станів, хто з розробників — людина ключа |
| `suggest_product_number` | підбір за описом (нічого не бере) |
| `propose_product_number` | **пропозиція** взяти номер (`action: take`) або змінити запис (`action: update`) |

Агент нічого не бере сам: пропозиція чекає у [🧩 Завданнях агенту](/admin/agent/agenttask/). Номер видається в
момент вашого ✓ — якщо за цей час номер узяв хтось інший, ви отримаєте наступний вільний.

Приклад розмови з Claude: «Підбери номер для тестової плати BLE AoA анкера для проєкту P-2026-014 і візьми
його» → агент викличе `suggest_product_number`, потім `propose_product_number` → ви натискаєте ✓ → номер
готовий, його видно в проєкті.

## Часті питання та проблеми

**`403` на всі адреси.** У ключа немає права «🔢 Номери продукції», це ключ сайту магазину, або людина ключа
не має доступу до розділу номерів.

**`not_taken` при взятті.** Немає такого коду в довіднику (`ZZ`), група заповнена до 99 або невідомий клієнт —
текст помилки в полі `message`.

**Номер з `next/` уже зайнятий, коли я його беру.** `next/` лише показує; беріть `POST /product-numbers/` —
він сам видасть вільний на ту мить.
