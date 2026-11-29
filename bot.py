import asyncio
import os
import threading
import time
import traceback
import discord
from discord.ext import commands
from flask import Flask

try:
    from discord.ext import voice_recv
except Exception:
    voice_recv = None

# --- FLASK WEB SUNUCUSU (UptimeRobot için) ---
app = Flask(__name__)

@app.route("/")
def home():
    return "Coklu Sunucu Ses Koprusu Aktif!", 200

def run_flask():
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port, use_reloader=False)

# --- TOKENLER ---
TOKEN_1 = os.environ.get("TOKEN_1")  # Dinleyici / Alıcı bot
TOKEN_2 = os.environ.get("TOKEN_2")  # Yayıncı / Verici bot

intents = discord.Intents.default()
intents.voice_states = True
intents.guilds = True

ANA_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(ANA_LOOP)

bot_alici = commands.Bot(command_prefix="!", intents=intents, loop=ANA_LOOP)
bot_verici = commands.Bot(command_prefix="!", intents=intents, loop=ANA_LOOP)

aktif_kopruler = {}
ses_kuyruklari = {}


class KopruSesKaynagi(discord.AudioSource):
    """Alıcı bottan gelen PCM ses paketlerini kuyruktan okuyup verici bota aktarır."""

    def __init__(self, sunucu_id: int, loop: asyncio.AbstractEventLoop):
        super().__init__()
        self.sunucu_id = sunucu_id
        self.loop = loop
        self.kuyruk: asyncio.Queue[bytes] = asyncio.Queue(maxsize=300)
        self.tampon = bytearray()
        self.frame_boyutu = 3840  # 20ms stereo 48kHz 16-bit PCM
        self._paket_sayisi = 0
        self._son_log = 0.0

    def pcm_ekle(self, pcm_data: bytes):
        if not pcm_data:
            return
        self._paket_sayisi += 1
        now = time.monotonic()
        if now - self._son_log >= 3.0:
            self._son_log = now
            print(
                f"[SES AKIS - {self.sunucu_id}] Ses aktariliyor (paket={self._paket_sayisi}, kuyruk={self.kuyruk.qsize()})",
                flush=True,
            )
        try:
            fut = asyncio.run_coroutine_threadsafe(self._kuyruga_koy(pcm_data), self.loop)
            fut.result(timeout=0.03)
        except Exception:
            pass

    async def _kuyruga_koy(self, pcm_data: bytes):
        if self.kuyruk.full():
            try:
                self.kuyruk.get_nowait()
            except asyncio.QueueEmpty:
                pass
        await self.kuyruk.put(pcm_data)

    def read(self) -> bytes:
        while len(self.tampon) < self.frame_boyutu:
            try:
                fut = asyncio.run_coroutine_threadsafe(self.kuyruk.get(), self.loop)
                parca = fut.result(timeout=0.02)
                if parca:
                    self.tampon.extend(parca)
            except Exception:
                return b"\x00" * self.frame_boyutu

        cikti = bytes(self.tampon[: self.frame_boyutu])
        del self.tampon[: self.frame_boyutu]
        return cikti

    def is_opus(self) -> bool:
        return False

    def cleanup(self):
        self.tampon.clear()


if voice_recv is not None:
    class KopruDinleyiciSink(voice_recv.AudioSink):
        """Alıcı ses odasında konuşan kullanıcıların sesini yakalar."""

        def __init__(self, kaynak: KopruSesKaynagi, alici_bot_id: int | None, sunucu_id: int):
            super().__init__()
            self.kaynak = kaynak
            self.alici_bot_id = alici_bot_id
            self.sunucu_id = sunucu_id
            self._paket_sayac = 0

        def wants_opus(self) -> bool:
            return False

        def write(self, user, data):
            self._paket_sayac += 1
            if self._paket_sayac in (1, 25, 100) or self._paket_sayac % 250 == 0:
                pcm = getattr(data, "pcm", None)
                opus = getattr(data, "opus", None)
                print(
                    f"[SINK TANI - {self.sunucu_id}] paket=#{self._paket_sayac} user={getattr(user, 'name', user)} bot={getattr(user, 'bot', None)} pcm_len={len(pcm) if pcm else 0} opus_len={len(opus) if opus else 0}",
                    flush=True,
                )

            if not user or getattr(user, "bot", False):
                return
            user_id = getattr(user, "id", None)
            if self.alici_bot_id and user_id == self.alici_bot_id:
                return

            pcm = getattr(data, "pcm", None)
            if pcm:
                self.kaynak.pcm_ekle(pcm)

        def cleanup(self):
            pass


