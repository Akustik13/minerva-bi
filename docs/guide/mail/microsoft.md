---
title: Скринька Microsoft 365 / Outlook
order: 12
summary: Як підключити скриньку Microsoft 365 (Exchange Online) або Outlook.com — вхід через Microsoft без пароля, ключі застосунку, переїзд з іншого сервера.
where: 📧 Email → ⚙️ Акаунти → скринька → 🔑 Вхід у скриньку
urls: /admin/email_assistant/emailaccount/, /admin/email_assistant/emailaccount/add/
roles: усі користувачі (кожен — свої скриньки); ключі застосунку — адміністратор
keywords: Microsoft 365, Office 365, Exchange Online, Outlook, outlook.office365.com, smtp.office365.com, OAuth, XOAUTH2, Entra, Azure, App registration, Client ID, Client Secret, tenant, IMAP.AccessAsUser.All, SMTP.Send, Authenticated SMTP, переїзд, перенесення пошти, AUTHENTICATE failed, 5.7.139
related: mail/mailboxes, mail/inbox, calendar/connections
---

## Що це

Microsoft 365 (Exchange Online) і Outlook.com **не приймають пароль** для читання пошти по IMAP, а пароль для
надсилання (SMTP) вимикають за замовчуванням з кінця 2026 року. Такі скриньки Minerva підключає **входом
через Microsoft**: ви один раз входите на сторінці Microsoft, а Minerva далі сама отримує доступ — без пароля.

- Пароль скриньки Minerva не бачить і не зберігає; доступ можна будь-коли забрати — **«Від’єднати Microsoft»**
  або в налаштуваннях безпеки Microsoft.
- Вхідні, Надіслані, папки сервера, AI, CRM і решта пошти Minerva працюють так само, як зі скринькою з паролем.
- Пошта магазину теж може йти з такої скриньки. Сайт магазину — ні: йому потрібен пароль SMTP, тож для
  «Пошти сайту з Minerva» виберіть скриньку з паролем.

## Що підготувати в Microsoft 365 (один раз, адміністратор)

Minerva входить через **застосунок** у Microsoft Entra. Якщо для Outlook-календаря вже вписано ключі
Microsoft ([🔗 Календарі](/calendar/connections/) → **«🔄 Повне»**), це той самий застосунок — додайте лише
дозволи й адресу повернення.

1. Відкрийте https://entra.microsoft.com → **App registrations** → застосунок Minerva (або **New registration**,
   тип акаунтів — «Accounts in any organizational directory and personal Microsoft accounts»).
2. **Authentication** → **Web** → **Redirect URIs** → додайте адресу, яку показує картка скриньки в розділі
   **«Як підготувати Microsoft 365»**. Вона виглядає так:
   `{{base_url}}/admin/email_assistant/emailaccount/microsoft/callback/`
3. **API permissions** → **Add a permission** → **Microsoft Graph** → **Delegated permissions** →
   `IMAP.AccessAsUser.All`, `SMTP.Send`, `offline_access`, `openid`, `email` → **Grant admin consent**.
4. **Certificates & secrets** → **New client secret** → скопіюйте **Value** (не Secret ID).
5. У Minerva — картка скриньки → **«🔐 Ключі застосунку Microsoft…»**: **«Application (client) ID»**,
   **«Client Secret (Value)»**, **«Microsoft tenant»** → **«💾 Зберегти ключі»**. Ключі бачить і змінює лише
   адміністратор Minerva; вони спільні з календарем.
6. Microsoft 365 admin center → **Users** → **Active users** → користувач → **Mail** → **Manage email apps** →
   ✓ **IMAP** і ✓ **Authenticated SMTP**.

> ℹ️ **«Microsoft tenant»**: `common` — і робочі акаунти Microsoft 365, і особисті Outlook.com. Якщо застосунок
> зареєстровано лише для вашої організації, впишіть її ID або домен (напр. `sevskiy.onmicrosoft.com`).

## Як підключити скриньку

1. [⚙️ Акаунти](/admin/email_assistant/emailaccount/) → ваша скринька (або
   [Додати](/admin/email_assistant/emailaccount/add/): **«Email адреса»**, **«Вхід у скриньку»** =
   **«Microsoft 365 / Outlook — вхід через Microsoft»**, паролі не потрібні → **«Зберегти»**).
