# JLCPCB Open API — коротко для Minerva

Своїми словами, лише те, чим користується Minerva. Офіційні PDF (2026) лежать локально в
`API_marketplace/JLCAPI` (у git не йдуть — репозиторій публічний). Код: `jlcpcb/services/api.py` (клієнт),
`pcb_options.py` (параметри плати), `calc.py` (ціна), `wizard.py` (чернетка й замовлення), `reorder.py`
(повтор і скасування), `previews.py` (картинки плати), `tracking.py` (трек-номер), `jlc_errors.py` (коди помилок).

## Підключення

- Адреса `https://open.jlcpcb.com`, ключі — App ID, Access Key, Secret Key (open.jlcpcb.com → Console).
  Кожен розділ API застосунку треба окремо дозволити («Requestable APIs»), IP сервера — у білому списку.
- Підпис JOP: заголовок `Authorization: JOP appid=…,accesskey=…,timestamp=…,nonce=…,signature=…`;
  підписується рядок `METHOD\nшлях?query\ntimestamp\nnonce\nтіло\n` (HMAC-SHA256 ключем Secret Key, base64).
- Завантаження файлу (multipart): підписується не файл, а JSON-частина `meta` — без неї JLCPCB відмовляє.
- Відповідь: `{code, message, data}`; `code` 200 — успіх, інакше помилка (`jlc_errors.ERRORS` — пояснення
  українською для 1000–5006). У заголовку `J-Trace-Id` — номер запиту для підтримки JLCPCB.

## Нове замовлення плати

| Крок | Адреса (POST) | Що передаємо → що отримуємо |
|---|---|---|
| Файл | `pcb/uploadGerber` | ZIP / RAR (до 50 МБ) → `fileKey` (живе обмежено: Minerva зберігає файл і завантажує знову) |
| Перевірка | `pcb/audit/get` | `key` → `stencilLayer` (шари), `setWidth` / `setLength` (мм), `technologyDiscernRecordResult` {red, yellow, blue, green}, `url` (переглядач), `gerberTop` / `gerberBottom`. Перші секунди (буває й до хвилини) — код 2501 «ще перевіряє»: форма чекає до 20 с (`wizard.AUDIT_WAITS`), картинки плат — до хвилини (`previews.AUDIT_WAITS`) |
| Матеріали | `pcb/getAvailablePlateBrandAndTg` | шари, товщина, мідь, матеріал, покриття → [{`orderPlateBrand` (бренд або NO), `orderPlateBrandModel`, `tagValue` (TG)}] |
| Стекап | `pcb/getImpedanceTemplateSettingList` | шари, товщина, мідь → [{`impedanceTemplateCode`, `templateName`, `iaminationList` (1 мідь / 2 препрег / 3 ядро)}] |
| Ціна | `pcb/calculate` | `fileKey`, `pcbParam`, `achieveDate` (год), `country`, `postCode`, `customerOrderType` person / company → `priceWithoutFreight`, `orderTotalWeight` (г), `pcbCostInfo` (статті ціни), `shipList` [{`options` — код доставки для create, `showOptions`, `cost`, `day`}], `achieveDateList` [{`achieveName`, `achieveDate`, `achievePrice`, `achieveChecked`}], `serviceConfigInfoList` (опції для цих параметрів), `gerberTop` / `gerberBottom` |
| Замовлення | `pcb/create` | `fileKey`, `pcbParam`, адреса, `shippingMethod` (код з `shipList`), `achieveDate`, `taxOrVATNumber` → `batchNum`, `orderId`. Без `autoPayType` — оплата людиною на сайті (My Orders) |

### pcbParam (`pcb_options.clean`)

