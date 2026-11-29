"""Coklu sunucu ses koprusu (discord.py + discord-ext-voice-recv).

Iki bot calisir:
  * TOKEN_1 -> ALICI  : kaynak ses kanalina girer, konusanlari dinler.
  * TOKEN_2 -> VERICI : hedef ses kanalina girer, dinlenen sesi orada yayinlar.

Botlar ayni sunucuda olmak zorunda degil; /kopru-ac komutuna iki kanal ID'si
verilir. Alici botun duydugu ses, gecikmeyi dusuk tutan bir karistirici ile
verici bota aktarilir.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from array import array

import discord
from discord.ext import commands
from flask import Flask

try:
    from discord.ext import voice_recv
except Exception as _exc:  # kurulum eksikse anlasilir bir hata verelim
    voice_recv = None
    _VOICE_RECV_HATASI: Exception | None = _exc
else:
    _VOICE_RECV_HATASI = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("kopru")

# ------------------------------------------------------------------ ayarlar

TOKEN_1 = (os.environ.get("TOKEN_1") or "").strip()  # ALICI  (dinleyen)
TOKEN_2 = (os.environ.get("TOKEN_2") or "").strip()  # VERICI (yayinlayan)

ORNEKLEME = 48000          # Discord sesi 48 kHz
KANAL_SAYISI = 2           # stereo
ORNEK_BOYUTU = 2           # 16-bit
FRAME_MS = 20              # Discord'un ses kare suresi
FRAME_BYTES = ORNEKLEME * KANAL_SAYISI * ORNEK_BOYUTU * FRAME_MS // 1000  # 3840
SESSIZ_FRAME = b"\x00" * FRAME_BYTES

MAKS_TAMPON = FRAME_BYTES * 8   # konusmaci basina ~160 ms; gecikme birikmesini engeller
TAMPON_OMRU = 2.0               # sesi kesilen konusmaciyi bu sure sonra unut
YENIDEN_DENEME_SINIRI = 5

# ------------------------------------------------------------ web sunucusu

app = Flask(__name__)


@app.route("/")
def home():
    return "Ses Koprusu Aktif!", 200


def run_flask() -> None:
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False, threaded=True)


# ---------------------------------------------------------------- ses motoru


def _karistir(hedef: bytes, eklenecek: bytes) -> bytes:
    """Iki PCM karesini toplar (doyumlu), boylece ayni anda konusanlar duyulur."""
    adet = min(len(hedef), len(eklenecek)) // 2
    if adet <= 0:
        return hedef
    sol = array("h")
    sol.frombytes(hedef[: adet * 2])
    sag = array("h")
    sag.frombytes(eklenecek[: adet * 2])
    for i in range(adet):
        toplam = sol[i] + sag[i]
        if toplam > 32767:
            sol[i] = 32767
        elif toplam < -32768:
            sol[i] = -32768
        else:
            sol[i] = toplam
    return sol.tobytes()


class KopruKaynagi(discord.AudioSource):
    """Dinlenen sesi 20 ms'lik PCM kareleri halinde verici bota besler.

    Kuyruk yerine konusmaci basina tampon tutar: her read() cagrisinda aktif
    konusmacilardan birer kare alinip karistirilir. Boylece hem ayni anda
    konusanlar duyulur hem de tampon buyuyup gecikme birikmez.
    """

    def __init__(self, sunucu_id: int) -> None:
        super().__init__()
        self.sunucu_id = sunucu_id
        self._kilit = threading.Lock()
        self._tamponlar: dict[int, bytearray] = {}
        self._son_paket: dict[int, float] = {}
        self._aktif = True
        self._paket = 0
        self._son_log = 0.0

    # voice_recv'in ses thread'i cagirir
    def pcm_ekle(self, kullanici_id: int, pcm: bytes) -> None:
        if not pcm or not self._aktif:
            return
        simdi = time.monotonic()
        with self._kilit:
            tampon = self._tamponlar.get(kullanici_id)
            if tampon is None:
                tampon = self._tamponlar[kullanici_id] = bytearray()
            tampon.extend(pcm)
            self._son_paket[kullanici_id] = simdi
            if len(tampon) > MAKS_TAMPON:
                kes = len(tampon) - MAKS_TAMPON
                kes += (-kes) % FRAME_BYTES  # kare hizasini koru
                del tampon[:kes]
            self._paket += 1
            if simdi - self._son_log >= 5.0:
                self._son_log = simdi
                doluluk = sum(len(t) for t in self._tamponlar.values())
                log.info(
                    "[%s] ses akisi: %d paket, %d konusmaci, tampon ~%d ms",
                    self.sunucu_id,
                    self._paket,
                    len(self._tamponlar),
                    doluluk * FRAME_MS // FRAME_BYTES,
                )

    # discord.py'nin oynatma thread'i cagirir; asla bloklamaz
    def read(self) -> bytes:
        if not self._aktif:
            return SESSIZ_FRAME
        simdi = time.monotonic()
        karisim: bytes | None = None
        with self._kilit:
            for kullanici_id, tampon in list(self._tamponlar.items()):
                if len(tampon) < FRAME_BYTES:
                    if not tampon and simdi - self._son_paket.get(kullanici_id, simdi) > TAMPON_OMRU:
                        self._tamponlar.pop(kullanici_id, None)
                        self._son_paket.pop(kullanici_id, None)
                    continue
                parca = bytes(tampon[:FRAME_BYTES])
                del tampon[:FRAME_BYTES]
                karisim = parca if karisim is None else _karistir(karisim, parca)
        return karisim if karisim is not None else SESSIZ_FRAME

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self._aktif = False
        with self._kilit:
            self._tamponlar.clear()
            self._son_paket.clear()


if voice_recv is not None:

    class KopruSink(voice_recv.AudioSink):
        """Alici kanaldaki insanlarin sesini PCM olarak toplar."""

        def __init__(self, kaynak: KopruKaynagi, yoksayilan_id: int | None = None) -> None:
            super().__init__()
            self.kaynak = kaynak
            self.yoksayilan_id = yoksayilan_id

        def wants_opus(self) -> bool:
            return False

        def write(self, user, data) -> None:
            if user is None or getattr(user, "bot", False):
                return  # botlar / webhook'lar ses dongusu yapmasin
            if self.yoksayilan_id is not None and getattr(user, "id", None) == self.yoksayilan_id:
                return
            pcm = getattr(data, "pcm", None)
            if pcm:
                self.kaynak.pcm_ekle(user.id, pcm)

        def cleanup(self) -> None:
            pass


# ------------------------------------------------------------------ köprü


class Kopru:
    def __init__(self, sunucu_id: int, alici_kanal_id: int, verici_kanal_id: int) -> None:
        self.sunucu_id = sunucu_id
        self.alici_kanal_id = alici_kanal_id
        self.verici_kanal_id = verici_kanal_id
        self.vc_alici: discord.VoiceClient | None = None
        self.vc_verici: discord.VoiceClient | None = None
        self.kaynak: KopruKaynagi | None = None
        self.sink: object | None = None   # dinleyici sink'inin referansi (GC'ye karsi)
        self.aktif = False
        self.nesil = 0            # eski dinleme/oynatma callback'lerini gecersiz kilar
        self.oynatma_nesil = 0
        self.yeniden_deneme = 0


KOPRULER: dict[int, Kopru] = {}
KOPRU_KILITLERI: dict[int, asyncio.Lock] = {}


def _kilit(sunucu_id: int) -> asyncio.Lock:
    kilit = KOPRU_KILITLERI.get(sunucu_id)
    if kilit is None:
        kilit = KOPRU_KILITLERI[sunucu_id] = asyncio.Lock()
    return kilit


def _loop_calistir(coro) -> None:
    try:
        loop = bot_alici.loop
    except Exception:
        return
    if loop is None or loop.is_closed():
        return
    try:
        asyncio.run_coroutine_threadsafe(coro, loop)
    except RuntimeError:
        pass


async def _kanala_baglan(
    guild: discord.Guild,
    kanal: discord.VoiceChannel,
    *,
    dinleyici: bool,
) -> discord.VoiceClient:
    mevcut = guild.voice_client
    if mevcut is not None:
        if mevcut.channel and mevcut.channel.id == kanal.id:
            return mevcut
        log.info("[%s] eski ses baglantisi kapatiliyor...", guild.id)
        await mevcut.disconnect(force=True)
        await asyncio.sleep(1.0)

    if dinleyici:
        if voice_recv is None:
            raise RuntimeError("discord-ext-voice-recv kurulu degil, ses dinlenemez.")
        vc = await kanal.connect(
            cls=voice_recv.VoiceRecvClient,
            timeout=30.0,
            reconnect=True,
            self_deaf=False,  # sagir olursa Discord ses gondermez
        )
    else:
        vc = await kanal.connect(timeout=30.0, reconnect=True, self_deaf=False)

    log.info("[%s] %s kanalina baglandi: %s", guild.id, kanal.name, type(vc).__name__)
    return vc


def _oynatma_bitti(kopru: Kopru, nesil: int, hata: Exception | None) -> None:
    if hata is not None:
        log.warning(
            "[%s] oynatma durdu: %s: %s",
            kopru.sunucu_id,
            type(hata).__name__,
            hata,
        )
    if not kopru.aktif or nesil != kopru.oynatma_nesil:
        return
    if kopru.yeniden_deneme >= YENIDEN_DENEME_SINIRI:
        log.error("[%s] oynatma %s kez durdu, tekrar denenmiyor.", kopru.sunucu_id, kopru.yeniden_deneme)
        return
    kopru.yeniden_deneme += 1
    _loop_calistir(_oynatmayi_yeniden_baslat(kopru))


async def _oynatmayi_yeniden_baslat(kopru: Kopru) -> None:
    await asyncio.sleep(1.5)
    if not kopru.aktif:
        return
    try:
        await _oynatmayi_baslat(kopru)
        log.info("[%s] oynatma yeniden basladi.", kopru.sunucu_id)
    except Exception as exc:
        log.error("[%s] oynatma yeniden baslatilamadi: %s", kopru.sunucu_id, exc)
        _oynatma_bitti(kopru, kopru.oynatma_nesil, exc)


async def _oynatmayi_baslat(kopru: Kopru) -> None:
    vc = kopru.vc_verici
    kaynak = kopru.kaynak
    if vc is None or kaynak is None or not vc.is_connected():
        raise RuntimeError("Verici bot ses kanalinda degil.")
    if vc.is_playing():
        vc.stop()
    kopru.oynatma_nesil += 1
    nesil = kopru.oynatma_nesil
    vc.play(kaynak, after=lambda hata: _oynatma_bitti(kopru, nesil, hata))
    log.info("[%s] verici oynatma hazir.", kopru.sunucu_id)


def _dinleme_bitti(kopru: Kopru, nesil: int, hata: Exception | None) -> None:
    if hata is not None:
        log.warning(
            "[%s] dinleme durdu: %s: %s",
            kopru.sunucu_id,
            type(hata).__name__,
            hata,
        )
    if not kopru.aktif or nesil != kopru.nesil:
        return
    if kopru.yeniden_deneme >= YENIDEN_DENEME_SINIRI:
        log.error("[%s] dinleme %s kez durdu, tekrar denenmiyor.", kopru.sunucu_id, kopru.yeniden_deneme)
        return
    kopru.yeniden_deneme += 1
    _loop_calistir(_dinlemeyi_yeniden_baslat(kopru))


async def _dinlemeyi_yeniden_baslat(kopru: Kopru) -> None:
    await asyncio.sleep(1.5)
    if not kopru.aktif:
        return
    try:
        await _dinlemeyi_baslat(kopru)
        log.info("[%s] dinleme yeniden basladi.", kopru.sunucu_id)
    except Exception as exc:
        log.error("[%s] dinleme yeniden baslatilamadi: %s", kopru.sunucu_id, exc)
        _dinleme_bitti(kopru, kopru.nesil, exc)


async def _dinlemeyi_baslat(kopru: Kopru) -> None:
    vc = kopru.vc_alici
    kaynak = kopru.kaynak
    if vc is None or kaynak is None or not vc.is_connected():
        raise RuntimeError("Alici bot ses kanalinda degil.")
    if voice_recv is None or not isinstance(vc, voice_recv.VoiceRecvClient):
        raise RuntimeError(
            "Alici bot VoiceRecvClient ile bagli degil. "
            "requirements.txt icindeki voice-recv paketini kur."
        )
    if vc.is_listening():
        try:
            vc.stop_listening()
        except Exception:
            pass

    kopru.nesil += 1
    nesil = kopru.nesil
    sink = KopruSink(kaynak, yoksayilan_id=bot_alici.user.id if bot_alici.user else None)
    kopru.sink = sink
    vc.listen(sink, after=lambda hata: _dinleme_bitti(kopru, nesil, hata))
    log.info(
        "[%s] dinleme aktif (dave protokol=%s, hazir=%s)",
        kopru.sunucu_id,
        getattr(vc, "dave_protocol_version", "?"),
        getattr(vc, "dave_ready", "?"),
    )


async def _baglantilari_temizle(kopru: Kopru) -> None:
    for vc in (kopru.vc_alici, kopru.vc_verici):
        if vc is None:
            continue
        try:
            if voice_recv is not None and isinstance(vc, voice_recv.VoiceRecvClient) and vc.is_listening():
                vc.stop_listening()
        except Exception:
            pass
        try:
            if vc.is_playing():
                vc.stop()
        except Exception:
            pass
    if kopru.kaynak is not None:
        kopru.kaynak.cleanup()


async def kopruyu_kur(kopru: Kopru) -> tuple[discord.VoiceChannel, discord.VoiceChannel]:
    guild_alici = bot_alici.get_guild(kopru.sunucu_id)
    guild_verici = bot_verici.get_guild(kopru.sunucu_id)
    if guild_alici is None or guild_verici is None:
        raise RuntimeError("Iki bot da bu sunucuda bulunamadi.")

    alici_kanal = guild_alici.get_channel(kopru.alici_kanal_id)
    verici_kanal = guild_verici.get_channel(kopru.verici_kanal_id)
    if not isinstance(alici_kanal, discord.VoiceChannel) or not isinstance(
        verici_kanal, discord.VoiceChannel
    ):
        raise RuntimeError("Kanal ID'lerinden biri gecerli bir ses kanali degil.")

    kopru.aktif = False
    await _baglantilari_temizle(kopru)

    kopru.yeniden_deneme = 0
    kopru.kaynak = KopruKaynagi(kopru.sunucu_id)
    kopru.aktif = True

    kopru.vc_alici = await _kanala_baglan(guild_alici, alici_kanal, dinleyici=True)
    await asyncio.sleep(1.0)
    kopru.vc_verici = await _kanala_baglan(guild_verici, verici_kanal, dinleyici=False)

    await _oynatmayi_baslat(kopru)
    await _dinlemeyi_baslat(kopru)
    return alici_kanal, verici_kanal


async def kopruyu_kapat(kopru: Kopru, *, odalardan_cik: bool = True) -> None:
    kopru.aktif = False
    kopru.nesil += 1
    kopru.oynatma_nesil += 1
    await _baglantilari_temizle(kopru)

    if odalardan_cik:
        for b in (bot_alici, bot_verici):
            guild = b.get_guild(kopru.sunucu_id)
            vc = guild.voice_client if guild else None
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception as exc:
                    log.warning("[%s] odadan cikilamadi: %s", kopru.sunucu_id, exc)

    kopru.vc_alici = None
    kopru.vc_verici = None
    kopru.kaynak = None
    kopru.sink = None
    KOPRULER.pop(kopru.sunucu_id, None)


# ------------------------------------------------------------------- arayüz


class KopruKontrolView(discord.ui.View):
    def __init__(self, alici_kanal_id: int, verici_kanal_id: int, sunucu_id: int) -> None:
        super().__init__(timeout=600)
        self.alici_kanal_id = alici_kanal_id
        self.verici_kanal_id = verici_kanal_id
        self.sunucu_id = sunucu_id

    def _embed(self, baslik: str, aciklama: str, renk: discord.Color) -> discord.Embed:
        embed = discord.Embed(title=baslik, description=aciklama, color=renk)
        embed.add_field(name="Alıcı bot kanalı", value=f"`{self.alici_kanal_id}`", inline=True)
        embed.add_field(name="Verici bot kanalı", value=f"`{self.verici_kanal_id}`", inline=True)
        return embed

    # ONEMLI: discord.py callback'i (interaction, select) sirasiyla cagirir.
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
    async def menu_sec(self, interaction: discord.Interaction, select: discord.ui.Select):
        secim = select.values[0]
        log.info(
            "[%s] menu secimi: %s (alici=%s verici=%s)",
            self.sunucu_id,
            secim,
            self.alici_kanal_id,
            self.verici_kanal_id,
        )

        if secim == "swap":
            self.alici_kanal_id, self.verici_kanal_id = self.verici_kanal_id, self.alici_kanal_id
            await interaction.response.edit_message(
                embed=self._embed(
                    "🔄 Kanal ID'leri Yer Değiştirildi",
                    "Menüden tekrar seçim yaparak bağlantıyı kurabilirsin.",
                    discord.Color.blurple(),
                ),
                view=self,
            )
            return

        if secim == "stop":
            kopru = KOPRULER.get(self.sunucu_id)
            await interaction.response.defer(ephemeral=True)
            if kopru is not None:
                await kopruyu_kapat(kopru)
            await interaction.edit_original_response(
                content="🛑 Köprü kapatıldı ve botlar ses kanallarından ayrıldı.",
                embed=None,
                view=None,
            )
            return

        # normal
        await interaction.response.defer(ephemeral=True)
        async with _kilit(self.sunucu_id):
            kopru = KOPRULER.get(self.sunucu_id)
            if kopru is None:
                kopru = Kopru(self.sunucu_id, self.alici_kanal_id, self.verici_kanal_id)
            else:
                kopru.alici_kanal_id = self.alici_kanal_id
                kopru.verici_kanal_id = self.verici_kanal_id
            KOPRULER[self.sunucu_id] = kopru

            try:
                alici_kanal, verici_kanal = await kopruyu_kur(kopru)
            except asyncio.TimeoutError:
                kopru.aktif = False
                await interaction.edit_original_response(
                    content="⚠️ Ses kanalına bağlanma zaman aşımına uğradı. Tekrar dene.",
                    embed=None,
                    view=None,
                )
                return
            except Exception as exc:
                kopru.aktif = False
                log.exception("[%s] kopru kurulamadi", self.sunucu_id)
                await interaction.edit_original_response(
                    content=f"⚠️ Bağlantı hatası: `{type(exc).__name__}: {exc}`",
                    embed=None,
                    view=None,
                )
                return

        embed = self._embed(
            "✅ Ses Köprüsü Bağlandı",
            "Alıcı odadaki ses artık verici odada duyuluyor. Menüden kapatabilirsin.",
            discord.Color.green(),
        )
        embed.add_field(name="Alıcı oda", value=alici_kanal.mention, inline=True)
        embed.add_field(name="Verici oda", value=verici_kanal.mention, inline=True)
        await interaction.edit_original_response(embed=embed, view=self)


class KopruModal(discord.ui.Modal, title="Ses Köprüsü Kanal ID Girişi"):
    alici_input = discord.ui.TextInput(
        label="Alıcı botun kanal ID'si",
        placeholder="Örn: 123456789012345678",
        style=discord.TextStyle.short,
        max_length=25,
        required=True,
    )
    verici_input = discord.ui.TextInput(
        label="Verici botun kanal ID'si",
        placeholder="Örn: 987654321098765432",
        style=discord.TextStyle.short,
        max_length=25,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        alici_raw = self.alici_input.value.strip()
        verici_raw = self.verici_input.value.strip()

        if not (alici_raw.isdigit() and verici_raw.isdigit()):
            await interaction.response.send_message(
                "❌ Kanal ID'leri sadece rakamlardan oluşmalı. Tekrar `/kopru-ac` yazıp dene.",
                ephemeral=True,
            )
            return

        if interaction.guild_id is None:
            await interaction.response.send_message(
                "❌ Bu komut sadece sunucu içinde çalışır.",
                ephemeral=True,
            )
            return

        alici_id = int(alici_raw)
        verici_id = int(verici_raw)

        embed = discord.Embed(
            title="🎛️ Köprü Kontrol Menüsü",
            description="Eşleşmeyi kontrol edip bağlantıyı başlatabilir veya kapatabilirsin.",
            color=discord.Color.gold(),
        )
        embed.add_field(name="📥 Alıcı botun kanal ID'si", value=f"`{alici_id}`", inline=True)
        embed.add_field(name="📤 Verici botun kanal ID'si", value=f"`{verici_id}`", inline=True)

        await interaction.response.send_message(
            embed=embed,
            view=KopruKontrolView(alici_id, verici_id, interaction.guild_id),
            ephemeral=True,
        )


# ------------------------------------------------------------------ botlar

intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot_alici = commands.Bot(command_prefix="!", intents=intents)
bot_verici = commands.Bot(command_prefix="!", intents=intents)

_senkronize_edildi = False


@bot_alici.tree.command(name="kopru-ac", description="Kanal ID'lerini girip ses köprüsü menüsünü açar")
async def kopru_ac(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return
    await interaction.response.send_modal(KopruModal())


@bot_alici.tree.command(name="kopru-dur", description="Aktif ses köprüsünü kapatır")
async def kopru_dur(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    kopru = KOPRULER.get(interaction.guild_id)
    if kopru is None:
        await interaction.edit_original_response(content="ℹ️ Bu sunucuda açık bir köprü yok.")
        return
    await kopruyu_kapat(kopru)
    await interaction.edit_original_response(content="🛑 Köprü kapatıldı, botlar odalardan ayrıldı.")


@bot_alici.event
async def on_ready():
    global _senkronize_edildi
    log.info("[ALICI] giris yapildi: %s", bot_alici.user)
    if not _senkronize_edildi:
        try:
            await bot_alici.tree.sync()
            _senkronize_edildi = True
            log.info("[/kopru-ac ve /kopru-dur senkronize edildi]")
        except Exception as exc:
            log.error("komut senkronizasyonu basarisiz: %s: %s", type(exc).__name__, exc)


@bot_verici.event
async def on_ready():
    log.info("[VERICI] giris yapildi: %s", bot_verici.user)


async def main() -> None:
    if voice_recv is None:
        log.critical(
            "discord.ext.voice_recv yuklenemedi (%s). requirements.txt icindeki paketi kur.",
            _VOICE_RECV_HATASI,
        )
        raise SystemExit(1)
    if not TOKEN_1 or not TOKEN_2:
        log.critical("TOKEN_1 ve TOKEN_2 ortam degiskenlerinin ikisi de gerekli.")
        raise SystemExit(1)

    threading.Thread(target=run_flask, daemon=True).start()

    await asyncio.gather(
        bot_alici.start(TOKEN_1),
        bot_verici.start(TOKEN_2),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("kapatiliyor...")
