"""Бот погоды Throne and Liberty RU.

Единственный источник — gearbook.lol/weather, страница рендерится на сервере,
поэтому парсится обычным запросом.

Абсолютные времена на странице выводятся в неизвестном поясе, поэтому мы к ним
не привязываемся: берём счётчик «До ночи», который относителен, и по нему
вычисляем смещение для всей таблицы. Перед публикацией расписание проходит
проверки структуры; не сошлось — бот честно молчит.
"""
from __future__ import annotations

import asyncio
import html as htmllib
import logging
import os
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import yaml
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("tlwx")

MSK = ZoneInfo("Europe/Moscow")
URL = "https://gearbook.lol/weather"
VERSION = "2.6x"

RE_TAG = re.compile(r"<[^>]+>")
RE_CD_NIGHT = re.compile(r"[Дд]о\s+ноч\w*\s*[·:\s]\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
RE_CD_DAY = re.compile(r"[Дд]о\s+(?:дня|день|дн\w*)\s*[·:\s]\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
RE_ENTRY = re.compile(r"(\d{2}:\d{2})\s*(ночь|день|дождь|ясно)")

CFG = yaml.safe_load(open(os.getenv("TLWX_CONFIG", "config.yaml"), encoding="utf-8"))
CHAT_ID = int(os.environ["TLWX_CHAT_ID"])
THREAD_ID = int(os.getenv("TLWX_THREAD_ID", "0")) or None


async def send(text, photo=None):
    """Отправка в чат/тему. С картинкой — как фото с подписью."""
    if photo:
        try:
            await bot.send_photo(CHAT_ID, photo, caption=text[:1024],
                                 message_thread_id=THREAD_ID)
            return
        except Exception as e:
            log.warning("фото не ушло, шлю текстом: %s", e)
    await bot.send_message(CHAT_ID, text, message_thread_id=THREAD_ID)

bot = Bot(
    os.environ["TLWX_TOKEN"],
    default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
)
dp = Dispatcher()
sched = AsyncIOScheduler(timezone=MSK)

SCHEDULE: dict[str, list[tuple[datetime, datetime]]] = {"night": [], "rain": []}
FIRED: set[str] = set()
LAST_OK: datetime | None = None
LAST_ERROR: str = ""


def now() -> datetime:
    return datetime.now(MSK)


def strip_html(body: str) -> str:
    body = re.sub(r"<br\s*/?>", "\n", body)
    body = RE_TAG.sub(" ", body)
    return re.sub(r"[ \t\u00a0]+", " ", htmllib.unescape(body))


# ---------------------------------------------------------------- разбор

class SourceError(Exception):
    """Страница отдала не то, что мы умеем читать."""


def _delta(m) -> timedelta:
    a, b, c = m.groups()
    if c is None:  # формат ММ:СС
        return timedelta(minutes=int(a), seconds=int(b))
    return timedelta(hours=int(a), minutes=int(b), seconds=int(c))


def _countdown(text: str) -> tuple[str, timedelta]:
    """Счётчик в шапке. Днём тикает до ночи, ночью — до дня."""
    m = RE_CD_NIGHT.search(text)
    if m:
        return "ночь", _delta(m)
    m = RE_CD_DAY.search(text)
    if m:
        return "день", _delta(m)
    raise SourceError("не найден счётчик ни до ночи, ни до дня")


def _sequence(entries: list[tuple[str, str]], base: datetime) -> list[tuple[datetime, str]]:
    """Раскладывает времена без дат по календарю, отслеживая переход через полночь."""
    out: list[tuple[datetime, str]] = []
    day = base.date()
    prev: datetime | None = None
    for hhmm, state in entries:
        h, mi = (int(x) for x in hhmm.split(":"))
        ts = datetime.combine(day, datetime.min.time(), tzinfo=MSK).replace(hour=h, minute=mi)
        if prev and ts < prev:
            day += timedelta(days=1)
            ts += timedelta(days=1)
        out.append((ts, state))
        prev = ts
    return out


def _windows(
    seq: list[tuple[datetime, str]], on: str, dur: int, at: datetime
) -> list[tuple[datetime, datetime]]:
    """Интервалы фазы `on`.

    Если фаза идёт прямо сейчас, её начала в таблице нет — там только ближайшая
    смена. Достраиваем начало по известной длительности, но лишь когда получившееся
    окно действительно накрывает текущий момент.
    """
    res: list[tuple[datetime, datetime]] = []
    if seq and seq[0][1] != on:
        began = seq[0][0] - timedelta(minutes=dur)
        if began <= at < seq[0][0]:
            res.append((began, seq[0][0]))
    for i, (ts, state) in enumerate(seq):
        if state != on:
            continue
        if i + 1 >= len(seq):
            break
        res.append((ts, seq[i + 1][0]))
    return res


def parse(body: str, at: datetime) -> dict[str, list[tuple[datetime, datetime]]]:
    text = strip_html(body)
    entries = RE_ENTRY.findall(text)
    if len(entries) < 10:
        raise SourceError(f"слишком мало строк расписания: {len(entries)}")

    night_raw = [e for e in entries if e[1] in ("ночь", "день")]
    rain_raw = [e for e in entries if e[1] in ("дождь", "ясно")]
    if not night_raw or not rain_raw:
        raise SourceError("не найден один из блоков расписания")

    night_seq = _sequence(night_raw, at)
    rain_seq = _sequence(rain_raw, at)

    # привязка к нашим часам через относительный счётчик в шапке
    state, cd = _countdown(text)
    anchor = next((ts for ts, st in night_seq if st == state), None)
    if anchor is None:
        raise SourceError(f"счётчик до «{state}», но такой смены нет в таблице")
    shift = timedelta(minutes=round(((at + cd) - anchor).total_seconds() / 60))

    night_seq = [(ts + shift, st) for ts, st in night_seq]
    rain_seq = [(ts + shift, st) for ts, st in rain_seq]

    night = _windows(night_seq, "ночь", 30, at)
    rain = _windows(rain_seq, "дождь", 15, at)
    if not night:
        raise SourceError("нет ни одного ночного окна")

    _validate(night, rain, at)
    return {"night": night, "rain": rain}


def _validate(night, rain, at: datetime) -> None:
    gaps = {int((b[0] - a[0]).total_seconds() // 60) for a, b in zip(night, night[1:])}
    if gaps - {150}:
        raise SourceError(f"интервалы между ночами не по 150 мин: {sorted(gaps)}")

    durs = {int((b - a).total_seconds() // 60) for a, b in night}
    if durs - {30}:
        raise SourceError(f"длительность ночи не 30 мин: {sorted(durs)}")

    if rain:
        rdurs = {int((b - a).total_seconds() // 60) for a, b in rain}
        if rdurs - {15}:
            raise SourceError(f"окна дождя не по 15 мин: {sorted(rdurs)}")
        if any(a.minute % 15 for a, _ in rain):
            raise SourceError("начала дождя не кратны 15 минутам")

    ahead = (night[0][0] - at).total_seconds() / 60
    if not -30 <= ahead <= 150:  # ночь могла уже начаться
        raise SourceError(f"ближайшая ночь вне цикла: через {ahead:.0f} мин")


async def refresh() -> None:
    global SCHEDULE, LAST_OK, LAST_ERROR
    at = now()
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as cli:
            r = await cli.get(URL, headers={"User-Agent": "Mozilla/5.0 (tlwx bot)"})
            r.raise_for_status()
        SCHEDULE = parse(r.text, at)
        LAST_OK, LAST_ERROR = at, ""
        log.info(
            "расписание обновлено: ночей %d, дождей %d, ближайшая ночь %s",
            len(SCHEDULE["night"]), len(SCHEDULE["rain"]),
            SCHEDULE["night"][0][0].strftime("%d.%m %H:%M"),
        )
    except SourceError as e:
        LAST_ERROR = str(e)
        log.error("источник изменился: %s", e)
    except Exception as e:
        LAST_ERROR = f"сеть: {e}"
        log.warning("не удалось забрать расписание: %s", e)


# ---------------------------------------------------------------- discord

DISCORD_API = "https://discord.com/api/v10"
DISCORD_TOKEN = os.getenv("TLWX_DISCORD_TOKEN", "")
DISCORD_LAST = None
DISCORD_ERROR = ""


from datetime import timezone as _tz, timedelta as _td, datetime as _dt

_MSK = _tz(_td(hours=3))


def _clean_discord(text):
    """Чистит разметку Discord. Вызывать ДО html-экранирования."""
    if not text:
        return ""

    def _ts(m):
        d = _dt.fromtimestamp(int(m.group(1)), _MSK)
        st = m.group(2) or "f"
        return {"t": d.strftime("%H:%M"), "T": d.strftime("%H:%M:%S"),
                "d": d.strftime("%d.%m.%Y"), "D": d.strftime("%d.%m.%Y"),
                "R": d.strftime("%d.%m %H:%M")}.get(st, d.strftime("%d.%m.%Y %H:%M"))

    text = re.sub(r"<t:(\d+)(?::([tTdDfFR]))?>", _ts, text)
    text = re.sub(r"<@[&!]?\d+>", "", text)
    text = re.sub(r"@(everyone|here)\b", "", text)
    text = re.sub(r"<a?:(\w+):\d+>", "", text)
    text = re.sub(r"<#\d+>", "", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\s+([.,!?:])", r"\1", text)
    text = re.sub(r"[ \t\u00a0]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = "\n".join(l.strip() for l in text.split("\n"))
    return text.strip()


def _is_image(att):
    ct = (att.get("content_type") or "").lower()
    if ct.startswith("image/"):
        return True
    name = (att.get("filename") or "").lower()
    return name.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))


def _discord_text(msg):
    parts = []
    body = _clean_discord((msg.get("content") or "").strip())
    if body:
        parts.append(htmllib.escape(body, quote=False))
    for emb in msg.get("embeds") or []:
        chunk = []
        if emb.get("title"):
            chunk.append("<b>" + htmllib.escape(emb["title"], quote=False) + "</b>")
        if emb.get("description"):
            chunk.append(htmllib.escape(_clean_discord(emb["description"]), quote=False))
        for f in emb.get("fields") or []:
            chunk.append("<b>" + htmllib.escape(f.get("name", ""), quote=False) + "</b>")
            chunk.append(htmllib.escape(_clean_discord(f.get("value", "")), quote=False))
        if emb.get("url"):
            chunk.append(emb["url"])
        if chunk:
            parts.append("\n".join(chunk))
    pics = [a["url"] for a in (msg.get("attachments") or [])
            if a.get("url") and _is_image(a)]
    links = [a["url"] for a in (msg.get("attachments") or [])
             if a.get("url") and not _is_image(a)]
    if len(pics) > 1:
        extra = ["<a href=\"" + u + "\">фото " + str(i + 2) + "</a>"
                 for i, u in enumerate(pics[1:])]
        parts.append(" · ".join(extra))
    parts.extend(links)
    body = "\n\n".join(parts).strip()
    return body, (pics[0] if pics else None)


async def poll_discord():
    global DISCORD_LAST, DISCORD_ERROR
    channel = str(CFG.get("discord", {}).get("channel_id") or "")
    if not channel or not DISCORD_TOKEN:
        return
    params = {"limit": 20}
    if DISCORD_LAST:
        params["after"] = DISCORD_LAST
    try:
        async with httpx.AsyncClient(timeout=20) as cli:
            r = await cli.get(
                DISCORD_API + "/channels/" + channel + "/messages",
                params=params,
                headers={"Authorization": "Bot " + DISCORD_TOKEN},
            )
            if r.status_code == 403:
                raise SourceError("нет доступа к каналу: проверь права бота")
            if r.status_code == 401:
                raise SourceError("неверный токен Discord")
            r.raise_for_status()
            messages = r.json()
    except SourceError as e:
        DISCORD_ERROR = str(e)
        log.error("discord: %s", e)
        return
    except Exception as e:
        DISCORD_ERROR = "сеть: " + str(e)
        log.warning("discord недоступен: %s", e)
        return

    DISCORD_ERROR = ""
    if not messages:
        return
    first_run = DISCORD_LAST is None
    messages.sort(key=lambda m: int(m["id"]))
    DISCORD_LAST = messages[-1]["id"]
    if first_run:
        log.info("discord: позиция установлена, история пропущена")
        return
    label = CFG.get("discord", {}).get("label", "Discord")
    for msg in messages:
        text, photo = _discord_text(msg)
        if not text and not photo:
            continue
        head = "\U0001F4E2  <b>" + htmllib.escape(label, quote=False) + "</b>"
        author = msg.get("author", {}).get("username", "")
        if author:
            head += "  <i>" + htmllib.escape(author, quote=False) + "</i>"
        full = head + ("\n\n" + text if text else "")
        await send(full[:4000], photo=photo)


# ---------------------------------------------------------------- алерты

LABEL = {"night": ("\U0001F319", "Ночь"), "rain": ("\U0001F327", "Дождь")}

MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
WEEKDAYS = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")


def plural(n: int, one: str, few: str, many: str) -> str:
    """Русское склонение числительных: 1 минута, 2 минуты, 5 минут."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return few
    return many


def minutes(n: int) -> str:
    return f"{n} {plural(n, 'минуту', 'минуты', 'минут')}"


def left(delta: timedelta) -> str:
    total = max(0, int(delta.total_seconds() // 60))
    h, m = divmod(total, 60)
    if not h:
        return minutes(m)
    hours = f"{h} {plural(h, 'час', 'часа', 'часов')}"
    return hours if not m else f"{hours} {minutes(m)}"


def day_label(day, today) -> str:
    diff = (day - today).days
    if diff == 0:
        return "Сегодня"
    if diff == 1:
        return "Завтра"
    return f"{WEEKDAYS[day.weekday()].capitalize()}, {day.day} {MONTHS[day.month - 1]}"


MSG = {
    "night": {
        "before":     "\U0001F319  <b>Ночь</b> через {lead}\n<code>{start} – {end}</code>  МСК",
        "start":      "\U0001F319  <b>Ночь наступила</b>\nдо <code>{end}</code>",
        "before_end": "\U0001F305  <b>Рассвет</b> через {lead}\nв <code>{end}</code>",
        "end":        "\u2600\uFE0F  <b>Наступил день</b>\n{next_line}",
    },
    "rain": {
        "before":     "\U0001F327  <b>Дождь</b> через {lead}\n<code>{start} – {end}</code>  МСК",
        "start":      "\U0001F327  <b>Пошёл дождь</b>\nдо <code>{end}</code>",
        "before_end": "\U0001F324  <b>Дождь закончится</b> через {lead}\nв <code>{end}</code>",
        "end":        "\U0001F324  <b>Дождь закончился</b>\n{next_line}",
    },
}
NEXT_WORD = {"night": "Следующая ночь", "rain": "Следующий дождь"}


def _next_line(kind: str, nxt: datetime | None, t: datetime) -> str:
    if nxt is None:
        return "когда следующий — пока неизвестно"
    return f"{NEXT_WORD[kind]} в <code>{nxt:%H:%M}</code>, через {left(nxt - t)}"


def _flavor(text: str, extra) -> str:
    """Дописывает подпись из конфига. Список — берётся случайная строка."""
    if not extra:
        return text
    if isinstance(extra, (list, tuple)):
        extra = random.choice(extra)
    return f"{text}\n\n<i>{htmllib.escape(str(extra), quote=False)}</i>"


async def _fire(t: datetime, at: datetime, key: str, text: str) -> None:
    """Отправляет, если момент наступает в ближайшие 45 секунд и ещё не отправляли."""
    if not (t <= at < t + timedelta(seconds=45)):
        return
    if key in FIRED:
        return
    FIRED.add(key)
    await send(text)


async def tick() -> None:
    t = now()
    for kind, windows in SCHEDULE.items():
        cfg = CFG["alerts"].get(kind) or {}
        tpl = MSG[kind]
        for i, (start, end) in enumerate(windows):
            nxt = windows[i + 1][0] if i + 1 < len(windows) else None
            base = {
                "start": f"{start:%H:%M}",
                "end": f"{end:%H:%M}",
                "dur": minutes(int((end - start).total_seconds() // 60)),
            }

            for lead in cfg.get("before") or []:
                await _fire(
                    t, start - timedelta(minutes=lead), f"{kind}:pre:{start.isoformat()}:{lead}",
                    tpl["before"].format(lead=minutes(lead), **base),
                )

            if cfg.get("on_start"):
                await _fire(
                    t, start, f"{kind}:start:{start.isoformat()}",
                    _flavor(tpl["start"].format(**base), cfg.get("text_start")),
                )

            for lead in cfg.get("before_end") or []:
                await _fire(
                    t, end - timedelta(minutes=lead), f"{kind}:pre_end:{end.isoformat()}:{lead}",
                    tpl["before_end"].format(lead=minutes(lead), **base),
                )

            if cfg.get("on_end"):
                await _fire(
                    t, end, f"{kind}:end:{end.isoformat()}",
                    _flavor(
                        tpl["end"].format(next_line=_next_line(kind, nxt, end), **base),
                        cfg.get("text_end"),
                    ),
                )

    if len(FIRED) > 800:
        FIRED.clear()


# ---------------------------------------------------------------- команды

@dp.message(Command("start", "help"))
async def cmd_help(m: Message) -> None:
    lines = []
    for kind, word, dawn in (("night", "ночи", "рассвете"), ("rain", "дожде", "окончании дождя")):
        cfg = CFG["alerts"].get(kind) or {}
        icon = LABEL[kind][0]
        rules = []
        if cfg.get("before"):
            rules.append("за " + " и ".join(minutes(x) for x in cfg["before"]))
        if cfg.get("on_start"):
            rules.append("в момент начала")
        if cfg.get("before_end"):
            rules.append(f"о {dawn} за " + " и ".join(minutes(x) for x in cfg["before_end"]))
        if cfg.get("on_end"):
            rules.append("в момент окончания")
        if rules:
            lines.append(f"{icon}  О {word}: " + ", ".join(rules))

    text = (
        "\U0001F326  <b>Время и погода Солизиума</b>\n"
        "<i>Throne and Liberty RU</i>\n\n"
        "<b>Команды</b>\n"
        "/weather — что сейчас и что дальше\n"
        "/night — расписание ночей\n"
        "/rain — расписание дождей\n"
        "/status — состояние источника\n"
    )
    dcfg = CFG.get("discord", {})
    if dcfg.get("channel_id"):
        dlabel = dcfg.get("label", "Discord")
        lines.append("\U0001F4E2  " + dlabel + ": пересылаю новые записи")

    if lines:
        text += "\n<b>Уведомления</b>\n" + "\n".join(lines)
    await m.answer(text)


def _phase(kind: str, t: datetime) -> str:
    icon, name = LABEL[kind]
    for start, end in SCHEDULE.get(kind, []):
        if start <= t < end:
            return (
                f"{icon}  <b>{name}</b> — идёт\n"
                f"    закончится в <code>{end:%H:%M}</code>, через {left(end - t)}"
            )
        if start > t:
            return (
                f"{icon}  <b>{name}</b> — через {left(start - t)}\n"
                f"    <code>{start:%H:%M} – {end:%H:%M}</code>"
            )
    return f"{icon}  <b>{name}</b> — нет данных"


def _list(kind: str, limit: int = 10) -> str:
    t = now()
    today = t.date()
    rows = [(a, b) for a, b in SCHEDULE.get(kind, []) if b > t][:limit]
    if not rows:
        return "Расписание пока не загружено."
    out, day = [], None
    for a, b in rows:
        if a.date() != day:
            day = a.date()
            out.append(("" if not out else "\n") + f"<b>{day_label(day, today)}</b>")
        mark = "  ←  сейчас" if a <= t < b else ""
        out.append(f"<code>{a:%H:%M} – {b:%H:%M}</code>{mark}")
    return "\n".join(out)


@dp.message(Command("weather"))
async def cmd_weather(m: Message) -> None:
    if not SCHEDULE["night"]:
        await m.answer(
            "Расписание недоступно.\n"
            f"<i>{LAST_ERROR or 'источник ещё не опрошен'}</i>"
        )
        return
    t = now()
    await m.answer(f"{_phase('night', t)}\n\n{_phase('rain', t)}")


@dp.message(Command("night"))
async def cmd_night(m: Message) -> None:
    await m.answer("\U0001F319  <b>Ночи</b>\n\n" + _list("night"))


@dp.message(Command("rain"))
async def cmd_rain(m: Message) -> None:
    await m.answer("\U0001F327  <b>Дожди</b>\n\n" + _list("rain"))


@dp.message(Command("status"))
async def cmd_status(m: Message) -> None:
    if LAST_OK:
        gap = int((now() - LAST_OK).total_seconds() // 60)
        ago = "только что" if gap < 1 else f"{left(now() - LAST_OK)} назад"
        fresh = f"{LAST_OK:%d.%m в %H:%M}, {ago}"
    else:
        fresh = "ещё ни разу"
    n, r = len(SCHEDULE["night"]), len(SCHEDULE["rain"])
    text = (
        "<b>Состояние</b>\n\n"
        f"Версия бота — {VERSION}\n"
        "Источник — gearbook.lol\n"
        f"Обновлено — {fresh}\n"
        f"В расписании — {n} {plural(n, 'ночь', 'ночи', 'ночей')}, "
        f"{r} {plural(r, 'дождь', 'дождя', 'дождей')}\n"
    )
    if CFG.get("discord", {}).get("channel_id"):
        if not DISCORD_TOKEN:
            d = "токен не задан"
        elif DISCORD_ERROR:
            d = DISCORD_ERROR
        else:
            d = "слежу" if DISCORD_LAST else "ещё не опрошен"
        text += f"Discord — {d}\n"
    text += f"\n\u26A0 <i>{LAST_ERROR}</i>" if LAST_ERROR else "\nОшибок нет"
    await m.answer(text)


@dp.message(Command("id"))
async def cmd_id(m: Message) -> None:
    out = f"chat_id: <code>{m.chat.id}</code>"
    if m.message_thread_id:
        out += f"\nthread_id: <code>{m.message_thread_id}</code>"
    await m.answer(out)


# ---------------------------------------------------------------- запуск

async def main() -> None:
    await refresh()
    sched.add_job(refresh, "interval", minutes=CFG["refresh_minutes"], max_instances=1)
    sched.add_job(tick, "interval", seconds=30, max_instances=1)
    if CFG.get("discord", {}).get("channel_id") and DISCORD_TOKEN:
        await poll_discord()
        sched.add_job(poll_discord, "interval",
                      seconds=CFG["discord"].get("poll_seconds", 60), max_instances=1)
        log.info("discord: слежу за каналом %s", CFG["discord"]["channel_id"])
    sched.start()
    log.info("запущен, версия %s", VERSION)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
