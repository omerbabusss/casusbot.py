"""Coklu sunucu ses koprusu + muzik (discord.py + discord-ext-voice-recv).

Iki bot calisir:
  * TOKEN_1 -> ALICI  : kaynak ses kanalina girer, konusanlari dinler.
  * TOKEN_2 -> VERICI : hedef ses kanalina girer, dinlenen sesi orada yayinlar.

Alici bot ayrica ayni kanalda muzik calabilir; kendi caldigi muzik tekrar
dinlenip kopruye gitmez (bot kendi sesini almaz).

Komutlar:
  /kopru-ac    : once sifre sorar, sonra iki odayi listeden secip kopruyu kurar
  /kopru-dur   : kopruyu kapatir (muzik ve kuyruk da temizlenir)
  /muzik-cal   : sarki adi ya da YouTube/Spotify/Deezer/Apple Music linki ile
                 calar; o an muzik caliyorsa sarki siraya eklenir
  /muzik-kes   : calan muzigi keser ve kuyrugu temizler
  /muzik-ses   : ses seviyesini ayarlar (0 sessiz, 100 normal, 200 en yuksek)
  /muzik-durum : calan sarkiyi, gecen sureyi, sesi ve kuyrugu gosterir

Muzik paneli slash komutu degildir: kopru otomatik kapaninca (odaya biri
 girince) sadece sahibine DM'den gelir; once sifre, sonra "Muzigi Baslat".
"""

from __future__ import annotations

import asyncio
import collections
import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
    import audioop  # PCM karistirmayi C'de yapar (cok daha hizli)
except Exception:  # pragma: no cover - Python 3.13'te kaldirildi
    audioop = None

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

# Muzik altyapisi tembel yuklenir: paket eksikse bot yine acilir, ilk muzik
# isteginde eksik paket pip ile kurulur (Render'da requirements guncellenmemis
# olsa bile muzik calisir).
yt_dlp = None
MUZIK_FFMPEG: str | None = None
_MUZIK_HATASI: Exception | None = None
_muzik_kilit = threading.RLock()
_muzik_pip_denendi = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("kopru")


def _muzik_hazirla(*, kur: bool = True) -> bool:
    """yt-dlp ve ffmpeg ikilisini hazirlar; eksikse pip ile kurmayi dener."""
    global yt_dlp, MUZIK_FFMPEG, _MUZIK_HATASI, _muzik_pip_denendi

    with _muzik_kilit:
        if yt_dlp is not None and MUZIK_FFMPEG:
            return True

        eksik: list[str] = []

        if yt_dlp is None:
            sys.modules.pop("yt_dlp", None)
            try:
                import yt_dlp as _ytdlp
            except Exception as exc:
                _MUZIK_HATASI = exc
                eksik.append("yt-dlp>=2024.3.10")
            else:
                yt_dlp = _ytdlp

        if not MUZIK_FFMPEG:
            sys.modules.pop("imageio_ffmpeg", None)
            try:
                import imageio_ffmpeg as _iff

                MUZIK_FFMPEG = _iff.get_ffmpeg_exe()
            except Exception as exc:
                _MUZIK_HATASI = exc
                eksik.append("imageio-ffmpeg>=0.4.9")

        if not MUZIK_FFMPEG:
            # Sunucuda sistem ffmpeg'i varsa paket kurmaya gerek yok.
            MUZIK_FFMPEG = shutil.which("ffmpeg")

        if yt_dlp is not None and MUZIK_FFMPEG:
            log.info("muzik hazir, ffmpeg: %s", MUZIK_FFMPEG)
            return True

        if not kur or not eksik or _muzik_pip_denendi:
            return False
        _muzik_pip_denendi = True

        log.info("muzik paketleri eksik (%s), kuruluyor: %s", _MUZIK_HATASI, ", ".join(eksik))
        try:
            sonuc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-cache-dir", *eksik],
                capture_output=True,
                text=True,
                timeout=180,
            )
        except Exception as exc:
            log.warning("muzik paketleri kurulamadi: %s", exc)
            return False

        if sonuc.returncode != 0:
            log.warning(
                "muzik paketleri kurulamadi (pip=%s): %s",
                sonuc.returncode,
                (sonuc.stderr or "").strip()[-400:],
            )
            return False

        log.info("muzik paketleri kuruldu, tekrar deneniyor...")
        sys.modules.pop("yt_dlp", None)
        sys.modules.pop("imageio_ffmpeg", None)
        return _muzik_hazirla(kur=False)


# ------------------------------------------------------------------ ayarlar

TOKEN_1 = (os.environ.get("TOKEN_1") or "").strip()  # ALICI  (dinleyen)
TOKEN_2 = (os.environ.get("TOKEN_2") or "").strip()  # VERICI (yayinlayan)

# Kopruyu acmak icin sifre. Render'da KOPRU_SIFRE degiskeni verirsen o kullanilir.
KOPRU_SIFRE = (os.environ.get("KOPRU_SIFRE") or "casus01.").strip()

ORNEKLEME = 48000          # Discord sesi 48 kHz
KANAL_SAYISI = 2           # stereo
ORNEK_BOYUTU = 2           # 16-bit
FRAME_MS = 20              # Discord'un ses kare suresi
FRAME_BYTES = ORNEKLEME * KANAL_SAYISI * ORNEK_BOYUTU * FRAME_MS // 1000  # 3840
SESSIZ_FRAME = b"\x00" * FRAME_BYTES

MAKS_TAMPON = FRAME_BYTES * 24  # konusmaci basina ~480 ms; jitteri yutar, kesilme yapmaz
JITTER_BOSLUK = 0.08            # bu kadar ses gelmezse konusma bitti sayilir
TAMPON_OMRU = 4.0               # sesi kesilen konusmaciyi bu sure sonra unut
YENIDEN_DENEME_SINIRI = 5

