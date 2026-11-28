import asyncio
import os
import threading
import traceback
import discord
from discord.ext import commands
from flask import Flask

# --- FLASK WEB SUNUCUSU (UptimeRobot için) ---
app = Flask(__name__)

@app.route("/")
def home():
    return "Coklu Sunucu Ses Koprusu Aktif!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

# --- TOKENLER ---
TOKEN_1 = os.environ.get("TOKEN_1")  # Dinleyici / Alıcı bot
TOKEN_2 = os.environ.get("TOKEN_2")  # Yayıncı / Verici bot

intents = discord.Intents.default()
intents.voice_states = True
intents.guilds = True

bot_alici = commands.Bot(command_prefix="!", intents=intents)
bot_verici = commands.Bot(command_prefix="!", intents=intents)

# Aktif köprüleri geçici tutmak için (kalıcı değil, ram üzerinde)
aktif_kopruler = {}


class KopruKontrolView(discord.ui.View):
    def __init__(self, alici_kanal_id: int, verici_kanal_id: int, sunucu_id: int):
        super().__init__(timeout=300)
        self.alici_kanal_id = alici_kanal_id
        self.verici_kanal_id = verici_kanal_id
        self.sunucu_id = sunucu_id

    @discord.ui.select(
        placeholder="Yönlendirme / Bot Eşleşme Menüsü Seç...",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(
                label="Alıcı -> Verici (Standart)",
                description="Alıcı bot kaynak odada dinler, Verici bot hedef odada yaymlar",
                value="normal",
            ),
            discord.SelectOption(
                label="Ters Eşleşme (ID'leri Yer Değiştir)",
                description="Girilen iki kanal ID'sinin yerini değiştirip bağlar",
                value="swap",
            ),
            discord.SelectOption(
                label="Köprüyü Kapat & Odalardan Çık",
                description="Aktif bağlantıyı sonlandırır",
                value="stop",
            ),
        ],
    )
    async def menu_sec(self, select: discord.ui.Select, interaction: discord.Interaction):
        secim = select.values[0]

        if secim == "swap":
            self.alici_kanal_id, self.verici_kanal_id = self.verici_kanal_id, self.alici_kanal_id
            embed = discord.Embed(
                title="🔄 Kanal ID'leri Yer Değiştirildi",
                color=discord.Color.blurple(),
            )
            embed.add_field(name="📥 Alıcı Bot Kanal ID", value=f"`{self.alici_kanal_id}`", inline=True)
            embed.add_field(name="📤 Verici Bot Kanal ID", value=f"`{self.verici_kanal_id}`", inline=True)
            await interaction.response.edit_message(embed=embed, view=self)
            return

        if secim == "stop":
            for b in (bot_alici, bot_verici):
                guild = b.get_guild(self.sunucu_id)
                if guild and guild.voice_client:
                    fut = asyncio.run_coroutine_threadsafe(
                        guild.voice_client.disconnect(force=True), b.loop
                    )
                    fut.result(timeout=15)
            aktif_kopruler.pop(self.sunucu_id, None)
            await interaction.response.edit_message(
                content="🛑 Köprü kapatıldı ve botlar ses kanallarından ayrıldı.",
                embed=None,
                view=None,
            )
            return

        # secim == "normal" -> Botları sırayla ilgili odaya bağla
        await interaction.response.defer(ephemeral=True)

        guild_alici = bot_alici.get_guild(self.sunucu_id)
        guild_verici = bot_verici.get_guild(self.sunucu_id)

        if not guild_alici or not guild_verici:
            await interaction.followup.send(
                "❌ İki bot da bu sunucuda bulunamadı. Botların sunucuya eklendiğinden emin ol.",
                ephemeral=True,
            )
            return

        alici_kanal = guild_alici.get_channel(self.alici_kanal_id)
        verici_kanal = guild_verici.get_channel(self.verici_kanal_id)

        if not isinstance(alici_kanal, discord.VoiceChannel) or not isinstance(verici_kanal, discord.VoiceChannel):
            await interaction.followup.send(
                "❌ Girilen ID'lerden biri geçerli bir ses kanalı ID'si değil veya bot kanalı göremiyor.",
                ephemeral=True,
            )
            return

        async def _bagla_bot(bot_inst: commands.Bot, guild_inst: discord.Guild, kanal: discord.VoiceChannel, etiket: str):
            try:
                if guild_inst.voice_client:
                    if guild_inst.voice_client.channel and guild_inst.voice_client.channel.id == kanal.id:
                        return
                    await guild_inst.voice_client.disconnect(force=True)
                await kanal.connect(timeout=20.0, reconnect=True)
            except Exception as exc:
                print(f"[SES BAGLANTI HATA - {etiket}] {type(exc).__name__}: {exc}", flush=True)
                traceback.print_exc()
                raise

        try:
            fut_alici = asyncio.run_coroutine_threadsafe(
                _bagla_bot(bot_alici, guild_alici, alici_kanal, "ALICI"), bot_alici.loop
            )
            fut_alici.result(timeout=25)

            fut_verici = asyncio.run_coroutine_threadsafe(
                _bagla_bot(bot_verici, guild_verici, verici_kanal, "VERICI"), bot_verici.loop
            )
            fut_verici.result(timeout=25)

            aktif_kopruler[self.sunucu_id] = (self.alici_kanal_id, self.verici_kanal_id)

            onay_embed = discord.Embed(
                title="✅ Ses Köprüsü Bağlandı",
                description="Seçilen kanal ID'leri üzerinden bağlantı kuruldu.",
                color=discord.Color.green(),
            )
            onay_embed.add_field(name="📥 Alıcı Bot Kanalı", value=f"{alici_kanal.mention} (`{alici_kanal.id}`)", inline=False)
            onay_embed.add_field(name="📤 Verici Bot Kanalı", value=f"{verici_kanal.mention} (`{verici_kanal.id}`)", inline=False)

            await interaction.followup.send(embed=onay_embed, ephemeral=True)

        except Exception as e:
            hata_detay = f"{type(e).__name__}: {repr(e)}"
            print(f"[KOPRU HATA] {hata_detay}", flush=True)
            await interaction.followup.send(f"⚠️ Bağlantı sırasında hata oluştu: `{hata_detay}`", ephemeral=True)


class KopruModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Ses Köprüsü Kanal ID Girişi")

        self.alici_input = discord.ui.InputText(
            label="Alıcı botun kanal ID'si",
            placeholder="Örn: 123456789012345678",
            style=discord.InputTextStyle.short,
            required=True,
        )
        self.verici_input = discord.ui.InputText(
            label="Verici botun kanal ID'si",
            placeholder="Örn: 987654321098765432",
            style=discord.InputTextStyle.short,
            required=True,
        )

        self.add_item(self.alici_input)
        self.add_item(self.verici_input)

    async def callback(self, interaction: discord.Interaction):
        alici_raw = self.alici_input.value.strip()
        verici_raw = self.verici_input.value.strip()

        if not (alici_raw.isdigit() and verici_raw.isdigit()):
            await interaction.response.send_message(
                "❌ Kanal ID'leri sadece rakamlardan oluşmalıdır. Tekrar `/kopru-ac` yazıp dene.",
                ephemeral=True,
            )
            return

        alici_id = int(alici_raw)
        verici_id = int(verici_raw)

        menu_embed = discord.Embed(
            title="🎛️ Köprü Kontrol Menüsü",
            description="Aşağıdaki menüden eşleşmeyi kontrol edip bağlantıyı başlatabilir veya kapatabilirsin.",
            color=discord.Color.gold(),
        )
        menu_embed.add_field(name="📥 Alıcı botun kanal ID'si", value=f"`{alici_id}`", inline=True)
        menu_embed.add_field(name="📤 Verici botun kanal ID'si", value=f"`{verici_id}`", inline=True)

        view = KopruKontrolView(
            alici_kanal_id=alici_id,
            verici_kanal_id=verici_id,
            sunucu_id=interaction.guild_id,
        )
        await interaction.response.send_message(embed=menu_embed, view=view, ephemeral=True)


@bot_alici.slash_command(name="kopru-ac", description="Kanal ID'lerini girip köprü menüsünü açar")
async def kopru_ac(ctx: discord.ApplicationContext):
    await ctx.send_modal(KopruModal())


@bot_alici.event
async def on_ready():
    print(f"[Alıcı] Aktif: {bot_alici.user}", flush=True)


@bot_verici.event
async def on_ready():
    print(f"[Yayıncı] Aktif: {bot_verici.user}", flush=True)


def start_bot_in_thread(bot_inst: commands.Bot, token: str):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(bot_inst.start(token))


def main():
    threading.Thread(target=run_flask, daemon=True).start()

    threads = []
    if TOKEN_1:
        t1 = threading.Thread(target=start_bot_in_thread, args=(bot_alici, TOKEN_1), daemon=True)
        t1.start()
        threads.append(t1)
    if TOKEN_2:
        t2 = threading.Thread(target=start_bot_in_thread, args=(bot_verici, TOKEN_2), daemon=True)
        t2.start()
        threads.append(t2)

    for t in threads:
        t.join()


if __name__ == "__main__":
    main()
