import asyncio
import io
import os
import queue
import threading
import aiohttp
import discord
from flask import Flask

TOKEN_DINLEYICI = os.getenv("TOKEN_1")  # Ses Kaydedici / Alıcı bot token'ı
TOKEN_YAYINCI = os.getenv("TOKEN_2")    # Ses Verici / Yayıncı bot token'ı

# guild_id -> {"kuyruk": queue.Queue, "kaynak_vc": VoiceClient, "hedef_vc": VoiceClient}
sunucu_kopruleri = {}

# ==========================================
# RENDER KEEP-ALIVE WEB SUNUCUSU
# ==========================================
app = Flask(__name__)


@app.route("/")
def home():
    return "Coklu Sunucu Ses Koprusu Aktif!"


def run_web():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)


# ==========================================
# SES SINK & KAYNAK (SUNUCU KUYRUĞUNA ÖZEL)
# ==========================================
class SunucuSesSink(discord.sinks.Sink):
    def __init__(self, target_queue: queue.Queue):
        super().__init__()
        self.target_queue = target_queue

    def write(self, data, user):
        if not self.target_queue.full():
            self.target_queue.put(data)

    def cleanup(self):
        pass


class SunucuSesKaynagi(discord.AudioSource):
    def __init__(self, target_queue: queue.Queue):
        self.target_queue = target_queue

    def read(self):
        try:
            data = self.target_queue.get(timeout=0.5)
            if len(data) < 3840:
                data += b"\x00" * (3840 - len(data))
            return data[:3840]
        except queue.Empty:
            return b"\x00" * 3840

    def is_opus(self):
        return False


# ==========================================
# İKİ BOT İSTEMCİSİ
# ==========================================
intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot_dinleyici = discord.Bot(intents=intents)
bot_yayinci = discord.Bot(intents=intents)


async def kopru_kapat(guild_id: int):
    kopru = sunucu_kopruleri.pop(guild_id, None)
    if not kopru:
        return
    kaynak_vc = kopru.get("kaynak_vc")
    hedef_vc = kopru.get("hedef_vc")
    if kaynak_vc and kaynak_vc.is_connected():
        try:
            kaynak_vc.stop_recording()
        except Exception:
            pass
        await kaynak_vc.disconnect()
    if hedef_vc and hedef_vc.is_connected():
        if hedef_vc.is_playing():
            hedef_vc.stop()
        await hedef_vc.disconnect()


@bot_dinleyici.slash_command(name="kopru-ac", description="Bu sunucuda iki ses kanalı arasında canlı köprü açar.")
async def kopru_ac(
    ctx: discord.ApplicationContext,
    kaynak_kanal: discord.VoiceChannel,
    hedef_kanal: discord.VoiceChannel,
):
    await ctx.defer()
    guild = ctx.guild
    if guild is None:
        await ctx.respond("Bu komut yalnızca sunucularda kullanılabilir.", ephemeral=True)
        return

    if kaynak_kanal.id == hedef_kanal.id:
        await ctx.respond("Kaynak ve hedef kanal aynı olamaz.", ephemeral=True)
        return

    await kopru_kapat(guild.id)

    yayinci_guild = bot_yayinci.get_guild(guild.id)
    if yayinci_guild is None:
        await ctx.respond("İkinci bot (Ses Verici) bu sunucuda bulunamadı.", ephemeral=True)
        return

    yayinci_hedef = yayinci_guild.get_channel(hedef_kanal.id)
    if not isinstance(yayinci_hedef, discord.VoiceChannel):
        await ctx.respond("Hedef ses kanalına ikinci bot erişemedi.", ephemeral=True)
        return

    kuyruk = queue.Queue(maxsize=500)
    kaynak_vc = await kaynak_kanal.connect()
    hedef_vc = await yayinci_hedef.connect()

    kaynak_vc.start_recording(SunucuSesSink(kuyruk), lambda sink, *args: None)
    if not hedef_vc.is_playing():
        hedef_vc.play(SunucuSesKaynagi(kuyruk))

    sunucu_kopruleri[guild.id] = {
        "kuyruk": kuyruk,
        "kaynak_vc": kaynak_vc,
        "hedef_vc": hedef_vc,
    }

    await ctx.respond(
        f"Köprü açıldı: **{kaynak_kanal.name}** (Ses Kaydedici) -> **{hedef_kanal.name}** (Ses Verici)."
    )


@bot_dinleyici.slash_command(name="kopru-kapat", description="Bu sunucudaki aktif ses köprüsünü kapatır.")
async def kopru_kapat_cmd(ctx: discord.ApplicationContext):
    if ctx.guild is None:
        return
    await kopru_kapat(ctx.guild.id)
    await ctx.respond("Bu sunucudaki ses köprüsü kapatıldı.")


@bot_dinleyici.slash_command(
    name="bot-profil",
    description="Botların bu sunucudaki adını veya global profilini günceller.",
)
async def bot_profil(
    ctx: discord.ApplicationContext,
    hedef_bot: discord.Option(str, "Hangi bot?", choices=["dinleyici", "yayinci"]),
    sunucu_adi: discord.Option(str, "Bu sunucudaki görünen ad", required=False, default=None),
    global_ad: discord.Option(str, "Botun genel kullanıcı adı (saatte max 2)", required=False, default=None),
    avatar_url: discord.Option(str, "Yeni profil resmi URL'si", required=False, default=None),
):
    await ctx.defer(ephemeral=True)
    aktif_bot = bot_dinleyici if hedef_bot == "dinleyici" else bot_yayinci

    if sunucu_adi and ctx.guild:
        me = ctx.guild.get_member(aktif_bot.user.id)
        if me:
            await me.edit(nick=sunucu_adi)

    if global_ad:
        await aktif_bot.user.edit(username=global_ad)

    if avatar_url:
        async with aiohttp.ClientSession() as session:
            async with session.get(avatar_url) as resp:
                if resp.status == 200:
                    img_bytes = await resp.read()
                    await aktif_bot.user.edit(avatar=img_bytes)
                else:
                    await ctx.respond("Avatar görseli indirilemedi.", ephemeral=True)
                    return

    await ctx.respond("Profil ayarları güncellendi.", ephemeral=True)


@bot_dinleyici.event
async def on_ready():
    print(f"[Dinleyici] Aktif: {bot_dinleyici.user}")


@bot_yayinci.event
async def on_ready():
    print(f"[Yayıncı] Aktif: {bot_yayinci.user}")


async def main():
    if not TOKEN_DINLEYICI or not TOKEN_YAYINCI:
        raise ValueError("TOKEN_1 ve TOKEN_2 ortam değişkenleri tanımlanmalı!")
    await asyncio.gather(
        bot_dinleyici.start(TOKEN_DINLEYICI),
        bot_yayinci.start(TOKEN_YAYINCI),
    )


if __name__ == "__main__":
    threading.Thread(target=run_web, daemon=True).start()
    asyncio.run(main())
