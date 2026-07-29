# tlwx — время и погода Throne and Liberty RU

Telegram-бот для гильдии: следит за игровыми циклами и пересылает новости.

## Что умеет

- Погода и время. Тянет расписание смены дня/ночи и дождя с gearbook.lol, пересчитывает под московское время и шлёт уведомления о начале и окончании каждой фазы.
- Новости из Discord. Дублирует посты новостного канала в Telegram, вычищая разметку Discord и прикладывая картинки.
- Темы форума. Умеет слать в конкретную тему супергруппы-форума.

В игру не лезет: ничего не читает из клиента, только публичные источники.

## Запуск

    cp .env.example .env
    docker compose up -d --build
    docker compose logs -f

## Переменные .env

- TLWX_TOKEN (обязательно) — токен бота от @BotFather
- TLWX_CHAT_ID (обязательно) — id чата/супергруппы, команда /id
- TLWX_THREAD_ID — id темы форума, /id в нужной теме
- TLWX_DISCORD_TOKEN — токен Discord-бота; без него Discord выключен

## Discord (необязательно)

1. discord.com/developers/applications, New Application, вкладка Bot, Reset Token, включить Message Content Intent.
2. OAuth2, URL Generator, scope bot, права View Channels и Read Message History. По ссылке добавить бота на сервер.
3. Включить режим разработчика, правым кликом по каналу Копировать ID, вписать в config.yaml, discord.channel_id.
4. Токен бота в .env, TLWX_DISCORD_TOKEN.

## Настройка

Всё в config.yaml. Файл монтируется в контейнер, после правки достаточно docker compose restart.

## Команды

- /weather — что сейчас и что дальше
- /night — расписание ночей
- /rain — расписание дождей
- /status — состояние источников
- /id — id чата и темы

## Источник погоды

gearbook.lol — фан-проект. Если ляжет или сменит вёрстку, бот не выдумывает данные, а сообщает об этом в /status.
