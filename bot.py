import asyncio
import os
import queue
import threading
import discord
from discord.ext import commands
from flask import Flask

# ==========================================
# AYARLAR (Render Environment Variables)
# ==========================================
TOKEN_DINLEYICI = os.getenv("TOKEN_1")  # 1. Bot (Sesi alan bot)
TOKEN_YAYINCI = os.getenv("TOKEN_2")    # 2. Bot (Sesi çalan bot)

KAYNAK_KANAL_ID = int(os.getenv("KAYNAK_KANAL_ID", "0"))  # Dinlenecek kanal ID
HEDEF_KANAL_ID = int(os.getenv("HEDEF_KANAL_ID", "0"))    # Sesin iletileceği kanal ID

# İki bot arasında paylaşılan canlı ses kuyruğu (RAM)
ses_kuyrugu = queue.Queue(maxsize=500)

# ==========================================
# RENDER İÇİN WEB SUNUCUSU (Keep-Alive)
# ==========================================
app = Flask(__name__)


@app.route("/")
def home():
    return "Ses Koprusu Aktif!"


def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)


# ==========================================
# ÖZEL SES YAKALAYICI (SINK) & SES KAYNAĞI
# ==========================================
class CanliSesSink(discord.sinks.Sink):
    """Kaynak kanaldaki ses paketlerini yakalayıp kuyruğa ekler."""

    def write(self, data, user):
        # data: 20ms'lik ham PCM ses verisi (48kHz, 16-bit, stereo -> 3840 byte)
        if not ses_kuyrugu.full():
            ses_kuyrugu.put(data)

    def cleanup(self):
        pass


class CanliSesKaynagi(discord.AudioSource):
    """Kuyruktaki ses paketlerini alıp 2. botun kanalında çalar."""

    def read(self):
        try:
            data = ses_kuyrugu.get(timeout=0.5)
            if len(data) < 3840:
                data += b"\x00" * (3840 - len(data))
            return data[:3840]
        except queue.Empty:
            # Ses yoksa bağlantı kopmaması için 20ms sessizlik gönder
            return b"\x00" * 3840

    def is_opus(self):
        return False


# ==========================================
# 1. BOT: DİNLEYİCİ (KAYNAK KANAL)
# ==========================================
intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot_dinleyici = commands.Bot(command_prefix="!d_", intents=intents)


@bot_dinleyici.event
async def on_ready():
    print(f"[1. Bot - Dinleyici] Hazır: {bot_dinleyici.user}")
    kanal = bot_dinleyici.get_channel(KAYNAK_KANAL_ID)
    if kanal and isinstance(kanal, discord.VoiceChannel):
        vc = await kanal.connect()
        vc.start_recording(CanliSesSink(), lambda sink, *args: None)
        print(f"[1. Bot] '{kanal.name}' kanalından ses aktarımı başlatıldı.")
    else:
        print("[HATA] Kaynak ses kanalı bulunamadı veya ID hatalı!")


# ==========================================
# 2. BOT: YAYINCI (HEDEF KANAL)
# ==========================================
bot_yayinci = commands.Bot(command_prefix="!y_", intents=intents)


@bot_yayinci.event
async def on_ready():
    print(f"[2. Bot - Yayıncı] Hazır: {bot_yayinci.user}")
    kanal = bot_yayinci.get_channel(HEDEF_KANAL_ID)
    if kanal and isinstance(kanal, discord.VoiceChannel):
        vc = await kanal.connect()
        if not vc.is_playing():
            vc.play(CanliSesKaynagi())
        print(f"[2. Bot] '{kanal.name}' kanalına canlı yayın başlatıldı.")
    else:
        print("[HATA] Hedef ses kanalı bulunamadı veya ID hatalı!")


# ==========================================
# İKİ BOTU AYNI ANDA BAŞLATMA
# ==========================================
async def main():
    if not TOKEN_DINLEYICI or not TOKEN_YAYINCI:
        raise ValueError("Lütfen TOKEN_1 ve TOKEN_2 ortam değişkenlerini ayarlayın!")

    await asyncio.gather(
        bot_dinleyici.start(TOKEN_DINLEYICI),
        bot_yayinci.start(TOKEN_YAYINCI),
    )


if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
