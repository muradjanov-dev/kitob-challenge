"""Adminlarga yangiliklar — har bir NEWS_KEY bo'yicha faqat bir marta (entrypoint har deployda chaqiradi).

Claim Postgres jadvalida (kc_once): Redis tozalansa ham xabar qayta ketmaydi.
Yangi yangilik uchun NEWS_KEY va NEWS_TEXT ni almashtiring.
"""
import os
import urllib.parse
import urllib.request

from django.core.management.base import BaseCommand
from django.db import connection

NEWS_KEY = "admin-news-2026-12-22-hamyon-yashirildi"
NEWS_TEXT = (
    "📰 <b>Yangilik: so'mli hamyon yashirildi</b>\n\n"
    "Egasining qarori bilan pullik <b>so'mli hamyon</b> hammadan yashirildi — foydalanuvchilar uchun u "
    "xuddi olib tashlangandek. Hech narsa o'chirilmadi, balanslar va tarix bazada joyida.\n\n"
    "<b>Endi foydalanuvchilar ko'rmaydi:</b>\n"
    "• menyudagi «👛 Hamyon» tugmasi va /hamyon (bosilsa — asosiy menyu ochiladi);\n"
    "• qadalgan xabardagi hamyon balansi qatori;\n"
    "• do'kondagi so'mli mahsulot va auksionlar (yangi xarid/taklif qabul qilinmaydi);\n"
    "• AI quizda so'm bilan to'lash (faqat 🪙 Kitobcha);\n"
    "• «Kitobcha → hamyoncha» va ustozlik (so'mli) bandlari;\n"
    "• «15 000 so'm to'ldiring» reklamalari, eslatma va e'lonlardagi hamyon matnlari;\n"
    "• «Bot qanday ishlaydi?» — endi 2 sahifa, hamyon sahifasisiz.\n\n"
    "🪙 <b>Kitobcha avvalgidek ishlaydi.</b> Referal mukofoti endi so'm emas, <b>Kitobcha</b>da "
    "(500, 30-taklifdan keyin 1 000), yangi kelganlarga so'mli bonus berilmaydi.\n\n"
    "🧾 Avval yuborilgan to'lov cheklari adminlarga baribir keladi — tasdiqlash/rad etish ishlaydi.\n"
    "🧪 Hamyon testerlari hamyonni ko'rishda davom etadi.\n"
    "↩️ Qaytarish oson: <code>tgbot/services/wallet.py</code> → <code>HIDDEN = False</code>."
)


def _claim(key: str) -> bool:
    with connection.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS kc_once (key text PRIMARY KEY, at timestamptz DEFAULT now())")
        cur.execute("INSERT INTO kc_once (key) VALUES (%s) ON CONFLICT DO NOTHING RETURNING key", [key])
        return cur.fetchone() is not None


def _unclaim(key: str) -> None:
    with connection.cursor() as cur:
        cur.execute("DELETE FROM kc_once WHERE key = %s", [key])


class Command(BaseCommand):
    help = "Adminlarga yangilikni bir marta yuboradi."

    def handle(self, *args, **opts):
        token = os.environ.get("API_TOKEN")
        if not token:
            self.stdout.write("admin_news: API_TOKEN yo'q")
            return
        from tgbot.models import TelegramProfile
        ids = {str(a).strip() for a in os.environ.get("ADMINS", "").split(",") if str(a).strip()}
        ids |= {str(t) for t in TelegramProfile.objects.filter(is_admin=True).values_list("telegram_id", flat=True)}
        if not ids or not _claim(NEWS_KEY):
            self.stdout.write("admin_news: allaqachon yuborilgan yoki admin yo'q")
            return
        sent = 0
        for chat_id in sorted(ids):
            data = urllib.parse.urlencode({"chat_id": chat_id, "text": NEWS_TEXT, "parse_mode": "HTML",
                                           "disable_web_page_preview": "true"}).encode()
            try:
                urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=8).read()
                sent += 1
            except Exception as e:
                self.stdout.write(f"admin_news {chat_id}: {e}")
        if not sent:
            _unclaim(NEWS_KEY)   # hech kimga yetmadi — keyingi deployda yana urinadi
        self.stdout.write(f"admin_news: {sent}/{len(ids)} adminga yuborildi")
