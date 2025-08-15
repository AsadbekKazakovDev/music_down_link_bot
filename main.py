import os
import asyncio
import tempfile
from pathlib import Path
import time
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
from urllib.parse import urljoin

from telegram import Update
from telegram.ext import ApplicationBuilder, MessageHandler, filters, ContextTypes

# Selenium imports
from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager

# ---------------- CONFIG ----------------
BOT_TOKEN = "8266969352:AAGOZ8bpunWThUr5bCiZ5kbeGdhi5VL3_2E"
# Timeout sozlamalari
CONNECT_TIMEOUT = 10   # TCP connect timeout (sekundlarda)
READ_TIMEOUT = 120     # read timeout (sekundlarda) — katta fayllar uchun oshiring
DOWNLOAD_CHUNK = 8192  # bytes
# ----------------------------------------

# Global requests session with retries
session = requests.Session()
retries = Retry(total=3, backoff_factor=1,
                status_forcelist=(429, 500, 502, 503, 504),
                allowed_methods=frozenset(["GET", "POST"]))
adapter = HTTPAdapter(max_retries=retries)
session.mount("https://", adapter)
session.mount("http://", adapter)
session.headers.update({"User-Agent": "Mozilla/5.0 (compatible; MP3Bot/1.0)"})

# ---------- Helper: fast HTML extraction ----------
def extract_mp3_link_fast(url: str):
    try:
        r = session.get(url, timeout=(CONNECT_TIMEOUT, 8))  # quick read timeout
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")

        # <a href="...mp3">
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().endswith(".mp3"):
                return urljoin(url, href)

        # <source src="...mp3"> yoki <audio src="...mp3">
        source = soup.find("source", src=True)
        if source and source["src"].lower().endswith(".mp3"):
            return urljoin(url, source["src"])
        audio = soup.find("audio", src=True)
        if audio and audio["src"].lower().endswith(".mp3"):
            return urljoin(url, audio["src"])

    except Exception:
        return None
    return None

# ---------- Helper: Selenium extraction (fallback) ----------
def extract_mp3_link_slow(url: str, wait_seconds: int = 6):
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")

    # ChromeDriver avtomatik o'rnatish (webdriver-manager)
    service = Service(ChromeDriverManager().install())
    driver = webdriver.Chrome(service=service, options=chrome_options)
    try:
        driver.get(url)
        try:
            WebDriverWait(driver, wait_seconds).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
        except Exception:
            pass
        html = driver.page_source
        soup = BeautifulSoup(html, "html.parser")

        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if href.lower().endswith(".mp3"):
                return urljoin(url, href)

        source = soup.find("source", src=True)
        if source and source["src"].lower().endswith(".mp3"):
            return urljoin(url, source["src"])
        audio = soup.find("audio", src=True)
        if audio and audio["src"].lower().endswith(".mp3"):
            return urljoin(url, audio["src"])

        # fallback: agar .mp3 yozuvi sahifada bo'lsa, regex orqali absolute link topishga urin
        text = html
        import re
        m = re.search(r"(https?://[^\s'\"<>]+\.mp3)", text)
        if m:
            return m.group(1)
        m2 = re.search(r"(['\"])\/([^'\"]+?\.mp3)\1", text)
        if m2:
            return urljoin(url, "/" + m2.group(2))

    finally:
        driver.quit()
    return None

# ---------- Blocking worker: extract + download ----------
def blocking_extract_and_download(url: str, tmpdir: str):
    """
    1) Topadi (fast -> slow)
    2) Yuklab oladi stream bilan va lokal faylni qaytaradi
    """
    mp3_link = extract_mp3_link_fast(url)
    if not mp3_link:
        mp3_link = extract_mp3_link_slow(url)
    if not mp3_link:
        raise RuntimeError("MP3 link topilmadi.")

    # Yuklab olish
    local_name = mp3_link.split("/")[-1].split("?")[0]
    local_path = Path(tmpdir) / local_name

    with session.get(mp3_link, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        with open(local_path, "wb") as f:
            downloaded = 0
            for chunk in r.iter_content(chunk_size=DOWNLOAD_CHUNK):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
    return mp3_link, str(local_path)

# ---------- Telegram handler (async) ----------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    # Ajratilgan linklar (har safar satr bo'yicha yoki bo'shliq bo'yicha)
    words = text.split()
    urls = [w for w in words if w.startswith("http://") or w.startswith("https://")]
    if not urls:
        await update.message.reply_text("🔗 Iltimos, bir yoki bir nechta sahifa/havolani yuboring.")
        return

    info_msg = await update.message.reply_text(f"⏳ {len(urls)} ta link bo'yicha MP3 qidirilmoqda...")

    # Temp papka ichida ishlaymiz
    with tempfile.TemporaryDirectory() as td:
        loop = asyncio.get_running_loop()
        for i, url in enumerate(urls, start=1):
            status_msg = await update.message.reply_text(f"🔎 ({i}/{len(urls)}) Qidirilmoqda: {url}")

            try:
                # Blocking ishni thread executor ga tashlaymiz
                mp3_link, local_file = await loop.run_in_executor(None, blocking_extract_and_download, url, td)

                await status_msg.edit_text(f"🎵 MP3 topildi:\n{mp3_link}\nYuklanmoqda va yuborilmoqda...")

                # Yuborish (fayl obyekt sifatida)
                with open(local_file, "rb") as f:
                    await context.bot.send_audio(chat_id=update.effective_chat.id, audio=f)

                # fayl avtomatik temp papkadan o'chadi calling konteksdan keyin
                await status_msg.edit_text(f"✅ Yuklab olindi va yuborildi: {os.path.basename(local_file)}")
            except Exception as e:
                await status_msg.edit_text(f"❌ Xatolik {url} : {e}")

    await info_msg.edit_text("Barcha linklar qayta ishlandi.")

# ---------- Main ----------
if __name__ == "__main__":
    if not BOT_TOKEN or BOT_TOKEN.startswith("YOUR"):
        raise SystemExit("Iltimos BOT_TOKEN ni toʻldiring.")
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    print("Bot ishga tushdi — tayyor.")
    app.run_polling()
