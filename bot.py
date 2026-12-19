import asyncio
import csv
import html
import io
import logging
import os
import sqlite3
from urllib.parse import quote, urlparse

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()}

PER_BATCH = 15

CITIES = [
    "Алматы", "Астана", "Шымкент", "Караганда", "Актобе", "Тараз",
    "Павлодар", "Усть-Каменогорск", "Семей", "Атырау", "Костанай",
    "Кызылорда", "Уральск", "Петропавловск", "Актау", "Темиртау",
]

NOT_REAL_SITES = (
    "instagram.com", "facebook.com", "fb.com", "vk.com", "t.me", "telegram.me",
    "wa.me", "whatsapp.com", "tiktok.com", "2gis.kz", "2gis.com", "linktr.ee",
    "taplink.cc", "taplink.at", "google.com", "goo.gl", "yandex.kz", "yandex.ru",
    "tripadvisor.com", "foursquare.com",
)

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]

# ---------- БД ----------
db = sqlite3.connect("seen.db")
db.execute("CREATE TABLE IF NOT EXISTS seen (user_id INT, place_id TEXT, PRIMARY KEY(user_id, place_id))")
db.commit()


def is_seen(uid: int, pid: str) -> bool:
    return db.execute("SELECT 1 FROM seen WHERE user_id=? AND place_id=?", (uid, pid)).fetchone() is not None


def mark_seen(uid: int, pid: str) -> None:
    db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (uid, pid))
    db.commit()


# ---------- Поиск через OpenStreetMap ----------
async def overpass(city: str) -> list[dict]:
    safe = city.replace('"', "").replace("\\", "")
    query = f"""
    [out:json][timeout:90];
    area["boundary"="administrative"]["name"="{safe}"]->.a;
    (
      nwr["amenity"="cafe"](area.a);
      nwr["shop"="coffee"](area.a);
      nwr["cuisine"="coffee_shop"](area.a);
    );
    out center tags;
    """
    last_err = None
    async with httpx.AsyncClient(timeout=120, headers={"User-Agent": "coffee-leads-bot/1.0"}) as client:
        for url in OVERPASS_URLS:
            try:
                r = await client.post(url, data={"data": query})
                r.raise_for_status()
                return r.json().get("elements", [])
            except Exception as e:  # пробуем следующее зеркало
                last_err = e
                logging.warning("Overpass %s failed: %s", url, e)
    raise last_err


def normalize(el: dict, city: str) -> dict | None:
    t = el.get("tags", {})
    name = t.get("name") or t.get("name:ru")
    if not name:
        return None

    site = t.get("website") or t.get("contact:website") or t.get("url")
    has_social = any(t.get(k) for k in (
        "contact:instagram", "contact:facebook", "contact:vk", "contact:telegram", "contact:tiktok"))

    if site:
        host = urlparse(site if "//" in site else "http://" + site).netloc.lower().removeprefix("www.")
        if any(host == d or host.endswith("." + d) for d in NOT_REAL_SITES):
            reason = f"только соцсеть/ссылка: {host}"
        else:
            return None  # настоящий сайт есть
    elif has_social:
        reason = "только соцсеть"
    else:
        reason = "нет сайта в OSM"

    lat = el.get("lat") or el.get("center", {}).get("lat")
    lon = el.get("lon") or el.get("center", {}).get("lon")
    street = " ".join(x for x in (t.get("addr:street"), t.get("addr:housenumber")) if x)
    address = t.get("addr:full") or ", ".join(x for x in (city, street) if x)

    return {
        "id": f"{el['type']}{el['id']}",
        "name": name,
        "address": address,
        "phone": t.get("phone") or t.get("contact:phone") or "",
        "reason": reason,
        "map": f"https://www.google.com/maps/search/?api=1&query={lat},{lon}" if lat and lon else "",
        "gis": f"https://2gis.kz/search/{quote(name + ' ' + city)}",
    }


async def find_leads(city: str) -> tuple[int, list[dict]]:
    elements = await overpass(city)
    leads = [x for x in (normalize(e, city) for e in elements) if x]
    # Сначала те, у кого есть телефон: их проще продать
    leads.sort(key=lambda p: (not p["phone"], p["name"]))
    return len(elements), leads