async def _ses_aktarimini_baslat(
    sunucu_id: int,
    vc_alici: discord.VoiceClient,
    vc_verici: discord.VoiceClient,
):
    """Mevcut bağlantıyı bozmadan dinleme ve verici oynatmayı başlatır."""
    eski_kaynak = ses_kuyruklari.pop(sunucu_id, None)
    if eski_kaynak:
        eski_kaynak.cleanup()

    kaynak = KopruSesKaynagi(sunucu_id=sunucu_id, loop=ANA_LOOP)
    ses_kuyruklari[sunucu_id] = kaynak

    try:
        if vc_verici and vc_verici.is_connected():
            if vc_verici.is_playing():
                vc_verici.stop()

            def _oynatma_bitti(err):
                if err:
                    print(f"[SES AKIS HATA - {sunucu_id}] Verici oynatma hatasi: {type(err).__name__}: {err}", flush=True)

            vc_verici.play(kaynak, after=_oynatma_bitti)
            print(f"[SES AKIS - {sunucu_id}] Verici oynatma hazir.", flush=True)
    except Exception as exc:
        print(f"[SES AKIS HATA - {sunucu_id}] Verici oynatma baslatilamadi: {type(exc).__name__}: {exc}", flush=True)

    if voice_recv is not None and hasattr(voice_recv, "VoiceRecvClient") and isinstance(vc_alici, voice_recv.VoiceRecvClient):
        try:
            if getattr(vc_alici, "is_listening", lambda: False)():
                vc_alici.stop_listening()
            sink = KopruDinleyiciSink(
                kaynak=kaynak,
                alici_bot_id=bot_alici.user.id if bot_alici.user else None,
                sunucu_id=sunucu_id,
            )
            vc_alici.listen(sink)
            print(f"[SES AKIS - {sunucu_id}] Alici ses dinleme aktif!", flush=True)
        except Exception as exc:
            print(f"[SES AKIS UYARI - {sunucu_id}] Dinleme baslatilamadi: {type(exc).__name__}: {exc}", flush=True)
    else:
        print(
            f"[SES AKIS BILGI - {sunucu_id}] VoiceRecvClient aktif degil (alici_vc={type(vc_alici).__name__}).",
            flush=True,
        )


async def _ses_aktarimini_durdur(sunucu_id: int):
    for b in (bot_alici, bot_verici):
        guild = b.get_guild(sunucu_id)
        if guild and guild.voice_client:
            vc = guild.voice_client
            if hasattr(vc, "is_listening") and vc.is_listening():
                try:
                    vc.stop_listening()
                except Exception:
                    pass
            if vc.is_playing():
                try:
                    vc.stop()
                except Exception:
                    pass

    kaynak = ses_kuyruklari.pop(sunucu_id, None)
    if kaynak:
        kaynak.cleanup()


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
                description="Alıcı bot kaynak odada, Verici bot hedef odada bağlanır",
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
        try:
            secim = select.values[0]
            print(f"[MENU SECIM - {self.sunucu_id}] secim={secim} alici={self.alici_kanal_id} verici={self.verici_kanal_id}", flush=True)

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
                await _ses_aktarimini_durdur(self.sunucu_id)
                for etiket, b in (("ALICI", bot_alici), ("VERICI", bot_verici)):
                    guild = b.get_guild(self.sunucu_id)
                    if guild and guild.voice_client:
                        print(f"[KOPRU KAPAT - {etiket}] Odadan cikiliyor...", flush=True)
                        await guild.voice_client.disconnect(force=True)
                aktif_kopruler.pop(self.sunucu_id, None)
                await interaction.response.edit_message(
                    content="🛑 Köprü kapatıldı ve botlar ses kanallarından ayrıldı.",
                    embed=None,
                    view=None,
                )
                return

            if not interaction.response.is_done():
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

            async def _bagla_tek_bot(
                guild_inst: discord.Guild,
                kanal: discord.VoiceChannel,
                etiket: str,
                dinleyici_mi: bool = False,
            ):
                print(f"[SES ADIM - {etiket}] Kanal {kanal.id} ({kanal.name}) kontrol ediliyor...", flush=True)
                if guild_inst.voice_client:
                    if guild_inst.voice_client.channel and guild_inst.voice_client.channel.id == kanal.id:
                        print(f"[SES ADIM - {etiket}] Zaten bu kanalda.", flush=True)
                        return guild_inst.voice_client
                    print(f"[SES ADIM - {etiket}] Mevcut ses baglantisi kapatiliyor...", flush=True)
                    await guild_inst.voice_client.disconnect(force=True)
                    await asyncio.sleep(0.8)

                print(f"[SES ADIM - {etiket}] kanal.connect() baslatiliyor...", flush=True)
                if dinleyici_mi and voice_recv is not None and hasattr(voice_recv, "VoiceRecvClient"):
                    try:
                        vc = await asyncio.wait_for(
                            kanal.connect(cls=voice_recv.VoiceRecvClient, timeout=20.0, reconnect=True),
                            timeout=21.0,
                        )
                        print(f"[SES ADIM - {etiket}] Baglandi (VoiceRecvClient)! is_connected={vc.is_connected()}", flush=True)
                        return vc
                    except Exception as exc:
                        print(
                            f"[SES ADIM UYARI - {etiket}] VoiceRecvClient baglanamadi ({type(exc).__name__}: {exc}), standart baglanti deneniyor...",
                            flush=True,
                        )

                vc = await asyncio.wait_for(
                    kanal.connect(timeout=20.0, reconnect=True),
                    timeout=21.0,
                )
                print(f"[SES ADIM - {etiket}] Baglandi! is_connected={vc.is_connected()}", flush=True)
                return vc

            try:
                vc_alici = await _bagla_tek_bot(guild_alici, alici_kanal, "ALICI", dinleyici_mi=True)
                await asyncio.sleep(1.2)
                vc_verici = await _bagla_tek_bot(guild_verici, verici_kanal, "VERICI", dinleyici_mi=False)

                if vc_alici and vc_verici:
                    await _ses_aktarimini_baslat(self.sunucu_id, vc_alici, vc_verici)

                aktif_kopruler[self.sunucu_id] = (self.alici_kanal_id, self.verici_kanal_id)

                onay_embed = discord.Embed(
                    title="✅ Ses Köprüsü Bağlandı",
                    description="Seçilen kanal ID'leri üzerinden bağlantı ve ses aktarımı kuruldu.",
                    color=discord.Color.green(),
                )
                onay_embed.add_field(name="📥 Alıcı Bot Kanalı", value=f"{alici_kanal.mention} (`{alici_kanal.id}`)", inline=False)
                onay_embed.add_field(name="📤 Verici Bot Kanalı", value=f"{verici_kanal.mention} (`{verici_kanal.id}`)", inline=False)

                await interaction.followup.send(embed=onay_embed, ephemeral=True)

            except asyncio.TimeoutError:
                print("[KOPRU HATA] kanal.connect() zaman asimina ugradi.", flush=True)
                await interaction.followup.send(
                    "⚠️ Bağlantı zaman aşımına uğradı (`kanal.connect` yanıt vermedi).",
                    ephemeral=True,
                )
            except Exception as e:
                hata_detay = f"{type(e).__name__}: {repr(e)}"
                print(f"[KOPRU HATA] {hata_detay}", flush=True)
                traceback.print_exc()
                try:
                    await interaction.followup.send(f"⚠️ Bağlantı sırasında hata oluştu: `{hata_detay}`", ephemeral=True)
                except Exception:
                    pass
        except Exception as menu_exc:
            print(f"[MENU CALLBACK HATA - {self.sunucu_id}] {type(menu_exc).__name__}: {menu_exc}", flush=True)
            traceback.print_exc()
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        f"⚠️ Menü işlenirken hata: `{type(menu_exc).__name__}: {menu_exc}`",
                        ephemeral=True,
                    )
                else:
                    await interaction.followup.send(
                        f"⚠️ Menü işlenirken hata: `{type(menu_exc).__name__}: {menu_exc}`",
                        ephemeral=True,
                    )
            except Exception:
                pass