SES_SEVIYESI: dict[int, float] = {}     # sunucu -> muzik sesi (1.0 = normal)
KUYRUK: dict[int, list[str]] = {}       # sunucu -> siradaki sarki istekleri
KUYRUK_SINIRI = 10                      # sunucu basina en fazla bekleyen sarki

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
    """Iki PCM karesini toplar; tasarsa kirpmak yerine kareyi hafifce kisar.

    Eski surum ornek ornek Python dongusuyle topluyordu: her 20 ms'de 960
    ornek islemek Render'in 0.1 CPU'lu makinesinde oynatmayi geciktirip sesi
    kesiyordu. audioop ayni isi C'de yapiyor.
    """
    adet = min(len(hedef), len(eklenecek))
    if adet <= 0:
        return hedef
    hedef = hedef[:adet]
    eklenecek = eklenecek[:adet]

    if audioop is None:
        # Yedek yol (audioop yoksa): saf Python toplama + yumusak limiter.
        sol = array("h")
        sol.frombytes(hedef)
        sag = array("h")
        sag.frombytes(eklenecek)
        toplam = [sol[i] + sag[i] for i in range(adet // 2)]
        tepe = max(max(toplam), -min(toplam))
        if tepe > 32000:
            olcek = 32000 / tepe
            toplam = [int(t * olcek) for t in toplam]
        return array("h", toplam).tobytes()

    karisim = audioop.add(hedef, eklenecek, 2)
    if audioop.max(karisim, 2) >= 32700:
        karisim = audioop.mul(karisim, 2, 0.85)
    return karisim


def _yumusat(parca: bytes, *, giris: bool, ms: int = 3) -> bytes:
    """Karenin basina/sonuna 3 ms fade koyar.

    Konusmaci baslayinca ya da kesilince ses sifirdan sifira atlamadigi icin
    'pit pit' patlama sesleri duyulmaz.
    """
    adet = len(parca) // 2
    n = min(adet, ORNEKLEME * KANAL_SAYISI * ms // 1000)
    if n <= 0:
        return parca
    dizi = array("h")
    dizi.frombytes(parca[: adet * 2])
    for k in range(n):
        i = k if giris else adet - n + k
        g = (k + 1) / n if giris else (n - k) / n
        dizi[i] = int(dizi[i] * g)
    return dizi.tobytes()


# ------------------------------------------------------------ metin yardimci

_TR_ESLEME = str.maketrans(
    {
        "ı": "i",
        "ş": "s",
        "ğ": "g",
        "ü": "u",
        "ö": "o",
        "ç": "c",
        "â": "a",
        "î": "i",
        "û": "u",
    }
)


def _sadelestir(metin: str) -> str:
    """Kucuk harfe indirir, Turkce harfleri sadelestirir, noktalamayi atar."""
    metin = (metin or "").lower().translate(_TR_ESLEME)
    metin = unicodedata.normalize("NFKD", metin)
    metin = "".join(k for k in metin if not unicodedata.combining(k))
    metin = re.sub(r"[^a-z0-9 ]+", " ", metin)
    return re.sub(r"\s+", " ", metin).strip()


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
        self._yeni: set[int] = set()      # yeni konusmaya baslayanlar (fade-in icin)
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
                self._yeni.add(kullanici_id)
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
        parcalar: list[bytes] = []
        with self._kilit:
            for kullanici_id, tampon in list(self._tamponlar.items()):
                if len(tampon) == 0:
                    if simdi - self._son_paket.get(kullanici_id, simdi) > TAMPON_OMRU:
                        self._tamponlar.pop(kullanici_id, None)
                        self._son_paket.pop(kullanici_id, None)
                        self._yeni.discard(kullanici_id)
                    continue
                if len(tampon) >= FRAME_BYTES:
                    parca = bytes(tampon[:FRAME_BYTES])
                    del tampon[:FRAME_BYTES]
                    if kullanici_id in self._yeni:
                        self._yeni.discard(kullanici_id)
                        parca = _yumusat(parca, giris=True)
                elif (simdi - self._son_paket.get(kullanici_id, simdi)) > JITTER_BOSLUK:
                    # Konusma bitti/ara verdi: kalan kismi sessizlikle tamamla,
                    # yoksa kelime sonlari hep kesik kaliyordu.
                    parca = bytes(tampon)
                    del tampon[:]
                    self._yeni.discard(kullanici_id)
                    parca = _yumusat(parca, giris=False, ms=4)
                    parca += b"\x00" * (FRAME_BYTES - len(parca))
                else:
                    continue
                parcalar.append(parca)

        if not parcalar:
            return SESSIZ_FRAME
        # Karistirma kilit disinda: ses thread'i beklemesin, paket birikmesin.
        karisim = parcalar[0]
        for parca in parcalar[1:]:
            karisim = _karistir(karisim, parca)
        return karisim

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self._aktif = False
        with self._kilit:
            self._tamponlar.clear()
            self._son_paket.clear()
            self._yeni.clear()


if voice_recv is not None:

    class KopruSink(voice_recv.AudioSink):
        """Alici kanaldaki insanlarin sesini PCM olarak toplar."""

        def __init__(
            self,
            kaynak: KopruKaynagi | None,
            yoksayilan_id: int | None = None,
        ) -> None:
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
            if not pcm:
                return
            if self.kaynak is not None:
                self.kaynak.pcm_ekle(user.id, pcm)

        def cleanup(self) -> None:
            pass


# ------------------------------------------------------------------- müzik


class Muzik:
    """Sunucuda calan tek sarkinin durumu."""

    def __init__(
        self,
        sunucu_id: int,
        kaynak: discord.AudioSource,
        baslik: str,
        vc: discord.VoiceClient,
        kanal_id: int,
    ) -> None:
        self.sunucu_id = sunucu_id
        self.kaynak = kaynak
        self.baslik = baslik
        self.vc = vc
        self.kanal_id = kanal_id
        self.basladi = time.monotonic()


MUZIKLER: dict[int, Muzik] = {}


def _caliyor(sunucu_id: int) -> Muzik | None:
    """Su an gercekten calan muzigi doner; bosta ise None."""
    muzik = MUZIKLER.get(sunucu_id)
    if muzik is None:
        return None
    try:
        if muzik.vc.is_playing():
            return muzik
    except Exception:
        return None
    return None


def _ses_ayarla(muzik: Muzik, oran: float) -> bool:
    """Calan muzigin sesini aninda degistirir (kaynak sarmalini gezer)."""
    kaynak: object | None = muzik.kaynak
    while kaynak is not None:
        if isinstance(kaynak, discord.PCMVolumeTransformer):
            kaynak.volume = oran
            return True
        kaynak = getattr(kaynak, "ic", None)
    return False


def _sure_yazi(saniye: float) -> str:
    """Saniyeyi d:k seklinde yazar."""
    toplam = max(0, int(saniye))
    return f"{toplam // 60}:{toplam % 60:02d}"


_YTDLP_TEMEL = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "noplaylist": True,
    "skip_download": True,
    "format": "bestaudio/best",
    "nocheckcertificate": True,
    "socket_timeout": 8,
    "retries": 1,
    "extractor_retries": 1,
}

# YouTube bazi IP'lerde sadece bazi istemcilere ses veriyor; sirayla hepsi
# denenir ("Sign in to confirm you're not a bot" hatasinin tek caresi bu).
_ISTEMCILER = (
    ("android_vr", "tv_embedded", "web_music"),
    ("ios", "android", "mweb"),
)

# Ayni sarki ikinci kez istenince aramayi bastan yapmamak icin onbellek.
_ONBELLEK: "collections.OrderedDict[str, tuple[float, str, str]]" = collections.OrderedDict()
ONBELLEK_OMRU = 900.0     # 15 dakika; yt-dlp akis adresleri saatlerce gecerli
ONBELLEK_SINIRI = 80

# Arama suresi siniri: eskiden adaylar sirayla denenip tek arama dakikalarca
# surebiliyordu (komut "dusunuyor" halinde kaliyordu). Artik arama en fazla
# ARAMA_SURESI saniye surer, komut da ARAMA_SINIRI saniyede kesin cevap verir.
ARAMA_SURESI = 45.0
ARAMA_SINIRI = 70.0


def _onbellek_al(anahtar: str) -> tuple[str, str] | None:
    kayit = _ONBELLEK.get(anahtar)
    if not kayit:
        return None
    zaman, adres, baslik = kayit
    if time.monotonic() - zaman > ONBELLEK_OMRU:
        _ONBELLEK.pop(anahtar, None)
        return None
    _ONBELLEK.move_to_end(anahtar)
    return adres, baslik


def _onbellek_koy(anahtar: str, adres: str, baslik: str) -> None:
    if not anahtar:
        return
    _ONBELLEK[anahtar] = (time.monotonic(), adres, baslik)
    _ONBELLEK.move_to_end(anahtar)
    while len(_ONBELLEK) > ONBELLEK_SINIRI:
        _ONBELLEK.popitem(last=False)


def _ytdlp(ek: dict | None = None) -> "yt_dlp.YoutubeDL":
    return yt_dlp.YoutubeDL({**_YTDLP_TEMEL, **(ek or {})})


def _json_al(adres: str, timeout: float = 6.0):
    with urllib.request.urlopen(adres, timeout=timeout) as yanit:
        return json.load(yanit)


def _deezer_duzelt(sorgu: str) -> list[str]:
    """Sarki adini Deezer'in ucretsiz (anahtarsiz) aramasiyla duzeltir.

    "ceza sus" gibi eksik yazimlarda dogru sanatci/sarki adini bulup YouTube
    aramasini duzeltiyor; Turkce sarkilarda isabeti ciddi artiriyor.
    """
    try:
        veri = _json_al("https://api.deezer.com/search?limit=5&q=" + urllib.parse.quote(sorgu))
    except Exception as exc:
        log.info("deezer sorgusu atlandi: %s", str(exc)[:120])
        return []

    adlar: list[str] = []
    for kayit in veri.get("data") or []:
        baslik = (kayit.get("title") or "").strip()
        sanatci = ((kayit.get("artist") or {}).get("name") or "").strip()
        if not baslik:
            continue
        ad = f"{sanatci} {baslik}".strip()
        if ad and all(_sadelestir(ad) != _sadelestir(v) for v in adlar):
            adlar.append(ad)
        if len(adlar) >= 3:
            break
    return adlar


def _itunes_duzelt(sorgu: str) -> list[str]:
    """iTunes aramasi (anahtarsiz): Deezer'da olmayan sarkilari da bulur."""
    try:
        veri = _json_al(
            "https://itunes.apple.com/search?media=music&entity=song&limit=5&term="
            + urllib.parse.quote(sorgu)
        )
    except Exception as exc:
        log.info("itunes sorgusu atlandi: %s", str(exc)[:120])
        return []

    adlar: list[str] = []
    for kayit in veri.get("results") or []:
        baslik = (kayit.get("trackName") or "").strip()
        sanatci = (kayit.get("artistName") or "").strip()
        if not baslik:
            continue
        ad = f"{sanatci} {baslik}".strip()
        if ad and all(_sadelestir(ad) != _sadelestir(v) for v in adlar):
            adlar.append(ad)
        if len(adlar) >= 3:
            break
    return adlar


def _link_cevir(link: str) -> str | None:
    """Spotify/Deezer/Apple Music linkini aranabilir sarki adina cevirir.

    Bu servislerin sarkilari yt-dlp ile calinamaz; sarki adini bulup ayni
    parcayi YouTube/SoundCloud'dan caliyoruz. Diger linklerde None doner
    (dogrudan calinir).
    """
    alt = link.lower()
    try:
        if "open.spotify.com" in alt:
            veri = _json_al("https://open.spotify.com/oembed?url=" + urllib.parse.quote(link, safe=""))
            ad = f"{veri.get('author_name') or ''} {veri.get('title') or ''}".strip()
            return ad or None
        if "deezer.com" in alt:
            veri = _json_al("https://api.deezer.com/oembed?url=" + urllib.parse.quote(link, safe=""))
            ad = f"{veri.get('author_name') or ''} {veri.get('title') or ''}".strip()
            return ad or None
        if "music.apple.com" in alt:
            parca = urllib.parse.parse_qs(urllib.parse.urlparse(link).query).get("i")
            if parca:
                veri = _json_al("https://itunes.apple.com/lookup?id=" + urllib.parse.quote(parca[0]))
                for kayit in veri.get("results") or []:
                    ad = f"{kayit.get('artistName') or ''} {kayit.get('trackName') or ''}".strip()
                    if ad:
                        return ad
    except Exception as exc:
        log.info("link cevrilemedi: %s", str(exc)[:120])
    return None


def _ara(kaynak: str, sorgu: str, adet: int = 20) -> list[dict]:
    """Arama sonuclarini baslik/sure bilgisiyle doner (video indirmeden)."""
    with _ytdlp({"extract_flat": True}) as ytdl:
        bilgi = ytdl.extract_info(f"{kaynak}{adet}:{sorgu}", download=False)
    if not bilgi:
        return []
    return [k for k in (bilgi.get("entries") or []) if k]


def _en_iyi_adaylar(adaylar: list[dict], sorgu: str, adet: int = 4) -> list[dict]:
    """Baslik benzerligine ve sureye gore en uygun sonuclari siralar."""
    hedef = _sadelestir(sorgu)
    hedef_kelime = set(hedef.split())
    puanli: list[tuple[float, dict]] = []
    for aday in adaylar:
        baslik = aday.get("title") or ""
        if not baslik:
            continue
        sade_baslik = _sadelestir(baslik)
        puan = difflib.SequenceMatcher(None, hedef, sade_baslik).ratio()
        # Kelime ortusmesi de sayilir: kisa sorguda alakasiz uzun klipler
        # one cikmasin.
        if hedef_kelime:
            kesisim = len(hedef_kelime & set(sade_baslik.split())) / len(hedef_kelime)
            puan = puan * 0.7 + kesisim * 0.3
        if sade_baslik.startswith(hedef):
            puan += 0.06          # "ceza sus" -> "Ceza - Sus (Official Video)"
        if any(
            k in sade_baslik
            for k in (
                "remix",
                "cover",
                "live",
                "slowed",
                "8d",
                "nightcore",
                "karaoke",
                "instrumental",
                "reaction",
                "1 hour",
                "10 saat",
            )
        ):
            puan -= 0.18           # asil sarki varken remix/cover secilmesin
        sure = aday.get("duration") or 0
        if sure:
            if sure < 25 or sure > 900:
                puan -= 0.35          # kisa reklam / 15 dakikalik mix
            elif 60 <= sure <= 480:
                puan += 0.08
        puanli.append((puan, aday))
    puanli.sort(key=lambda x: x[0], reverse=True)
    return [aday for _, aday in puanli[:adet]]


def _aday_adresi(aday: dict) -> str | None:
    for alan in ("webpage_url", "url"):
        deger = aday.get(alan)
        if isinstance(deger, str) and deger.startswith("http"):
            return deger
    kimlik = aday.get("id")
    if kimlik and len(str(kimlik)) == 11:
        return f"https://www.youtube.com/watch?v={kimlik}"
    return None


def _calinabilir(adres: str, bitis: float | None = None) -> dict | None:
    """Adayi ses akisina cevirir; YouTube ise istemcileri sirayla dener."""
    son_hata: Exception | None = None
    yt_istemciler = _ISTEMCILER if ("youtu" in adres) else ((),)
    for istemciler in yt_istemciler:
        if bitis is not None and time.monotonic() > bitis:
            break
        ek = {"extractor_args": {"youtube": {"player_client": list(istemciler)}}} if istemciler else {}
        try:
            with _ytdlp(ek) as ytdl:
                bilgi = ytdl.extract_info(adres, download=False)
        except Exception as exc:
            son_hata = exc
            log.info(
                "muzik istemcisi basarisiz (%s): %s",
                ",".join(istemciler) or "varsayilan",
                str(exc)[:140],
            )
            continue
        if bilgi and bilgi.get("entries") is not None:
            bilgi = next((g for g in bilgi["entries"] if g), None)
        if bilgi and bilgi.get("url"):
            return bilgi
    if son_hata is not None:
        raise son_hata
    return None


def _ilk_calinabilir(adresler: list[str], bitis: float) -> tuple[dict | None, Exception | None]:
    """Adaylari ayni anda cozer; ilk ses akisini yakalayan kazanir.

    Eskiden adaylar sirayla deneniyordu: her aday 6 istemci x 8 saniye
    bekleyebildigi icin tek arama dakikalar aliyor, komut "dusunuyor"
    halinde kaliyordu. Paralel denemede ise ayni isi birkac saniyede biter.
    """
    if not adresler:
        return None, None
    son_hata: Exception | None = None
    havuz = ThreadPoolExecutor(max_workers=min(4, len(adresler)))
    try:
        gelecekler = [havuz.submit(_calinabilir, adres, bitis) for adres in adresler]
        for gelecek in as_completed(gelecekler):
            try:
                bilgi = gelecek.result()
            except Exception as exc:
                son_hata = exc
                continue
            if bilgi and bilgi.get("url"):
                return bilgi, None
    finally:
        # Kalan denemeler arka planda kendi kendine bitsin; burada beklemeyiz.
        havuz.shutdown(wait=False)
    return None, son_hata


def _ses_bul(arama: str) -> tuple[str, str]:
    """Sarki adini arar ve dogrudan ses akisi adresini dondurur.

    Sirayla: onbellek -> link cevirme (Spotify/Deezer/Apple Music) -> Deezer
    ve iTunes ile isim duzeltme -> YouTube'da 15 sonucun en iyi 3 adayi ->
    SoundCloud. yt-dlp bloklayan bir islem oldugu icin cagiran taraf thread'e
    atar; adaylar paralel denenir ve ARAMA_SURESI saniyede kesilir.
    """
    if not _muzik_hazirla() or yt_dlp is None:
        raise RuntimeError(f"Muzik paketleri kurulu degil: {_MUZIK_HATASI}")

    sorgu = (arama or "").strip()
    if not sorgu:
        raise RuntimeError("Sarki adi bos.")

    anahtar = _sadelestir(sorgu)
    hazir = _onbellek_al(anahtar)
    if hazir is not None:
        log.info("muzik onbellekten: %s", hazir[1][:60])
        return hazir

    log.info("muzik araniyor: %s", sorgu[:60])
    bitis = time.monotonic() + ARAMA_SURESI
    son_hata: Exception | None = None

    # 1) Link verildiyse: YouTube dogrudan, diger servisler ada cevrilip aranir.
    if sorgu.lower().startswith(("http://", "https://")):
        cevrilmis = _link_cevir(sorgu)
        if cevrilmis:
            log.info("link sarki adina cevrildi: %s", cevrilmis[:60])
            sorgu = cevrilmis
            anahtar = _sadelestir(sorgu)
            hazir = _onbellek_al(anahtar)
            if hazir is not None:
                return hazir
        else:
            try:
                bilgi = _calinabilir(sorgu)
            except Exception as exc:
                raise RuntimeError(f"Link calinamadi: {str(exc)[:180]}")
            if not bilgi:
                raise RuntimeError("Linkten ses akisi alinamadi.")
            baslik = bilgi.get("title") or sorgu
            _onbellek_koy(anahtar, bilgi["url"], baslik)
            log.info("muzik kaynagi: %s", bilgi.get("extractor_key") or "?")
            return bilgi["url"], baslik

    # 2) Arama metinleri: yazilan + Deezer/iTunes duzeltmeleri (paralel).
    aramalar = [sorgu]
    with ThreadPoolExecutor(max_workers=2) as havuz:
        duzeltmeler = list(havuz.map(lambda f: f(sorgu), (_deezer_duzelt, _itunes_duzelt)))
    for grup in duzeltmeler:
        for ad in grup:
            if all(_sadelestir(ad) != _sadelestir(v) for v in aramalar):
                aramalar.append(ad)
    denemeler = list(dict.fromkeys(aramalar))[:3]

    for arama_metni in denemeler:
        if time.monotonic() > bitis:
            break
        log.info("muzik araniyor (youtube): %s", arama_metni[:60])
        try:
            adaylar = _ara("ytsearch", arama_metni, 15)
        except Exception as exc:
            son_hata = exc
            log.info("youtube aramasi basarisiz (%s): %s", arama_metni[:32], str(exc)[:120])
            continue

        adresler = [
            adres
            for adres in (
                _aday_adresi(aday) for aday in _en_iyi_adaylar(adaylar, arama_metni, 3)
            )
            if adres
        ]
        bilgi, hata = _ilk_calinabilir(adresler, bitis)
        if hata is not None:
            son_hata = hata
        if bilgi and bilgi.get("url"):
            baslik = bilgi.get("title") or sorgu
            _onbellek_koy(anahtar, bilgi["url"], baslik)
            log.info(
                "muzik kaynagi: %s | %s",
                bilgi.get("extractor_key") or "?",
                baslik[:60],
            )
            return bilgi["url"], baslik

    # 3) Son sans: SoundCloud (YouTube bloklasa bile genelde calar).
    for arama_metni in denemeler[:2]:
        if time.monotonic() > bitis:
            break
        try:
            adaylar = _ara("scsearch", arama_metni, 10)
        except Exception as exc:
            son_hata = exc
            log.info("soundcloud aramasi basarisiz: %s", str(exc)[:120])
            continue
        adresler = [
            adres
            for adres in (
                _aday_adresi(aday) for aday in _en_iyi_adaylar(adaylar, arama_metni, 2)
            )
            if adres
        ]
        bilgi, hata = _ilk_calinabilir(adresler, bitis)
        if hata is not None:
            son_hata = hata
        if bilgi and bilgi.get("url"):
            baslik = bilgi.get("title") or sorgu
            _onbellek_koy(anahtar, bilgi["url"], baslik)
            log.info("muzik kaynagi: soundcloud | %s", baslik[:60])
            return bilgi["url"], baslik

    raise RuntimeError(f"Sarki bulunamadi: {str(son_hata)[:180]}")


def _muzik_bitti(sunucu_id: int, kaynak: discord.AudioSource, hata: Exception | None) -> None:
    if hata is not None:
        log.warning("[%s] muzik durdu: %s: %s", sunucu_id, type(hata).__name__, hata)
    else:
        log.info("[%s] muzik bitti.", sunucu_id)
    muzik = MUZIKLER.get(sunucu_id)
    if muzik is not None and muzik.kaynak is kaynak:
        MUZIKLER.pop(sunucu_id, None)
        if KUYRUK.get(sunucu_id):
            _loop_calistir(_siradakini_cal(sunucu_id))


def _bot_kanali(guild: discord.Guild) -> discord.VoiceChannel | None:
    vc = guild.voice_client
    kanal = getattr(vc, "channel", None) if vc is not None else None
    return kanal if isinstance(kanal, discord.VoiceChannel) else None


async def _siradakini_cal(sunucu_id: int) -> None:
    """Kuyruktaki bir sonraki sarkiyi calar; calinamayanlari atlayip devam eder."""
    while True:
        kuyruk = KUYRUK.get(sunucu_id) or []
        if not kuyruk:
            return
        guild = bot_alici.get_guild(sunucu_id)
        if guild is None:
            kuyruk.clear()
            return
        kanal = _bot_kanali(guild)
        if kanal is None:
            kuyruk.clear()
            return
        sorgu = kuyruk.pop(0)
        try:
            await _muzik_cal(guild, kanal, sorgu)
            return
        except Exception as exc:
            log.info("[%s] siradaki sarki calinamadi (%s): %s", sunucu_id, sorgu[:40], exc)


def _muzik_durdur(sunucu_id: int) -> None:
    muzik = MUZIKLER.pop(sunucu_id, None)
    if muzik is None:
        return
    try:
        if muzik.vc.is_playing():
            muzik.vc.stop()
    except Exception as exc:
        log.info("[%s] muzik kapatilamadi: %s", sunucu_id, exc)


class YastikKaynak(discord.AudioSource):
    """Yayinin onune 1 saniyelik yastik koyar.

    Ag bir an durursa ffmpeg veri vermez ve discord.py bos kare yollar; muzik
    tam o anda kesilir. Yastik bu bosluklari yutup kesilmeyi onluyor.
    """

    def __init__(self, ic: discord.AudioSource, saniye: float = 1.0) -> None:
        self.ic = ic
        self._adet = max(1, int(saniye * 1000 / FRAME_MS))
        self._kuyruk: collections.deque[bytes] = collections.deque()
        self._dolduruldu = False
        self._bitti = False

    def read(self) -> bytes:
        if self._bitti and not self._kuyruk:
            return b""
        if not self._dolduruldu:
            self._dolduruldu = True
            for _ in range(self._adet):
                parca = self.ic.read()
                if not parca:
                    self._bitti = True
                    break
                self._kuyruk.append(parca)
        else:
            parca = self.ic.read()
            if parca:
                self._kuyruk.append(parca)
            else:
                self._bitti = True
        if not self._kuyruk:
            return b""
        return self._kuyruk.popleft()

    def is_opus(self) -> bool:
        return self.ic.is_opus()

    def cleanup(self) -> None:
        self._kuyruk.clear()
        try:
            self.ic.cleanup()
        except Exception:
            pass


async def _muzik_cal(
    guild: discord.Guild, kanal: discord.VoiceChannel, arama: str
) -> Muzik:
    if not await asyncio.to_thread(_muzik_hazirla):
        raise RuntimeError(f"Muzik altyapisi eksik: {_MUZIK_HATASI}")
    ffmpeg = MUZIK_FFMPEG

    try:
        adres, baslik = await asyncio.wait_for(
            asyncio.to_thread(_ses_bul, arama), timeout=ARAMA_SINIRI
        )
    except asyncio.TimeoutError:
        raise RuntimeError(
            f"Sarki {int(ARAMA_SINIRI)} saniyede bulunamadi "
            "(YouTube bu sunucudan yanit vermiyor). Birazdan tekrar dene."
        )
    vc = await _kanala_baglan(guild, kanal, dinleyici=True)

    kaynak: discord.AudioSource = YastikKaynak(
        discord.PCMVolumeTransformer(
            discord.FFmpegPCMAudio(
                adres,
                executable=ffmpeg,
                # -nostdin: ffmpeg'in stdin beklemesini engeller (donma),
                # -loglevel error: log boruya dolup oynatmayi kilitlemesin.
                before_options=(
                    "-nostdin -reconnect 1 -reconnect_streamed 1 "
                    "-reconnect_delay_max 5"
                ),
                options="-vn -loglevel error",
            ),
            volume=SES_SEVIYESI.get(guild.id, 1.0),
        )
    )
    if vc.is_playing():
        vc.stop()
    MUZIKLER.pop(guild.id, None)
    muzik = Muzik(guild.id, kaynak, baslik, vc, kanal.id)
    MUZIKLER[guild.id] = muzik
    vc.play(kaynak, after=lambda hata, k=kaynak: _muzik_bitti(guild.id, k, hata))
    log.info("[%s] muzik basladi: %s", guild.id, baslik)
    return muzik


# ------------------------------------------------------------------ köprü


class Kopru:
    def __init__(
        self,
        sunucu_id: int,
        alici_kanal_id: int,
        verici_kanal_id: int,
        *,
        sahip_id: int | None = None,
    ) -> None:
        self.sunucu_id = sunucu_id
        self.alici_kanal_id = alici_kanal_id
        self.verici_kanal_id = verici_kanal_id
        self.sahip_id = sahip_id          # komutu calistiran kisi; odaya girerse durmaz
        self.panel_etkilesimi: discord.Interaction | None = None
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
SON_AYARLAR: dict[int, dict[str, int]] = {}   # kanal secimleri kapatinca da kalsin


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
    sink = KopruSink(
        kaynak,
        yoksayilan_id=bot_alici.user.id if bot_alici.user else None,
    )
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

    SON_AYARLAR[kopru.sunucu_id] = {
        "alici": kopru.alici_kanal_id,
        "verici": kopru.verici_kanal_id,
        "sahip": kopru.sahip_id or 0,
    }
    return alici_kanal, verici_kanal


async def kopruyu_kapat(kopru: Kopru, *, odalardan_cik: bool = True) -> None:
    kopru.aktif = False
    kopru.nesil += 1
    kopru.oynatma_nesil += 1
    _muzik_durdur(kopru.sunucu_id)
    KUYRUK.pop(kopru.sunucu_id, None)
    await _baglantilari_temizle(kopru)

    if odalardan_cik:
        # Alici (muzik) bot BILEREK odada birakilir, sadece verici ayrilir.
        # Boylece bir sonraki /muzik-cal (ya da /kopru-ac) yeniden baglanmaz
        # ve Discord'un "odaya katildi" giris sesi bir daha calmaz.
        guild = bot_verici.get_guild(kopru.sunucu_id)
        vc = guild.voice_client if guild else None
        if vc is not None:
            try:
                await vc.disconnect(force=True)
            except Exception as exc:
                log.warning("[%s] verici odadan cikamadi: %s", kopru.sunucu_id, exc)

    kopru.vc_alici = None
    kopru.vc_verici = None
    kopru.kaynak = None
    kopru.sink = None
    KOPRULER.pop(kopru.sunucu_id, None)


async def _bildir(
    kopru: Kopru,
    metin: str,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    """Sahibine once DM'den haber verir; DM kapaliysa gizli mesaja duser."""
    if kopru.sahip_id:
        kullanici = None
        for b in (bot_alici, bot_verici):
            kullanici = b.get_user(kopru.sahip_id)
            if kullanici is not None:
                break
        if kullanici is None:
            try:
                kullanici = await bot_alici.fetch_user(kopru.sahip_id)
            except Exception as exc:
                log.info("[%s] sahip bulunamadi: %s", kopru.sunucu_id, exc)
        if kullanici is not None:
            try:
                await kullanici.send(content=metin, embed=embed, view=view)
                log.info("[%s] bildirim DM ile gonderildi.", kopru.sunucu_id)
                return
            except Exception as exc:
                log.info("[%s] DM gonderilemedi (kapali olabilir): %s", kopru.sunucu_id, exc)

    etkilesim = kopru.panel_etkilesimi
    if etkilesim is not None:
        try:
            await etkilesim.followup.send(
                metin,
                embed=embed,
                view=view,
                ephemeral=getattr(etkilesim, "guild", None) is not None,
            )
            return
        except Exception as exc:
            log.info("[%s] gizli bildirim de gonderilemedi: %s", kopru.sunucu_id, exc)
    log.info("[%s] %s", kopru.sunucu_id, metin)


async def _otomatik_durdur(kopru: Kopru, uye: discord.Member) -> None:
    ad = getattr(uye, "display_name", None) or getattr(uye, "name", "biri")
    log.info("[%s] odaya %s geldi, kopru otomatik durduruldu.", kopru.sunucu_id, ad)
    await kopruyu_kapat(kopru)

    sahip_id = kopru.sahip_id or 0
    panel = DMPanelView(kopru.sunucu_id, sahip_id) if sahip_id else None
    await _bildir(
        kopru,
        f"⏸️ **Müzik durduruldu.**\nOdaya **{ad}** geldi, yayın otomatik kapandı.",
        embed=_dm_panel_embed(kopru.sunucu_id),
        view=panel,
    )


async def _vericiyi_ayir(kopru: Kopru, sebep: str) -> None:
    """Verici botu odadan cikarir; alici (muzik) bot odada kalir.

    Yayini dinleyen sahip odadan cikinca verici botun odada durmasi anlamsiz;
    ama alici bot kaynak odada kalir, calan muzik devam eder.
    """
    kopru.aktif = False           # yeniden deneme / oynatma callback'leri dursun
    kopru.oynatma_nesil += 1
    vc = kopru.vc_verici
    kopru.vc_verici = None
    if vc is None:
        return
    try:
        if vc.is_playing():
            vc.stop()
    except Exception:
        pass
    try:
        await vc.disconnect(force=True)
    except Exception as exc:
        log.warning("[%s] verici odadan cikamadi: %s", kopru.sunucu_id, exc)
    log.info(
        "[%s] verici odadan ayrildi (%s), alici (muzik) bot odada kaldi.",
        kopru.sunucu_id,
        sebep,
    )


# ------------------------------------------------------------------- arayüz


SAYFA_BOYUTU = 24  # Discord bir secimde en fazla 25 secenek kabul eder


def _uygun_kanallar(
    bot: commands.Bot, guild: discord.Guild, *, konusmali: bool = False
) -> list[discord.VoiceChannel]:
    """Botun gorebildigi ve baglanabildigi ses kanallari."""
    uye = guild.get_member(bot.user.id) if bot.user else None
    if uye is None:
        return list(guild.voice_channels)

    kanallar: list[discord.VoiceChannel] = []
    for kanal in guild.voice_channels:
        izin = kanal.permissions_for(uye)
        if not (izin.view_channel and izin.connect):
            continue
        if konusmali and not izin.speak:
            continue
        kanallar.append(kanal)
    return kanallar


def _kanal_adi(guild_id: int, kanal_id: int | None) -> str:
    if kanal_id is None:
        return "seçilmedi"
    for b in (bot_alici, bot_verici):
        guild = b.get_guild(guild_id)
        if guild is None:
            continue
        kanal = guild.get_channel(kanal_id)
        if isinstance(kanal, discord.VoiceChannel):
            return f"🔊 {kanal.name}"
    return f"`{kanal_id}`"


def _kurulum_embed(
    guild_id: int, rol: str, alici_id: int | None, verici_id: int | None
) -> discord.Embed:
    if rol == "alici":
        embed = discord.Embed(
            title="🎧 Köprü Kurulumu — 1/2",
            description=(
                "**ALICI** botun gireceği kanalı listeden seç.\n"
                "Ses bu odadan alınır — arkadaşlarının konuştuğu oda."
            ),
            color=discord.Color.gold(),
        )
    else:
        embed = discord.Embed(
            title="🔊 Köprü Kurulumu — 2/2",
            description=(
                "**VERİCİ** botun gireceği kanalı listeden seç.\n"
                "Ses bu odada yayınlanır — senin oturacağın oda."
            ),
            color=discord.Color.gold(),
        )

    if alici_id is not None:
        embed.add_field(name="🎧 Alıcı oda", value=_kanal_adi(guild_id, alici_id), inline=True)
    if verici_id is not None:
        embed.add_field(name="🔊 Verici oda", value=_kanal_adi(guild_id, verici_id), inline=True)
    return embed


def _onay_embed(guild_id: int, alici_id: int, verici_id: int) -> discord.Embed:
    embed = discord.Embed(
        title="✅ Seçim Tamam",
        description=(
            "Kanallar doğruysa **Köprüyü Kur**'a bas.\n"
            "Yerleri karıştıysa **Yerlerini Değiştir** ile düzelt."
        ),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="🎧 Alıcı (dinlenen) oda", value=_kanal_adi(guild_id, alici_id), inline=True
    )
    embed.add_field(
        name="🔊 Verici (yayınlanan) oda", value=_kanal_adi(guild_id, verici_id), inline=True
    )
    return embed


async def _gizli_yanit(interaction: discord.Interaction, metin: str) -> None:
    """DM'de ephemeral mesaj olmadigi icin orada normal mesaj gonderir."""
    await interaction.response.send_message(
        metin, ephemeral=interaction.guild is not None
    )


def _dm_panel_embed(guild_id: int, *, sifre_gerekli: bool = True) -> discord.Embed:
    """DM'den gelen muzik panelinin durum karti."""
    ayar = SON_AYARLAR.get(guild_id) or {}
    kopru = KOPRULER.get(guild_id)
    acik = kopru is not None and kopru.aktif

    if acik:
        durum = "Durum: **müzik çalıyor** ▶️"
    elif sifre_gerekli:
        durum = "Durum: **müzik durdu** ⏸️\nDevam etmek için önce şifreni gir."
    else:
        durum = "Durum: **müzik durdu** ⏸️\nŞifre doğru ✅ — **Müziği Başlat**'a bas."

    embed = discord.Embed(
        title="🎚️ Müzik Paneli",
        description=durum,
        color=discord.Color.green() if acik else discord.Color.dark_grey(),
    )
    if ayar.get("alici"):
        embed.add_field(
            name="🎧 Alıcı oda", value=_kanal_adi(guild_id, ayar["alici"]), inline=True
        )
    if ayar.get("verici"):
        embed.add_field(
            name="🔊 Verici oda", value=_kanal_adi(guild_id, ayar["verici"]), inline=True
        )
    embed.set_footer(text="1) Şifre → 2) Müziği Başlat")
    return embed


class KanalSecView(discord.ui.View):
    """Sunucudaki ses kanallarini listeden sectirir (tek adim)."""

    def __init__(
        self,
        guild_id: int,
        rol: str,
        alici_id: int | None = None,
        verici_id: int | None = None,
        sayfa: int = 0,
    ) -> None:
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.rol = rol
        self.alici_id = alici_id
        self.verici_id = verici_id

        bot = bot_alici if rol == "alici" else bot_verici
        guild = bot.get_guild(guild_id)
        self.kanallar = (
            _uygun_kanallar(bot, guild, konusmali=(rol == "verici")) if guild is not None else []
        )
        self.sayfa_sayisi = max(1, (len(self.kanallar) + SAYFA_BOYUTU - 1) // SAYFA_BOYUTU)
        self.sayfa = max(0, min(sayfa, self.sayfa_sayisi - 1))

        if not self.kanallar:
            return

        baslangic = self.sayfa * SAYFA_BOYUTU
        dilim = self.kanallar[baslangic : baslangic + SAYFA_BOYUTU]
        secenekler: list[discord.SelectOption] = []
        for kanal in dilim:
            kisi = sum(1 for u in kanal.members if not u.bot)
            secenekler.append(
                discord.SelectOption(
                    label=kanal.name[:100],
                    value=str(kanal.id),
                    description=(f"{kisi} kişi var" if kisi else "boş")[:100],
                )
            )

        secim = discord.ui.Select(
            placeholder=(
                "Alıcı botun gireceği ses kanalı..."
                if self.rol == "alici"
                else "Verici botun gireceği ses kanalı..."
            ),
            min_values=1,
            max_values=1,
            options=secenekler,
        )
        secim.callback = self._kanal_secildi
        self.add_item(secim)

        if self.sayfa_sayisi > 1:
            geri = discord.ui.Button(
                label="◀ Önceki",
                style=discord.ButtonStyle.secondary,
                disabled=self.sayfa == 0,
            )
            geri.callback = self._geri
            self.add_item(geri)

            ileri = discord.ui.Button(
                label="Sonraki ▶",
                style=discord.ButtonStyle.secondary,
                disabled=self.sayfa >= self.sayfa_sayisi - 1,
            )
            ileri.callback = self._ileri
            self.add_item(ileri)

    # ---- sayfa gezinme

    async def _sayfaya_git(self, interaction: discord.Interaction, sayfa: int) -> None:
        yeni = KanalSecView(self.guild_id, self.rol, self.alici_id, self.verici_id, sayfa)
        await interaction.response.edit_message(
            embed=_kurulum_embed(self.guild_id, self.rol, self.alici_id, self.verici_id),
            view=yeni,
        )

    async def _geri(self, interaction: discord.Interaction) -> None:
        await self._sayfaya_git(interaction, self.sayfa - 1)

    async def _ileri(self, interaction: discord.Interaction) -> None:
        await self._sayfaya_git(interaction, self.sayfa + 1)

    # ---- secim

    async def _kanal_secildi(self, interaction: discord.Interaction) -> None:
        veriler = (interaction.data or {}).get("values") or []
        if not veriler:
            return
        kanal_id = int(veriler[0])

        if self.rol == "alici":
            guild = bot_verici.get_guild(self.guild_id)
            if guild is None or not _uygun_kanallar(bot_verici, guild, konusmali=True):
                await interaction.response.edit_message(
                    content=(
                        "❌ Verici botun konuşma izni olan ses kanalı bulunamadı. "
                        "Kanal izinlerini kontrol et."
                    ),
                    embed=None,
                    view=None,
                )
                return
            await interaction.response.edit_message(
                embed=_kurulum_embed(self.guild_id, "verici", kanal_id, None),
                view=KanalSecView(self.guild_id, "verici", alici_id=kanal_id),
            )
            return

        await interaction.response.edit_message(
            embed=_onay_embed(self.guild_id, self.alici_id, kanal_id),
            view=KopruOnayView(self.guild_id, self.alici_id, kanal_id),
        )


class KopruOnayView(discord.ui.View):
    """Secilen iki kanalla kopruyu kurar."""

    def __init__(self, guild_id: int, alici_id: int, verici_id: int) -> None:
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.alici_id = alici_id
        self.verici_id = verici_id

    @discord.ui.button(label="Köprüyü Kur", style=discord.ButtonStyle.success, emoji="🔗")
    async def kur(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(ephemeral=True)
        async with _kilit(self.guild_id):
            kopru = KOPRULER.get(self.guild_id)
            if kopru is None:
                kopru = Kopru(
                    self.guild_id,
                    self.alici_id,
                    self.verici_id,
                    sahip_id=interaction.user.id,
                )
            else:
                kopru.alici_kanal_id = self.alici_id
                kopru.verici_kanal_id = self.verici_id
                kopru.sahip_id = interaction.user.id
            kopru.panel_etkilesimi = interaction
            KOPRULER[self.guild_id] = kopru

            try:
                await kopruyu_kur(kopru)
            except asyncio.TimeoutError:
                kopru.aktif = False
                KOPRULER.pop(self.guild_id, None)
                await interaction.edit_original_response(
                    content="⚠️ Ses kanalına bağlanma zaman aşımına uğradı. Tekrar dene.",
                    embed=None,
                    view=None,
                )
                return
            except Exception as exc:
                kopru.aktif = False
                KOPRULER.pop(self.guild_id, None)
                log.exception("[%s] kopru kurulamadi", self.guild_id)
                await interaction.edit_original_response(
                    content=f"⚠️ Bağlantı hatası: `{type(exc).__name__}: {exc}`",
                    embed=None,
                    view=None,
                )
                return

        await interaction.edit_original_response(
            content=(
                "✅ Ses köprüsü bağlandı.\n"
                "Müzik paneli artık komut değil: köprü otomatik kapanınca DM'ne gelir."
            ),
            embed=None,
            view=None,
        )

    @discord.ui.button(
        label="Yerlerini Değiştir", style=discord.ButtonStyle.secondary, emoji="🔄"
    )
    async def takas(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.alici_id, self.verici_id = self.verici_id, self.alici_id
        await interaction.response.edit_message(
            embed=_onay_embed(self.guild_id, self.alici_id, self.verici_id),
            view=KopruOnayView(self.guild_id, self.alici_id, self.verici_id),
        )

    @discord.ui.button(label="İptal", style=discord.ButtonStyle.danger, emoji="✖️")
    async def iptal(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content="İptal edildi.", embed=None, view=None)


async def _dinlemeyi_ac(
    guild_id: int, sahip_id: int, etkilesim: discord.Interaction | None
) -> str:
    """Kayitli kanallarla yayini yeniden baslatir."""
    ayar = SON_AYARLAR.get(guild_id)
    if ayar is None:
        return "ℹ️ Önce `/kopru-ac` ile iki odayı seç."

    async with _kilit(guild_id):
        kopru = KOPRULER.get(guild_id)
        if kopru is not None and kopru.aktif:
            return "ℹ️ Müzik zaten çalıyor."

        if kopru is None:
            kopru = Kopru(guild_id, ayar["alici"], ayar["verici"], sahip_id=sahip_id)
        else:
            # Verici odadan ayrilmis olabilir; alici baglantisini tekrar kullaniriz
            kopru.alici_kanal_id = ayar["alici"]
            kopru.verici_kanal_id = ayar["verici"]
            kopru.sahip_id = sahip_id
        kopru.panel_etkilesimi = etkilesim
        KOPRULER[guild_id] = kopru
        try:
            await kopruyu_kur(kopru)
        except Exception as exc:
            kopru.aktif = False
            KOPRULER.pop(guild_id, None)
            log.exception("[%s] yayin acilamadi", guild_id)
            return f"⚠️ Bağlantı hatası: `{type(exc).__name__}: {exc}`"

    return "▶️ **Müzik başladı.**"


class DMPanelView(discord.ui.View):
    """DM ile gelen muzik paneli: once sifre sorar, sonra baslat secenegi sunar."""

    def __init__(self, guild_id: int, sahip_id: int) -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.sahip_id = sahip_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.sahip_id:
            await _gizli_yanit(interaction, "Bu panel başkasına ait.")
            return False
        return True

    @discord.ui.button(label="Şifre gir", style=discord.ButtonStyle.primary, emoji="🔒")
    async def sifre(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.send_modal(
            SifreModal(guild_id=self.guild_id, sahip_id=self.sahip_id, amac="dm")
        )


class DMBaslatView(discord.ui.View):
    """Sifre dogruysa gelen tek buton: muzigi yeniden baslatir."""

    def __init__(self, guild_id: int, sahip_id: int) -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.sahip_id = sahip_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.sahip_id:
            await _gizli_yanit(interaction, "Bu panel başkasına ait.")
            return False
        return True

    @discord.ui.button(
        label="Müziği Başlat", style=discord.ButtonStyle.success, emoji="▶️"
    )
    async def baslat(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True)
        sonuc = await _dinlemeyi_ac(self.guild_id, self.sahip_id, interaction)
        kopru = KOPRULER.get(self.guild_id)
        acik = kopru is not None and kopru.aktif
        await interaction.edit_original_response(
            content=sonuc,
            embed=_dm_panel_embed(self.guild_id),
            view=(
                DMDurdurView(self.guild_id, self.sahip_id)
                if acik
                else DMBaslatView(self.guild_id, self.sahip_id)
            ),
        )


class DMDurdurView(discord.ui.View):
    """Yayin acikken DM'den gelen 'Muzigi Durdur' butonu."""

    def __init__(self, guild_id: int, sahip_id: int) -> None:
        super().__init__(timeout=None)
        self.guild_id = guild_id
        self.sahip_id = sahip_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.sahip_id:
            await _gizli_yanit(interaction, "Bu panel başkasına ait.")
            return False
        return True

    @discord.ui.button(label="Müziği Durdur", style=discord.ButtonStyle.danger, emoji="⏸️")
    async def durdur(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer(thinking=True)
        kopru = KOPRULER.get(self.guild_id)
        if kopru is not None and kopru.aktif:
            await kopruyu_kapat(kopru)
            sonuc = "⏸️ **Müzik durduruldu.**"
        else:
            sonuc = "ℹ️ Müzik zaten durmuş."
        await interaction.edit_original_response(
            content=sonuc,
            embed=_dm_panel_embed(self.guild_id),
            view=DMPanelView(self.guild_id, self.sahip_id),
        )


class SifreModal(discord.ui.Modal, title="🔒 Şifre Gerekli"):
    """Kopruyu acmadan once sifre sorar. Sifre dogruysa secime gecer."""

    sifre = discord.ui.TextInput(
        label="Şifre",
        placeholder="Şifreyi buraya yaz",
        required=True,
        max_length=64,
    )

    def __init__(self, *, guild_id: int, sahip_id: int, amac: str) -> None:
        super().__init__(timeout=180)
        self.guild_id = guild_id
        self.sahip_id = sahip_id
        self.amac = amac

    async def on_submit(self, interaction: discord.Interaction) -> None:
        girilen = (self.sifre.value or "").strip()
        if girilen != KOPRU_SIFRE:
            log.info(
                "[%s] yanlis sifre denemesi: %s",
                self.guild_id,
                getattr(interaction.user, "id", "?"),
            )
            await interaction.response.send_message(
                "❌ Şifre yanlış.", ephemeral=interaction.guild is not None
            )
            return

        if self.amac == "dm":
            await interaction.response.edit_message(
                content="🔓 Şifre doğru. Müziği başlatmak için aşağıdaki butona bas.",
                embed=_dm_panel_embed(self.guild_id, sifre_gerekli=False),
                view=DMBaslatView(self.guild_id, self.sahip_id),
            )
            return

        if self.amac == "kurulum":
            guild = interaction.guild
            if guild is None or not _uygun_kanallar(bot_alici, guild):
                await interaction.response.send_message(
                    "❌ Alıcı botun görebildiği ses kanalı yok. Kanal izinlerini kontrol et.",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                content="🔓 Şifre doğru. Alıcı odasını seç:",
                embed=_kurulum_embed(self.guild_id, "alici", None, None),
                view=KanalSecView(self.guild_id, "alici"),
                ephemeral=True,
            )
            return


# ------------------------------------------------------------------ botlar

intents = discord.Intents.default()
intents.guilds = True
intents.voice_states = True

bot_alici = commands.Bot(command_prefix="!", intents=intents)
bot_verici = commands.Bot(command_prefix="!", intents=intents)

_senkronize_edildi = False


@bot_alici.tree.command(name="kopru-ac", description="Ses kanallarını listeden seçip köprüyü açar")
async def kopru_ac(interaction: discord.Interaction):
    if interaction.guild_id is None or interaction.guild is None:
        await interaction.response.send_message(
            "❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True
        )
        return

    if not _uygun_kanallar(bot_alici, interaction.guild):
        await interaction.response.send_message(
            "❌ Alıcı botun görebildiği ses kanalı yok. Kanal izinlerini kontrol et.",
            ephemeral=True,
        )
        return

    # Once sifre sorulur; dogruysa kanal secim menusu gelir.
    await interaction.response.send_modal(
        SifreModal(
            guild_id=interaction.guild_id,
            sahip_id=interaction.user.id,
            amac="kurulum",
        )
    )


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
    await interaction.edit_original_response(
        content="🛑 Köprü kapatıldı: verici oda ayrıldı, alıcı bot odada kaldı (giriş sesi çıkmasın diye)."
    )


@bot_alici.tree.command(name="muzik-cal", description="Alıcı odada şarkı çalar")
@discord.app_commands.describe(
    arama="Şarkı adı ya da YouTube / Spotify / Deezer / Apple Music bağlantısı"
)
async def muzik_cal(interaction: discord.Interaction, arama: str):
    if interaction.guild is None or interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    kopru = KOPRULER.get(guild.id)
    kanal = None
    if kopru is not None and kopru.aktif:
        aday = guild.get_channel(kopru.alici_kanal_id)
        if isinstance(aday, discord.VoiceChannel):
            kanal = aday
    if kanal is None:
        uye = guild.get_member(interaction.user.id)
        ses = getattr(uye, "voice", None) if uye is not None else None
        if ses is not None and isinstance(ses.channel, discord.VoiceChannel):
            kanal = ses.channel
    if kanal is None:
        # Bot zaten bir odada duruyorsa orada cal: yeniden baglanmaz, giris sesi cikmaz.
        kanal = _bot_kanali(guild)
    if kanal is None:
        await interaction.edit_original_response(
            content="❌ Çalacak oda yok. Önce `/kopru-ac` ile oda seç ya da bir ses kanalına gir."
        )
        return

    # Muzik zaten caliyorsa calani kesip yenisini baslatmak yerine siraya al;
    # sarki bitince _muzik_bitti -> _siradakini_cal sirayi kendisi isletir.
    aktif = _caliyor(guild.id)
    if aktif is not None:
        kuyruk = KUYRUK.setdefault(guild.id, [])
        if len(kuyruk) >= KUYRUK_SINIRI:
            await interaction.edit_original_response(
                content=(
                    f"⚠️ Kuyruk dolu ({KUYRUK_SINIRI} şarkı). "
                    "`/muzik-kes` ile temizleyip tekrar dene."
                )
            )
            return
        kuyruk.append(arama)
        await interaction.edit_original_response(
            content=(
                f"➕ Kuyruğa eklendi ({len(kuyruk)}. sırada): **{arama[:80]}**\n"
                f"Şu an çalan: **{aktif.baslik[:80]}**"
            )
        )
        return

    # "Bot dusunuyor..." yerine ne oldugunu yaz; arama uzun surse de kullanici
    # ne oldugunu goruyor.
    await interaction.edit_original_response(
        content=f"🔎 Şarkı aranıyor: **{arama[:80]}** …"
    )

    try:
        muzik = await _muzik_cal(guild, kanal, arama)
    except Exception as exc:
        log.exception("[%s] muzik calinamadi", guild.id)
        await interaction.edit_original_response(
            content=f"⚠️ Müzik çalınamadı: `{type(exc).__name__}: {exc}`"
        )
        return

    await interaction.edit_original_response(
        content=f"🎵 **{muzik.baslik}** — {kanal.mention} odasında çalıyor."
    )


@bot_alici.tree.command(
    name="muzik-kes", description="Çalan müziği keser ve kuyruğu temizler"
)
async def muzik_kes(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return
    _muzik_durdur(interaction.guild_id)
    kuyruk = KUYRUK.pop(interaction.guild_id, None) or []
    ek = f" Kuyruktan {len(kuyruk)} şarkı silindi." if kuyruk else ""
    await interaction.response.send_message(f"⏹️ Müzik kesildi.{ek}", ephemeral=True)


@bot_alici.tree.command(
    name="muzik-ses", description="Müzik ses seviyesini ayarlar (100 = normal)"
)
@discord.app_commands.describe(seviye="Yüzde olarak ses: 0 sessiz, 100 normal, 200 en yüksek")
async def muzik_ses(
    interaction: discord.Interaction,
    seviye: discord.app_commands.Range[int, 0, 200],
):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return

    oran = seviye / 100
    SES_SEVIYESI[interaction.guild_id] = oran

    muzik = MUZIKLER.get(interaction.guild_id)
    if muzik is None:
        await interaction.response.send_message(
            f"🔊 Ses **%{seviye}** olarak kaydedildi, müzik başlayınca uygulanacak.",
            ephemeral=True,
        )
        return

    if _ses_ayarla(muzik, oran):
        await interaction.response.send_message(f"🔊 Ses **%{seviye}** yapıldı.", ephemeral=True)
    else:
        await interaction.response.send_message(
            "⚠️ Ses kaynağı bulunamadı, yeni şarkıda uygulanacak.", ephemeral=True
        )


@bot_alici.tree.command(
    name="muzik-durum", description="Çalan şarkıyı, sesi ve kuyruğu gösterir"
)
async def muzik_durum(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return

    gid = interaction.guild_id
    muzik = _caliyor(gid)
    kuyruk = KUYRUK.get(gid) or []

    embed = discord.Embed(
        title="🎵 Müzik Durumu",
        color=discord.Color.blurple() if muzik is not None else discord.Color.dark_grey(),
    )
    if muzik is not None:
        embed.add_field(name="Çalan", value=muzik.baslik[:100], inline=False)
        embed.add_field(name="Oda", value=_kanal_adi(gid, muzik.kanal_id), inline=True)
        embed.add_field(
            name="Geçen süre",
            value=_sure_yazi(time.monotonic() - muzik.basladi),
            inline=True,
        )
    else:
        embed.add_field(name="Çalan", value="şu an müzik yok", inline=False)

    embed.add_field(
        name="Ses", value=f"%{int(round(SES_SEVIYESI.get(gid, 1.0) * 100))}", inline=True
    )
    if kuyruk:
        satirlar = "\n".join(f"{i + 1}. {ad[:60]}" for i, ad in enumerate(kuyruk[:10]))
        embed.add_field(name=f"Kuyruk ({len(kuyruk)})", value=satirlar, inline=False)
    else:
        embed.add_field(name="Kuyruk", value="boş", inline=False)

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot_alici.event
async def on_ready():
    global _senkronize_edildi
    log.info("[ALICI] giris yapildi: %s", bot_alici.user)
    if not _senkronize_edildi:
        try:
            await bot_alici.tree.sync()
            _senkronize_edildi = True
            log.info(
                "[/kopru-ac, /kopru-dur, /muzik-cal, /muzik-kes, "
                "/muzik-ses, /muzik-durum senkronize edildi]"
            )
        except Exception as exc:
            log.error("komut senkronizasyonu basarisiz: %s: %s", type(exc).__name__, exc)


@bot_verici.event
async def on_ready():
    log.info("[VERICI] giris yapildi: %s", bot_verici.user)


@bot_verici.event
async def on_voice_state_update(member, before, after):
    """Odaya giren/cikan kisilere gore yayini yonetir.

    * Sahip (hoparloru dinleyen) odadan cikarsa: verici bot da cikar,
      alici/muzik bot odada kalir.
    * Verici odaya baska biri girerse: gizli dinleme durur.
    """
    eski = before.channel
    yeni = after.channel
    if member.bot or (eski is None and yeni is None):
        return

    sunucu = yeni if yeni is not None else eski
    kopru = KOPRULER.get(sunucu.guild.id)
    if kopru is None or not kopru.aktif:
        return

    # 1) Yayini dinleyen sahip odadan cikti -> sadece verici bot ayrilir
    if kopru.sahip_id is not None and member.id == kopru.sahip_id:
        if eski is not None and eski.id == kopru.verici_kanal_id:
            if yeni is None or yeni.id != kopru.verici_kanal_id:
                await _vericiyi_ayir(kopru, "sahip odadan cikti")
        return

    # 2) Verici odaya baskasi girdi -> yayin durur
    if yeni is None:
        return
    if eski is not None and eski.id == yeni.id:
        return
    if yeni.id != kopru.verici_kanal_id:
        return

    await _otomatik_durdur(kopru, member)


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
    if MUZIK_FFMPEG is None:
        # Paketler eksikse arka planda kurmayi dene; bot girisini geciktirmesin.
        threading.Thread(target=_muzik_hazirla, daemon=True).start()
    else:
        log.info("muzik hazir, ffmpeg: %s", MUZIK_FFMPEG)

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