def format_lead(p: dict) -> str:
    lines = [f"☕ <b>{html.escape(p['name'])}</b>"]
    lines.append(f"📍 {html.escape(p['address'])}")
    lines.append(f"📞 {html.escape(p['phone'])}" if p["phone"] else "📞 телефона нет, ищи в 2GIS")
    lines.append(f"🌐 {html.escape(p['reason'])}")
    links = []
    if p["map"]:
        links.append(f"<a href=\"{p['map']}\">Карта</a>")
    links.append(f"<a href=\"{p['gis']}\">Проверить в 2GIS</a>")
    lines.append(" · ".join(links))
    return "\n".join(lines)


def to_csv(leads: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Название", "Адрес", "Телефон", "Сайт", "Карта", "2GIS"])
    for p in leads:
        w.writerow([p["name"], p["address"], p["phone"], p["reason"], p["map"], p["gis"]])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


# ---------- Telegram ----------
dp = Dispatcher()


def allowed(uid: int) -> bool:
    return not ALLOWED or uid in ALLOWED


def cities_kb() -> InlineKeyboardMarkup:
    rows = [CITIES[i:i + 2] for i in range(0, len(CITIES), 2)]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c, callback_data=f"city:{c}") for c in row] for row in rows
    ])


@dp.message(CommandStart())
async def start(m: Message):
    if not allowed(m.from_user.id):
        return await m.answer("Нет доступа.")
    await m.answer(
        "Привет! Я ищу кофейни Казахстана без сайта (данные OpenStreetMap).\n\n"
        "Выбери город кнопкой или напиши его название.\n"
        "/reset — сбросить историю показанных заведений",
        reply_markup=cities_kb(),
    )


@dp.message(Command("reset"))
async def reset(m: Message):
    db.execute("DELETE FROM seen WHERE user_id=?", (m.from_user.id,))
    db.commit()
    await m.answer("История сброшена.")


async def run_search(target: Message, uid: int, city: str):
    status = await target.answer(f"🔎 Ищу кофейни в городе {html.escape(city)} (до минуты)…")
    try:
        total, leads = await find_leads(city)
    except Exception as e:
        logging.exception("Overpass error")
        return await status.edit_text(f"Сервер OpenStreetMap сейчас не отвечает, попробуй через пару минут.\n{e}")
    if total == 0:
        return await status.edit_text(
            f"В OpenStreetMap не нашёл кафе по городу «{html.escape(city)}». "
            "Проверь написание (по-русски, как на карте)."
        )
    fresh = [p for p in leads if not is_seen(uid, p["id"])]
    if not fresh:
        return await status.edit_text("Новых кофеен без сайта больше нет. Попробуй другой город или /reset.")
    batch = fresh[:PER_BATCH]
    await status.edit_text(
        f"Всего кафе в OSM: {total}. Без сайта: {len(leads)}, новых: {len(fresh)}. Показываю {len(batch)}:"
    )
    for p in batch:
        await target.answer(format_lead(p), parse_mode="HTML", disable_web_page_preview=True)
        mark_seen(uid, p["id"])
        await asyncio.sleep(0.3)
    await target.answer_document(
        BufferedInputFile(to_csv(batch), filename=f"coffee_{city}.csv"), caption="Эта пачка в CSV"
    )
    if len(fresh) > len(batch):
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=f"Ещё из {city} ({len(fresh) - len(batch)})", callback_data=f"city:{city}")]
        ])
        await target.answer("Показать следующие?", reply_markup=kb)


@dp.callback_query(F.data.startswith("city:"))
async def on_city(cb: CallbackQuery):
    if not allowed(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)
    await cb.answer()
    await run_search(cb.message, cb.from_user.id, cb.data.split(":", 1)[1])


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    if not allowed(m.from_user.id):
        return
    await run_search(m, m.from_user.id, m.text.strip()[:50])


async def main():
    await dp.start_polling(Bot(BOT_TOKEN))


if __name__ == "__main__":
    asyncio.run(main())