class KopruModal(discord.ui.Modal, title="Ses Köprüsü Kanal ID Girişi"):
    alici_input = discord.ui.TextInput(
        label="Alıcı botun kanal ID'si",
        placeholder="Örn: 123456789012345678",
        style=discord.TextStyle.short,
        required=True,
    )
    verici_input = discord.ui.TextInput(
        label="Verici botun kanal ID'si",
        placeholder="Örn: 987654321098765432",
        style=discord.TextStyle.short,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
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


async def _kopru_ac_islemi(interaction: discord.Interaction):
    await interaction.response.send_modal(KopruModal())


if hasattr(bot_alici, "tree") and bot_alici.tree is not None:
    @bot_alici.tree.command(name="kopru-ac", description="Kanal ID'lerini girip köprü menüsünü açar")
    async def kopru_ac(interaction: discord.Interaction):
        await _kopru_ac_islemi(interaction)
else:
    @bot_alici.command(name="kopru-ac")
    async def kopru_ac_prefix(ctx):
        await _kopru_ac_islemi(ctx)


@bot_alici.event
async def on_ready():
    if hasattr(bot_alici, "tree") and bot_alici.tree is not None:
        try:
            await bot_alici.tree.sync()
            print("[KOMUT] /kopru-ac senkronize edildi.", flush=True)
        except Exception as exc:
            print(f"[KOMUT SYNC HATA] {type(exc).__name__}: {exc}", flush=True)
    print(f"[Alıcı] Aktif: {bot_alici.user}", flush=True)


@bot_verici.event
async def on_ready():
    print(f"[Yayıncı] Aktif: {bot_verici.user}", flush=True)


async def main():
    threading.Thread(target=run_flask, daemon=True).start()

    tasks = []
    if TOKEN_1:
        tasks.append(ANA_LOOP.create_task(bot_alici.start(TOKEN_1)))
    else:
        print("[UYARI] TOKEN_1 ortam değişkeni bulunamadı!", flush=True)

    if TOKEN_2:
        tasks.append(ANA_LOOP.create_task(bot_verici.start(TOKEN_2)))
    else:
        print("[UYARI] TOKEN_2 ortam değişkeni bulunamadı!", flush=True)

    if tasks:
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        ANA_LOOP.run_until_complete(main())
    finally:
        ANA_LOOP.close()