2. Блок **«🔑 Вхід у скриньку»**:
   - ✓ **«Підставити сервери Microsoft 365 (outlook.office365.com:993 SSL, smtp.office365.com:587 TLS)»** —
     Minerva сама впише сервери IMAP і SMTP;
   - ✓ **«🚚 Скринька переїхала з …»** — якщо скринька раніше була на іншому сервері (див. нижче).
3. **«🔑 Увійти через Microsoft»** → сторінка Microsoft → увійдіть тим акаунтом, чия це скринька → погодьтесь
   на дозволи.
4. Ви знову в картці скриньки: «✅ Скринька … підключена через Microsoft» і «📥 IMAP працює: папок N,
   «Надіслані» — …». Папку **«Надіслані»** Minerva знаходить сама (у німецькій скриньці — `Gesendete Elemente`).
   Копію надісланого листа туди кладе сам Microsoft — Minerva свою не дописує, тож дублів немає.
5. **«🔌 Перевірити підключення»** — перевірка IMAP і SMTP входом Microsoft; **«✉️ Надіслати тестовий лист»** —
   лист зі скриньки.

| | IMAP | SMTP |
|---|---|---|
| Microsoft 365 / Outlook.com | `outlook.office365.com`, 993, SSL | `smtp.office365.com`, 587, TLS |

**Спільна скринька** (напр. `info@…`): **«IMAP логін»** і **«SMTP логін»** — адреса спільної скриньки, а
входите своїм акаунтом, який має до неї повний доступ і право «Send As».

## 🚚 Скринька переїхала з іншого сервера

Сервер пошти нумерує листи в кожній папці (UID). Новий сервер починає нумерацію знову, тому Minerva позначає
листи, що вже є в ній, як **історію попереднього сервера**:

- вони лишаються на своїх місцях — у Вхідних, Надісланих, категоріях, проєктах, CRM;
- нові листи завантажуються з нового сервера;
- лист, який перенесли на новий сервер разом зі скринькою, **не задвоюється** — Minerva впізнає його й
  прив'язує до вже наявного запису;
- дії над старим листом (прочитано, видалити, перемістити) діють лише в Minerva — на новому сервері його
  копія під іншим номером.

Те саме відбувається, коли в картці скриньки змінюють **«IMAP хост»** і зберігають: Minerva пише
«🚚 Сервер скриньки змінено…».

> ⚠️ Не міняйте сервер у картці, щоб «спробувати» інший: кожна зміна робить наявні листи історією, і перші
> після неї листи завантажуються наново (за **«Синхронізувати за N днів»**).

## Часті питання та проблеми

**«Вхід Microsoft для цієї скриньки закінчився…»** — Microsoft завершив вхід (змінили пароль, відкликали
доступ, 90 днів без роботи). Minerva надсилає вам повідомлення (лист і Telegram) і чекає: картка скриньки →
**«🔑 Увійти через Microsoft ще раз»**.

**«Microsoft не пустив по IMAP» / «AUTHENTICATE failed»** — для скриньки вимкнено IMAP (**Manage email apps**),
у застосунку немає дозволу `IMAP.AccessAsUser.All`, або ви увійшли акаунтом, який не має доступу до цієї
скриньки.

**«5.7.139 … SmtpClientAuthentication is disabled»** — у Microsoft 365 вимкнено **Authenticated SMTP** для
скриньки або всієї організації: користувач → **Mail** → **Manage email apps** → ✓ **Authenticated SMTP**
(для організації — Exchange admin center → **Settings** → **Mail flow** → зняти «Turn off SMTP AUTH protocol»).

**«Потрібна згода адміністратора…» (AADSTS65001)** — у застосунку натисніть **Grant admin consent** або
попросіть адміністратора Microsoft 365.

**«Адреса повернення не збігається» (AADSTS50011)** — у застосунку не додано адресу з картки скриньки
(**Authentication → Web → Redirect URIs**); адреса має збігатися повністю, з `https://`.

**«Client Secret … прострочений» (AADSTS7000222)** — створіть новий секрет у **Certificates & secrets** і впишіть
його **Value** в **«🔐 Ключі застосунку Microsoft…»**.

**Сайт магазину не надсилає листи зі скриньки Microsoft** — так і має бути: у картці магазину видно «Скринька …
входить через Microsoft (без пароля)…». Виберіть для сайту скриньку з паролем.