- Числа: `layer`, `width`, `length` (мм), `qty` (лише кількості зі списку JLCPCB — `QTY_CHOICES`), `thickness`,
  `pcbColor` (0 зелена, 1 червона, 2 жовта, 3 синя, 4 біла, 5 чорна, 6 фіолетова), `surfaceFinish`
  (0 HASL зі свинцем, 1 HASL без свинцю, 2 ENIG, 3 OSP), `copperWeight`, `goldFinger`, `panelFlag`
  (0 окремі, 2 панель з файлу, 1 панель JLCPCB) + `panelByJLCPCB_X` / `_Y`, `differentDesign`, `flyingProbeTest`,
  `viaCovering` (1–5), `isAddCustomerCode`, `impedanceFlag`; для 4+ шарів — `insideCuprumThickness` (текстом) і
  `impedanceTemplateCode`; матеріал не FR-4 — `plateType`.
- Опції — `serviceConfigVos` [{`serviceConfigCode`, `serviceConfigShow`, `configOptionShow`}]: лише змінені проти
  типового. Відомі коди: FT155 (матеріал TG: «FR4-Standard TG 135-140» — типовий, «FR-4 TG155», «FR-4 TG170»),
  OR_BR (бренд: NO, KB, Shengyi…), IM_TR (імпеданс), MVHC (мін. отвір), BOT (допуск контуру), CPF (підтвердити
  виробничий файл), PTH, ME_TR, BKDG, HIC, 4WKT, PPBP, UL…; решту JLCPCB віддає в `serviceConfigInfoList`.
- Правила JLCPCB (`pcb_options.rules`): 0,4 мм — лише ENIG; кількість — зі списку; імпеданс — лише зі стекапом…
  Відмову з кодом 21xx Minerva пояснює й за можливості повторює без опції (`RETRY_WITHOUT`).

## Наявні замовлення

| Що | Адреса (POST) | Головне |
|---|---|---|
| Список партій | `pcb/pageBatchInfoByOrderType` | сторінками; синхронізація `sync_jlc_orders` |
| Деталі V1 | `pcb/order/detail` | `batchNum` → стан, позиції |
| Деталі V2 | `pcb/v2/order/detail` | `expressNo` (трек-номер), `shippingMethod`, `orderAddress`, `pcbOrderInfoDataList` [{`orderAccessId`, `orderCode`, `gerberName`, `gerberFileUrl`, `stencilCounts`, `orderStatus`, `serviceConfigVos`…}] |
| Замовлення сторінками | `pcb/pagePcbOrderInfo` | теж з `expressNo` |
| Хід виробництва | `pcb/wip/get` | `orderUUID` = `orderAccessId` або `orderId` |
| Повтор | `pcb/repeatOrder` | до 10 позицій {`orderType` PCB / PCB_STEEL, `orderAccessId`, `pcbStencilCount`}, адреса, доставка, VAT → `newBatchNum`, `resultList` |
| Скасування | `pcb/cancelOrder` | усі замовлення партії або нічого; лише стани 1–3 |

Стан `orderStatus` (V2): −2 видалено, 0 скасовано, 1 на перевірці / чекає оплати, 2 перевірено — чекає оплати,
3 підтверджено, 4 на заводі, 5 відправлено.

Адреса (create, repeatOrder): ім'я й прізвище до 20, фірма до 100, вулиця й рядок 2 до 35, місто до 32,
регіон обов'язковий до 25, телефон до 18 (цифри, + і -); для фірм з ЄС — `taxOrVATNumber` (`wizard.clean_address`).

## Трек-номер посилки

JLCPCB не віддає подій доставки — лише номер. Minerva бере його: V2 `expressNo` → поля V1 → лист JLCPCB про
відправку → трек-номер закупівлі → вручну; далі стежить сама (DHL / UPS у Minerva, інакше 17track) —
`tracking.find` / `apply`, `carrier_from`, `url_for`.

## Чого в Open API немає

Замовлення монтажу (PCBA) і його ціни, пошуку деталей за словом, подій доставки. Монтаж — на сайті з файлами
Minerva («🧭 по кроках» → «📦 Файли для jlcpcb.com»), потім «🔗 Прив'язати замовлення».
