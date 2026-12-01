# Картинки Bileto

Положите сюда два файла с ровно такими именами:

| Файл | Где используется |
|---|---|
| `bileto-description-640x360.png` | Картинка приветствия: бот отправляет её с текстом после `/start` и выбора языка. Также её можно загрузить в @BotFather → Edit Bot → Edit Description Picture. |
| `bileto-logo.png` | Аватар бота: загрузите в @BotFather → Edit Bot → Edit Botpic. |

`bileto-logo.png` — знак с сайта bileto.uz (`assets/icon.png`, уменьшен до 512×512). Тот же знак встроен в мини-апп
(`--logo` в `bileto/webapp/static/index.html`). Картинки приветствия пока нет.

Если картинки приветствия нет, бот просто отправляет приветствие текстом — это не ошибка.
