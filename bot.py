"""Coklu sunucu ses koprusu + muzik (discord.py + discord-ext-voice-recv).

Iki bot calisir:
  * TOKEN_1 -> ALICI  : kaynak ses kanalina girer, konusanlari dinler.
  * TOKEN_2 -> VERICI : hedef ses kanalina girer, dinlenen sesi orada yayinlar.

Alici bot ayrica ayni kanalda muzik calabilir; kendi caldigi muzik tekrar
dinlenip kopruye gitmez (bot kendi sesini almaz).

Komutlar:
  /kopru-ac  : once sifre sorar, sonra iki odayi listeden secip kopruyu kurar
  /kopru-dur : kopruyu kapatir
  /muzik-cal : sarki adi (veya YouTube linki) ile muzik calar
  /muzik-kes : calan muzigi keser

Sesli komutlar (mikrofon): alici bot kanalda dinlerken "hey pvs bot ..."
  dediginizde komutu uygular. Sadece gercek kisilerin mikrofonu dinlenir;
yayin/kamera sesi ve botlar yok sayilir.

Muzik paneli slash komutu degildir: kopru otomatik kapaninca (odaya biri
 girince) sadece sahibine DM'den gelir; once sifre, sonra "Muzigi Baslat".
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zipfile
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
                timeout=300,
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

MAKS_TAMPON = FRAME_BYTES * 16  # konusmaci basina ~320 ms; jitteri yutar, gecikmeyi sinirli tutar
JITTER_BOSLUK = 0.06            # bu kadar ses gelmezse konusma bitti sayilir
TAMPON_OMRU = 4.0               # sesi kesilen konusmaciyi bu sure sonra unut
YENIDEN_DENEME_SINIRI = 5

# ------------------------------------------------------ sesli komut ayarlari

SESLI_KOMUT = (os.environ.get("SESLI_KOMUT") or "1").strip().lower() not in (
    "0",
    "false",
    "hayir",
    "kapali",
)
STT_ORNEKLEME = 16000       # Vosk 16 kHz mono ister
STT_ESIK = 700              # 16-bit tepe esigi; altindaki kareler sessiz sayilir
STT_SESSIZLIK = 0.75        # bu kadar sessizlik olursa komut bitti
STT_EN_KISA = 0.55          # bundan kisa parcalar tanimaya gitmez
STT_EN_UZUN = 7.0           # bundan uzun konusma zorla kesilip gonderilir
STT_ON_RULO = 0.30          # konusma baslamadan once tutulan tampon

SES_SEVIYESI: dict[int, float] = {}     # sunucu -> muzik sesi (1.0 = normal)
KUYRUK: dict[int, list[str]] = {}       # sunucu -> siradaki sarki istekleri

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
    """Iki PCM karesini toplar; tasarsa kirpmak yerine tum kareyi kisar.

    Eski surum 32767'de sert kirpiyordu: iki-uc kisi ayni anda konusunca
    ses surekli tavana vurup cizirti/patlama yapiyordu. Simdi tepe noktasi
    olculuyor ve sadece tasan kareler oransal olarak kisiliyor (limiter).
    """
    adet = min(len(hedef), len(eklenecek)) // 2
    if adet <= 0:
        return hedef
    sol = array("h")
    sol.frombytes(hedef[: adet * 2])
    sag = array("h")
    sag.frombytes(eklenecek[: adet * 2])
    # Toplamlar gecici listede tutulur: 32767'yi asan deger array('h') icine
    # yazilamaz, once kisip sonra yazmak gerekir.
    toplam = [sol[i] + sag[i] for i in range(adet)]
    tepe = max(max(toplam), -min(toplam))
    if tepe > 32000:
        olcek = 32000 / tepe
        toplam = [int(t * olcek) for t in toplam]
    return array("h", toplam).tobytes()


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


_DOLGU_BAS = {
    "su",
    "bu",
    "bana",
    "beni",
    "lutfen",
    "simdi",
    "hemen",
    "bir",
    "muzik",
    "muzigi",
    "sarki",
    "sarkiyi",
    "parca",
    "parcayi",
    "biraz",
    "yine",
    "tekrar",
}
_DOLGU_SON = {"yi", "i", "u", "ni", "nu", "ye", "ya"}


def _bastan_temizle(metin: str) -> str:
    kelimeler = (metin or "").split()
    while kelimeler and kelimeler[0] in _DOLGU_BAS:
        kelimeler.pop(0)
    return " ".join(kelimeler).strip()


def _sonek_temizle(metin: str) -> str:
    kelimeler = (metin or "").split()
    while kelimeler and kelimeler[-1] in _DOLGU_SON:
        kelimeler.pop()
    return " ".join(kelimeler).strip()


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
        karisim: bytes | None = None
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
                karisim = parca if karisim is None else _karistir(karisim, parca)
        return karisim if karisim is not None else SESSIZ_FRAME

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
            sunucu_id: int | None = None,
        ) -> None:
            super().__init__()
            self.kaynak = kaynak
            self.yoksayilan_id = yoksayilan_id
            self.sunucu_id = sunucu_id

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
            # Sesli komutlar sadece gercek mikrofonlardan gelir: yayin/kamera
            # sesi ve botlar dinlenmez.
            if SESLI_KOMUT and self.sunucu_id is not None and _mikrofon_mu(user):
                ASISTAN.pcm_ekle(self.sunucu_id, user.id, pcm)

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


_YTDLP_TEMEL = {
    "quiet": True,
    "no_warnings": True,
    "noprogress": True,
    "noplaylist": True,
    "skip_download": True,
    "format": "bestaudio/best",
    "nocheckcertificate": True,
    "socket_timeout": 20,
    "retries": 2,
}

# YouTube bazi IP'lerde sadece bazi istemcilere ses veriyor; sirayla hepsi
# denenir ("Sign in to confirm you're not a bot" hatasinin tek caresi bu).
_ISTEMCILER = (
    ("default", "android_vr"),
    ("ios", "android"),
    ("web_embedded", "tv_samsung", "mweb"),
    ("tv", "web_safari"),
)


def _ytdlp(ek: dict | None = None) -> "yt_dlp.YoutubeDL":
    return yt_dlp.YoutubeDL({**_YTDLP_TEMEL, **(ek or {})})


def _deezer_duzelt(sorgu: str) -> str | None:
    """Sarki adini Deezer'in ucretsiz (anahtarsiz) aramasiyla duzeltir.

    "ceza sus" gibi eksik yazimlarda dogru sanatci/sarki adini bulup YouTube
    aramasini duzeltiyor; Turkce sarkilarda isabeti ciddi artiriyor.
    """
    try:
        adres = "https://api.deezer.com/search?limit=3&q=" + urllib.parse.quote(sorgu)
        with urllib.request.urlopen(adres, timeout=8) as yanit:
            veri = json.load(yanit)
    except Exception as exc:
        log.info("deezer sorgusu atlandi: %s", str(exc)[:120])
        return None

    for kayit in veri.get("data") or []:
        baslik = (kayit.get("title") or "").strip()
        sanatci = ((kayit.get("artist") or {}).get("name") or "").strip()
        if baslik and sanatci:
            return f"{sanatci} {baslik}"
    return None


def _ara(kaynak: str, sorgu: str, adet: int = 10) -> list[dict]:
    """Arama sonuclarini baslik/sure bilgisiyle doner (video indirmeden)."""
    with _ytdlp({"extract_flat": True}) as ytdl:
        bilgi = ytdl.extract_info(f"{kaynak}{adet}:{sorgu}", download=False)
    if not bilgi:
        return []
    return [k for k in (bilgi.get("entries") or []) if k]


def _en_iyi_aday(adaylar: list[dict], sorgu: str) -> dict | None:
    """Baslik benzerligine ve sureye gore en uygun sonucu secer."""
    hedef = _sadelestir(sorgu)
    en_iyi: dict | None = None
    en_puan = 0.0
    for aday in adaylar:
        baslik = aday.get("title") or ""
        if not baslik:
            continue
        puan = difflib.SequenceMatcher(None, hedef, _sadelestir(baslik)).ratio()
        sure = aday.get("duration") or 0
        if sure:
            if sure < 25 or sure > 900:
                puan -= 0.30          # kisa reklam / 15 dakikalik mix
            elif 60 <= sure <= 480:
                puan += 0.06
        if puan > en_puan:
            en_iyi, en_puan = aday, puan
    return en_iyi


def _aday_adresi(aday: dict) -> str | None:
    for alan in ("webpage_url", "url"):
        deger = aday.get(alan)
        if isinstance(deger, str) and deger.startswith("http"):
            return deger
    kimlik = aday.get("id")
    if kimlik and len(str(kimlik)) == 11:
        return f"https://www.youtube.com/watch?v={kimlik}"
    return None


def _calinabilir(adres: str) -> dict | None:
    """Adayi ses akisina cevirir; YouTube ise istemcileri sirayla dener."""
    son_hata: Exception | None = None
    yt_istemciler = _ISTEMCILER if ("youtu" in adres) else ((),)
    for istemciler in yt_istemciler:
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


def _ses_bul(arama: str) -> tuple[str, str]:
    """Sarki adini arar ve dogrudan ses akisi adresini dondurur.

    Sirasiyla: Deezer ile isim duzeltme -> YouTube'da 10 sonuc arasindan en
    uygunu -> YouTube istemci yedekleri -> SoundCloud. yt-dlp bloklayan bir
    islem oldugu icin cagiran taraf thread'e atar.
    """
    if not _muzik_hazirla() or yt_dlp is None:
        raise RuntimeError(f"Muzik paketleri kurulu degil: {_MUZIK_HATASI}")

    sorgu = (arama or "").strip()
    if not sorgu:
        raise RuntimeError("Sarki adi bos.")

    son_hata: Exception | None = None
    bitis = time.monotonic() + 45.0

    # 1) Dogrudan link verildiyse sadece onu coz
    if sorgu.lower().startswith(("http://", "https://")):
        try:
            bilgi = _calinabilir(sorgu)
        except Exception as exc:
            raise RuntimeError(f"Link calinamadi: {str(exc)[:180]}")
        if not bilgi:
            raise RuntimeError("Linkten ses akisi alinamadi.")
        log.info("muzik kaynagi: %s", bilgi.get("extractor_key") or bilgi.get("extractor") or "?")
        return bilgi["url"], (bilgi.get("title") or sorgu)

    # 2) Arama metinlerini hazirla: yazilan + Deezer'in duzelttigi
    aramalar = [sorgu]
    duzeltilmis = _deezer_duzelt(sorgu)
    if duzeltilmis and _sadelestir(duzeltilmis) != _sadelestir(sorgu):
        aramalar.append(duzeltilmis)
    for ek in (f"{sorgu} audio", f"{sorgu} sarki"):
        aramalar.append(ek)

    for arama_metni in aramalar:
        if time.monotonic() > bitis:
            break
        try:
            adaylar = _ara("ytsearch", arama_metni)
        except Exception as exc:
            son_hata = exc
            log.info("youtube aramasi basarisiz (%s): %s", arama_metni[:32], str(exc)[:120])
            continue

        # En iyi 3 adayi sirayla dene
        sirali: list[dict] = []
        kalan = list(adaylar)
        while kalan and len(sirali) < 3:
            secilen = _en_iyi_aday(kalan, arama_metni)
            if secilen is None:
                break
            sirali.append(secilen)
            kalan.remove(secilen)

        for aday in sirali:
            adres = _aday_adresi(aday)
            if adres is None or time.monotonic() > bitis:
                continue
            try:
                bilgi = _calinabilir(adres)
            except Exception as exc:
                son_hata = exc
                continue
            if bilgi and bilgi.get("url"):
                log.info(
                    "muzik kaynagi: %s | %s",
                    bilgi.get("extractor_key") or "?",
                    (bilgi.get("title") or "")[:60],
                )
                return bilgi["url"], (bilgi.get("title") or sorgu)

    # 3) Son sans: SoundCloud
    try:
        adaylar = _ara("scsearch", duzeltilmis or sorgu, 5)
        aday = _en_iyi_aday(adaylar, sorgu)
        if aday is not None:
            adres = _aday_adresi(aday)
            if adres:
                bilgi = _calinabilir(adres)
                if bilgi and bilgi.get("url"):
                    log.info("muzik kaynagi: soundcloud | %s", (bilgi.get("title") or "")[:60])
                    return bilgi["url"], (bilgi.get("title") or sorgu)
    except Exception as exc:
        son_hata = exc
        log.info("soundcloud basarisiz: %s", str(exc)[:120])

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


def _muzik_durdur(sunucu_id: int) -> None:
    muzik = MUZIKLER.pop(sunucu_id, None)
    if muzik is None:
        return
    try:
        if muzik.vc.is_playing():
            muzik.vc.stop()
    except Exception as exc:
        log.info("[%s] muzik kapatilamadi: %s", sunucu_id, exc)


async def _muzik_cal(
    guild: discord.Guild, kanal: discord.VoiceChannel, arama: str
) -> Muzik:
    if not await asyncio.to_thread(_muzik_hazirla):
        raise RuntimeError(f"Muzik altyapisi eksik: {_MUZIK_HATASI}")
    ffmpeg = MUZIK_FFMPEG

    adres, baslik = await asyncio.to_thread(_ses_bul, arama)
    vc = await _kanala_baglan(guild, kanal, dinleyici=True)
    _asistani_dinlet(guild, vc)

    kaynak = discord.PCMVolumeTransformer(
        discord.FFmpegPCMAudio(
            adres,
            executable=ffmpeg,
            before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
            options="-vn",
        ),
        volume=SES_SEVIYESI.get(guild.id, 1.0),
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
        sunucu_id=kopru.sunucu_id,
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


# --------------------------------------------------------- ses tanima (STT)

vosk = None
_VOSK_MODEL = None
_VOSK_HATASI: Exception | None = None
_vosk_kilit = threading.RLock()
_vosk_denendi = False

VOSK_MODEL_ADI = (os.environ.get("VOSK_MODEL") or "vosk-model-small-tr-0.3").strip()
VOSK_KLASOR = (os.environ.get("VOSK_KLASOR") or "").strip() or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "vosk-model-tr"
)
VOSK_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_ADI}.zip"


def _vosk_indir(hedef: str) -> bool:
    """Turkce konusma modelini (35 MB) indirip klasore acar."""
    arsiv_yolu = hedef + ".zip"
    kok_klasor = os.path.dirname(hedef) or "."
    log.info("konusma modeli indiriliyor: %s", VOSK_URL)
    try:
        with urllib.request.urlopen(VOSK_URL, timeout=180) as kaynak, open(arsiv_yolu, "wb") as dosya:
            while True:
                parca = kaynak.read(1 << 20)
                if not parca:
                    break
                dosya.write(parca)
        with zipfile.ZipFile(arsiv_yolu) as arsiv:
            ilk = arsiv.namelist()[0].split("/")[0]
            arsiv.extractall(kok_klasor)
        cikti = os.path.join(kok_klasor, ilk)
        if os.path.abspath(cikti) != os.path.abspath(hedef):
            if os.path.isdir(hedef):
                shutil.rmtree(hedef, ignore_errors=True)
            os.replace(cikti, hedef)
    except Exception as exc:
        log.warning("konusma modeli indirilemedi: %s", exc)
        return False
    finally:
        try:
            os.remove(arsiv_yolu)
        except OSError:
            pass
    log.info("konusma modeli hazir: %s", hedef)
    return os.path.isdir(hedef)


def _sesli_kur() -> bool:
    """vosk paketini kurmayi dener (requirements guncellenmemis olsa bile)."""
    log.info("vosk paketi eksik, kuruluyor...")
    try:
        sonuc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", "vosk>=0.3.45"],
            capture_output=True,
            text=True,
            timeout=600,
        )
    except Exception as exc:
        log.warning("vosk kurulamadi: %s", exc)
        return False
    if sonuc.returncode != 0:
        log.warning("vosk kurulamadi (pip=%s): %s", sonuc.returncode, (sonuc.stderr or "")[-300:])
        return False
    return True


def _stt_hazirla() -> bool:
    """Modeli yukler; basarisiz olursa bot calismaya devam eder."""
    global vosk, _VOSK_MODEL, _VOSK_HATASI, _vosk_denendi

    if not SESLI_KOMUT:
        return False
    with _vosk_kilit:
        if _VOSK_MODEL is not None:
            return True
        if _vosk_denendi:
            return False
        _vosk_denendi = True

        sys.modules.pop("vosk", None)
        try:
            import vosk as _vosk_modul
        except Exception as exc:
            _VOSK_HATASI = exc
            if not _sesli_kur():
                log.warning("sesli komut kapali (vosk yok): %s", exc)
                return False
            sys.modules.pop("vosk", None)
            try:
                import vosk as _vosk_modul
            except Exception as exc2:
                _VOSK_HATASI = exc2
                log.warning("sesli komut kapali (vosk yuklenemedi): %s", exc2)
                return False

        vosk = _vosk_modul
        try:
            vosk.SetLogLevel(-1)
        except Exception:
            pass

        if not os.path.isdir(VOSK_KLASOR) and not _vosk_indir(VOSK_KLASOR):
            _VOSK_HATASI = _VOSK_HATASI or RuntimeError("konusma modeli indirilemedi")
            log.warning("sesli komut kapali: model yok")
            return False

        try:
            _VOSK_MODEL = vosk.Model(VOSK_KLASOR)
        except Exception as exc:
            _VOSK_HATASI = exc
            log.warning("sesli komut kapali (model yuklenemedi): %s", exc)
            return False

        log.info("sesli komut hazir (model: %s)", VOSK_MODEL_ADI)
        return True


def _16k(pcm48_stereo: bytes) -> bytes:
    """48 kHz stereo PCM'i Vosk'un istedigi 16 kHz mono'ya indirir."""
    if len(pcm48_stereo) < 6:
        return b""
    dizi = array("h")
    dizi.frombytes(pcm48_stereo[: len(pcm48_stereo) - (len(pcm48_stereo) % 2)])
    sol = dizi[0::2]
    if not sol:
        return b""
    return sol[1::3].tobytes()


def _tepe(pcm16: bytes) -> int:
    dizi = array("h")
    dizi.frombytes(pcm16)
    if not dizi:
        return 0
    return max(max(dizi), -min(dizi))


def _sessizligi_kirp(pcm16: bytes) -> bytes:
    """Bastaki ve sondaki sessiz kareleri atar."""
    dizi = array("h")
    dizi.frombytes(pcm16)
    adim = max(1, STT_ORNEKLEME // 50)  # 20 ms

    bas = 0
    while bas + adim <= len(dizi):
        parca = dizi[bas : bas + adim]
        if max(parca) >= STT_ESIK or -min(parca) >= STT_ESIK:
            break
        bas += adim

    son = len(dizi)
    while son - adim >= bas:
        parca = dizi[son - adim : son]
        if max(parca) >= STT_ESIK or -min(parca) >= STT_ESIK:
            break
        son -= adim

    if son <= bas:
        return b""
    return dizi[bas:son].tobytes()


def _yaziya_cevir(pcm16: bytes) -> str:
    if vosk is None or _VOSK_MODEL is None:
        return ""
    with _vosk_kilit:
        tanima = vosk.KaldiRecognizer(_VOSK_MODEL, STT_ORNEKLEME)
        tanima.SetWords(False)
        tanima.AcceptWaveform(pcm16)
        sonuc = json.loads(tanima.FinalResult() or "{}")
    return (sonuc.get("text") or "").strip()


class SesliAsistan:
    """Konusan kisilerin sesini toplayip komut metnine cevirir.

    Her konusmaci icin ayri tampon tutar; sessizlik baslayinca parca tek
    seferde tanimaya gonderilir (Render'in zayif CPU'sunda parca parca
    cozumlemek daha da yavas olurdu).
    """

    def __init__(self) -> None:
        self._kilit = threading.Lock()
        self._tampon: dict[tuple[int, int], bytearray] = {}
        self._son_ses: dict[tuple[int, int], float] = {}
        self._isler: queue.Queue = queue.Queue(maxsize=4)
        self._isci: threading.Thread | None = None
        self._hazir = threading.Event()

    def baslat(self) -> None:
        if not _stt_hazirla():
            return
        self._hazir.set()
        if self._isci is None:
            self._isci = threading.Thread(target=self._dongu, name="sesli-asistan", daemon=True)
            self._isci.start()
            log.info("sesli komut dinleyicisi acildi.")

    def pcm_ekle(self, sunucu_id: int, kullanici_id: int, pcm48: bytes) -> None:
        if not self._hazir.is_set() or not pcm48:
            return
        pcm = _16k(pcm48)
        if not pcm:
            return

        simdi = time.monotonic()
        anahtar = (sunucu_id, kullanici_id)
        gonderilecek: bytes | None = None

        with self._kilit:
            tampon = self._tampon.setdefault(anahtar, bytearray())
            tampon.extend(pcm)

            if _tepe(pcm) >= STT_ESIK:
                self._son_ses[anahtar] = simdi
            elif anahtar not in self._son_ses:
                # Hic konusmadi: sadece on-rulo kadar tut
                sinir = int(STT_ON_RULO * STT_ORNEKLEME) * 2
                if len(tampon) > sinir:
                    del tampon[: len(tampon) - sinir]
                return

            sinir = int((STT_EN_UZUN + STT_ON_RULO) * STT_ORNEKLEME) * 2
            if len(tampon) > sinir:
                gonderilecek = bytes(tampon)
                tampon.clear()
                self._son_ses.pop(anahtar, None)
            elif simdi - self._son_ses.get(anahtar, simdi) >= STT_SESSIZLIK:
                gonderilecek = bytes(tampon)
                tampon.clear()
                self._son_ses.pop(anahtar, None)

        if gonderilecek:
            self._kuyruga_ekle(anahtar, gonderilecek)

    def _kuyruga_ekle(self, anahtar: tuple[int, int], pcm16: bytes) -> None:
        temiz = _sessizligi_kirp(pcm16)
        if len(temiz) < int(STT_EN_KISA * STT_ORNEKLEME) * 2:
            return
        try:
            self._isler.put_nowait((anahtar, temiz))
        except queue.Full:
            log.info("[sesli] kuyruk dolu, parca atlandi.")

    def _dongu(self) -> None:
        while True:
            anahtar, pcm = self._isler.get()
            try:
                metin = _yaziya_cevir(pcm)
            except Exception as exc:
                log.warning("[sesli] cozumleme hatasi: %s", exc)
                continue
            if not metin:
                continue
            log.info("[sesli] duyulan: %s", metin)
            govde = _uyandirma_temizle(metin)
            if not govde:
                continue  # sadece uyandirma kelimesi duyuldu, komut yok
            log.info("[sesli] komut: %s", govde)
            _komutu_baslat(anahtar[0], anahtar[1], govde)


ASISTAN = SesliAsistan()

_UYANDIRMA = (
    "hey pvs bot",
    "hey pvs",
    "hey pives",
    "hey pivs",
    "hey peves",
    "hej pvs",
    "pvs bot",
    "pvs",
    "pives",
    "pivs",
)

_MUZIK_CAL = ("cal", "muzik ac", "muzik cal", "sarki ac", "sarki cal", "oynat")
_MUZIK_DURDUR = ("durdur", "duraklat", "kes", "muzigi durdur", "sarkiyi durdur", "stop")
_MUZIK_DEVAM = ("devam", "devam et", "calmaya devam", "resume")
_MUZIK_GEC = ("gec", "sonraki", "sonraki sarki", "atla", "skip", "sarki gec")
_SES_AC = ("sesi ac", "sesi yukselt", "sesi arttir", "ses ac")
_SES_KIS = ("sesi kis", "sesi azalt", "sesi dusur")
_GEL = ("gel", "buraya gel", "odaya gel", "sese gel", "kanala gel")
_CIK = ("cik", "odadan cik", "sesten cik", "ayril")
_CEK = ("cek", "getir", "yanima cek", "sese cek", "sese al", "buraya cek")
_AT = ("at", "disari at", "odadan at", "sesten at", "kov")
_SUSTUR = ("sustur", "mikrofonu kapat", "mute")
_SUSTUR_AC = ("susturmayi ac", "susturmayi kaldir", "mikrofonu ac", "unmute")
_SAGIR = ("sagirlastir", "kulakligi kapat", "deafen")
_SAGIR_AC = ("sagirlastirmayi ac", "sagirlastirmayi kaldir", "undeafen")
_ODA_AC = ("oda ac", "kanal ac", "oda olustur", "yeni oda")
_ODA_ADI = ("oda adi", "kanal adi", "odanin adini", "oda ismini")
_DUYURU = ("duyuru", "mesaj gonder", "herkese soyle", "yaz")


def _uyandirma_temizle(metin: str) -> str | None:
    """Metinde uyandirma kelimesi varsa geri kalan komutu dondurur."""
    sade = _sadelestir(metin)
    if not sade:
        return None
    cevreli = f" {sade} "
    for ifade in _UYANDIRMA:
        yer = cevreli.find(f" {ifade} ")
        if yer >= 0:
            return cevreli[yer + len(ifade) + 2 :].strip()
    return None


def _komut_ayristir(govde: str) -> tuple[str, dict]:
    """"hey pvs bot" sonrasindaki Turkce metni eyleme cevirir."""
    g = _sadelestir(govde)
    if not g:
        return "", {}
    s = f" {g} "

    def _kalani(ifade: str) -> tuple[str, str] | None:
        yer = s.find(f" {ifade} ")
        if yer < 0:
            return None
        return s[:yer].strip(), s[yer + len(ifade) + 2 :].strip()

    def _ilk(ifadeler: tuple[str, ...]) -> tuple[str, str, str] | None:
        # Uzun ifadeler once denenir: "odadan at", "at"tan once eslesmeli.
        for ifade in sorted(ifadeler, key=len, reverse=True):
            bulundu = _kalani(ifade)
            if bulundu is not None:
                return ifade, bulundu[0], bulundu[1]
        return None

    for ifadeler, eylem in ((_ODA_ADI, "oda_adi"), (_ODA_AC, "oda_ac")):
        bulundu = _ilk(ifadeler)
        if bulundu:
            _, once, sonra = bulundu
            return eylem, {"ad": sonra or once}

    for ifadeler, eylem in (
        (_SUSTUR_AC, "sustur_ac"),
        (_SUSTUR, "sustur"),
        (_SAGIR_AC, "sagir_ac"),
        (_SAGIR, "sagir"),
    ):
        bulundu = _ilk(ifadeler)
        if bulundu:
            _, once, sonra = bulundu
            ad = _sonek_temizle(_bastan_temizle(once)) or _bastan_temizle(sonra)
            return eylem, {"ad": ad}

    for ifadeler, eylem in (
        (_MUZIK_GEC, "gec"),
        (_MUZIK_DEVAM, "devam"),
        (_MUZIK_DURDUR, "durdur"),
        (_SES_AC, "ses_ac"),
        (_SES_KIS, "ses_kis"),
        (_GEL, "gel"),
        (_CIK, "cik"),
    ):
        if _ilk(ifadeler):
            return eylem, {}

    for ifadeler, eylem in ((_CEK, "cek"), (_AT, "at")):
        bulundu = _ilk(ifadeler)
        if bulundu:
            _, once, sonra = bulundu
            ad = (
                _sonek_temizle(_bastan_temizle(once))
                or _bastan_temizle(sonra)
                or once
                or sonra
            )
            if ad:
                return eylem, {"ad": _sonek_temizle(ad)}

    bulundu = _ilk(_MUZIK_CAL)
    if bulundu:
        _, once, sonra = bulundu
        # "cal bir sarki" gibi temizleme sonrasi bos kalan durumda ham metin
        arama = _bastan_temizle(sonra) or sonra or _bastan_temizle(once) or once
        if arama:
            return "cal", {"arama": arama}

    bulundu = _ilk(_DUYURU)
    if bulundu:
        _, once, sonra = bulundu
        metin = sonra or once
        if metin:
            return "duyuru", {"metin": metin}

    return "", {}


def _mikrofon_mu(user) -> bool:
    """Yayin/kamera acik kisilerin sesi mikrofon degil; komut sayilmaz."""
    durum = getattr(user, "voice", None)
    if durum is None:
        return False
    if getattr(durum, "self_stream", False) or getattr(durum, "self_video", False):
        return False
    return True


def _uye_bul(guild: discord.Guild, ad: str) -> discord.Member | None:
    hedef = _sadelestir(ad)
    if not hedef:
        return None

    adaylar: dict[str, discord.Member] = {}
    for uye in guild.members:
        if uye.bot:
            continue
        for etiket in (uye.display_name, uye.name, getattr(uye, "global_name", None) or ""):
            sade = _sadelestir(etiket)
            if sade:
                adaylar.setdefault(sade, uye)

    if hedef in adaylar:
        return adaylar[hedef]

    for sade, uye in adaylar.items():
        if sade.startswith(hedef) or hedef in sade.split():
            return uye

    yakin = difflib.get_close_matches(hedef, list(adaylar), n=1, cutoff=0.72)
    if yakin:
        return adaylar[yakin[0]]

    # "ali yi sese cek" gibi fazladan kelimeleri atarak bastan sona dogru dene
    kelimeler = hedef.split()
    for uzunluk in range(len(kelimeler) - 1, 0, -1):
        kisa = " ".join(kelimeler[:uzunluk])
        if kisa in adaylar:
            return adaylar[kisa]
        for sade, uye in adaylar.items():
            if sade.startswith(kisa):
                return uye
        yakin = difflib.get_close_matches(kisa, list(adaylar), n=1, cutoff=0.75)
        if yakin:
            return adaylar[yakin[0]]
    return None


def _bot_kanali(guild: discord.Guild) -> discord.VoiceChannel | None:
    vc = guild.voice_client
    kanal = getattr(vc, "channel", None) if vc is not None else None
    return kanal if isinstance(kanal, discord.VoiceChannel) else None


def _sesli_kanal(guild: discord.Guild, uye) -> discord.VoiceChannel | None:
    durum = getattr(uye, "voice", None) if uye is not None else None
    kanal = getattr(durum, "channel", None) if durum is not None else None
    if isinstance(kanal, discord.VoiceChannel):
        return kanal
    kopru = KOPRULER.get(guild.id)
    if kopru is not None and kopru.aktif:
        aday = guild.get_channel(kopru.alici_kanal_id)
        if isinstance(aday, discord.VoiceChannel):
            return aday
    return _bot_kanali(guild)


def _asistani_dinlet(guild: discord.Guild, vc) -> None:
    """Muzik calarken de sesli komutlar dinlensin."""
    if not SESLI_KOMUT or voice_recv is None or not isinstance(vc, voice_recv.VoiceRecvClient):
        return
    if vc.is_listening():
        return
    try:
        vc.listen(
            KopruSink(None, sunucu_id=guild.id, yoksayilan_id=bot_alici.user.id if bot_alici.user else None)
        )
        log.info("[%s] sesli komut dinlemeye basladi.", guild.id)
    except Exception as exc:
        log.info("[%s] sesli komut dinlenemedi: %s", guild.id, exc)


def _komutu_baslat(sunucu_id: int, kullanici_id: int, govde: str) -> None:
    loop = getattr(bot_alici, "loop", None)
    if loop is None or loop.is_closed():
        return
    try:
        asyncio.run_coroutine_threadsafe(_sesli_komut(sunucu_id, kullanici_id, govde), loop)
    except RuntimeError:
        pass


async def _sesli_yanit(uye, metin: str) -> None:
    if uye is None:
        log.info("[sesli] %s", metin)
        return
    try:
        await uye.send(metin)
    except Exception as exc:
        log.info("[sesli] yanit gonderilemedi: %s", exc)


async def _muzik_gec(sunucu_id: int) -> str:
    kuyruk = KUYRUK.get(sunucu_id) or []
    muzik = MUZIKLER.pop(sunucu_id, None)
    if muzik is not None:
        try:
            muzik.vc.stop()
        except Exception:
            pass
    if not kuyruk:
        return "⏭️ Şarkıyı kestim, sırada başka şarkı yok."
    await _siradakini_cal(sunucu_id)
    return "⏭️ Geçtim, sıradaki şarkıya başladım."


async def _siradakini_cal(sunucu_id: int) -> None:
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
    except Exception as exc:
        log.info("[%s] siradaki sarki calinamadi: %s", sunucu_id, exc)
        await _siradakini_cal(sunucu_id)


async def _eylemi_uygula(guild: discord.Guild, uye, eylem: str, veri: dict) -> str:
    gid = guild.id

    if eylem == "cal":
        arama = veri.get("arama") or ""
        if gid in MUZIKLER:
            KUYRUK.setdefault(gid, []).append(arama)
            return f"➕ Sıraya ekledim: **{arama}**"
        kanal = _sesli_kanal(guild, uye)
        if kanal is None:
            return "❌ Çalacak ses kanalı yok. Önce bir odaya gir ya da köprüyü aç."
        muzik = await _muzik_cal(guild, kanal, arama)
        return f"🎵 **{muzik.baslik}** çalıyor."

    if eylem == "durdur":
        muzik = MUZIKLER.get(gid)
        if muzik is None:
            return "ℹ️ Çalan bir şey yok."
        muzik.vc.pause()
        return "⏸️ Durdurdum."

    if eylem == "devam":
        muzik = MUZIKLER.get(gid)
        if muzik is None:
            return "ℹ️ Çalan bir şey yok."
        muzik.vc.resume()
        return "▶️ Devam ediyorum."

    if eylem == "gec":
        return await _muzik_gec(gid)

    if eylem in ("ses_ac", "ses_kis"):
        muzik = MUZIKLER.get(gid)
        if muzik is None:
            return "ℹ️ Çalan bir şey yok."
        eski = SES_SEVIYESI.get(gid, 1.0)
        yeni = min(2.0, eski * 1.3) if eylem == "ses_ac" else max(0.1, eski / 1.3)
        SES_SEVIYESI[gid] = yeni
        if hasattr(muzik.kaynak, "volume"):
            muzik.kaynak.volume = yeni
        return f"🔊 Ses %{int(yeni * 100)}."

    if eylem == "gel":
        kopru = KOPRULER.get(gid)
        if kopru is not None and kopru.aktif:
            return "ℹ️ Köprü açıkken oda değiştiremem. Önce köprüyü kapat."
        kanal = getattr(getattr(uye, "voice", None), "channel", None)
        if not isinstance(kanal, discord.VoiceChannel):
            return "❌ Önce bir ses kanalına gir."
        vc = await _kanala_baglan(guild, kanal, dinleyici=True)
        _asistani_dinlet(guild, vc)
        return f"✅ **{kanal.name}** odasına geldim."

    if eylem == "cik":
        kopru = KOPRULER.get(gid)
        if kopru is not None and kopru.aktif:
            await kopruyu_kapat(kopru)
            return "🛑 Köprüyü kapattım, odadan çıktım."
        vc = guild.voice_client
        if vc is None:
            return "ℹ️ Zaten seste değilim."
        await vc.disconnect(force=True)
        return "👋 Çıktım."

    if eylem == "cek":
        hedef = _uye_bul(guild, veri.get("ad") or "")
        if hedef is None:
            return f"❌ **{veri.get('ad')}** diye birini bulamadım."
        kanal = _sesli_kanal(guild, uye)
        if kanal is None:
            return "❌ Çekecek oda yok, önce bir ses kanalına gir."
        await hedef.move_to(kanal)
        return f"➡️ **{hedef.display_name}** → **{kanal.name}**"

    if eylem == "at":
        hedef = _uye_bul(guild, veri.get("ad") or "")
        if hedef is None:
            return f"❌ **{veri.get('ad')}** diye birini bulamadım."
        await hedef.move_to(None)
        return f"⏏️ **{hedef.display_name}** sesten atıldı."

    if eylem in ("sustur", "sustur_ac", "sagir", "sagir_ac"):
        ad = veri.get("ad") or ""
        hedef = (_uye_bul(guild, ad) if ad else None) or uye
        if hedef is None:
            return "❌ Kime uygulayacağımı anlamadım."
        if eylem == "sustur":
            await hedef.edit(mute=True)
            return f"🔇 **{hedef.display_name}** susturuldu."
        if eylem == "sustur_ac":
            await hedef.edit(mute=False)
            return f"🔊 **{hedef.display_name}** susturması açıldı."
        if eylem == "sagir":
            await hedef.edit(deafen=True)
            return f"🔈 **{hedef.display_name}** sağırlaştırıldı."
        await hedef.edit(deafen=False)
        return f"🔉 **{hedef.display_name}** sağırlaştırması açıldı."

    if eylem == "oda_ac":
        ad = veri.get("ad") or "Yeni Oda"
        yeni = await guild.create_voice_channel(ad)
        return f"➕ **{yeni.name}** odası açıldı."

    if eylem == "oda_adi":
        vc = guild.voice_client
        kanal = getattr(vc, "channel", None) if vc is not None else None
        if not isinstance(kanal, discord.VoiceChannel):
            return "❌ Seste değilim, adını değiştireceğim oda yok."
        ad = veri.get("ad") or "Oda"
        await kanal.edit(name=ad)
        return f"✏️ Oda adı **{ad}** oldu."

    if eylem == "duyuru":
        metin = veri.get("metin") or ""
        if not metin:
            return "❌ Yazacak bir şey duymadım."
        kanal = guild.system_channel
        if kanal is None:
            for aday in guild.text_channels:
                if aday.permissions_for(guild.me).send_messages:
                    kanal = aday
                    break
        if kanal is None:
            return "❌ Mesaj atacak yazı kanalı bulamadım."
        await kanal.send(metin)
        return f"📝 **{kanal.name}** kanalına yazdım."

    return ""


async def _sesli_komut(sunucu_id: int, kullanici_id: int, govde: str) -> None:
    guild = bot_alici.get_guild(sunucu_id)
    if guild is None:
        return
    uye = guild.get_member(kullanici_id)
    eylem, veri = _komut_ayristir(govde)
    if not eylem:
        await _sesli_yanit(uye, f"🤔 Anlamadım: *{govde}*")
        return
    try:
        yanit = await _eylemi_uygula(guild, uye, eylem, veri)
    except discord.Forbidden:
        yanit = "❌ İznim yetmiyor. Botun **Üyeleri Taşı**, **Üyeleri Sustur** ve **Kanalları Yönet** izinleri olmalı."
    except Exception as exc:
        log.exception("[sesli] komut hatasi")
        yanit = f"⚠️ Yapamadım: {type(exc).__name__}: {exc}"
    if yanit:
        await _sesli_yanit(uye, yanit)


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
    await interaction.edit_original_response(content="🛑 Köprü kapatıldı, botlar odalardan ayrıldı.")


@bot_alici.tree.command(name="muzik-cal", description="Alıcı odada şarkı çalar")
@discord.app_commands.describe(arama="Şarkı adı veya YouTube bağlantısı")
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
        await interaction.edit_original_response(
            content="❌ Çalacak oda yok. Önce `/kopru-ac` ile oda seç ya da bir ses kanalına gir."
        )
        return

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


@bot_alici.tree.command(name="muzik-kes", description="Çalan müziği keser")
async def muzik_kes(interaction: discord.Interaction):
    if interaction.guild_id is None:
        await interaction.response.send_message("❌ Bu komut sadece sunucu içinde çalışır.", ephemeral=True)
        return
    _muzik_durdur(interaction.guild_id)
    await interaction.response.send_message("⏹️ Müzik kesildi.", ephemeral=True)


@bot_alici.event
async def on_ready():
    global _senkronize_edildi
    log.info("[ALICI] giris yapildi: %s", bot_alici.user)
    if not _senkronize_edildi:
        try:
            await bot_alici.tree.sync()
            _senkronize_edildi = True
            log.info("[/kopru-ac, /kopru-dur, /muzik-cal, /muzik-kes senkronize edildi]")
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

    if SESLI_KOMUT:
        # Model (35 MB) ilk acilista inip yuklenir; bot girisini bekletmez.
        threading.Thread(target=ASISTAN.baslat, daemon=True).start()
    else:
        log.info("sesli komut kapali (SESLI_KOMUT=0).")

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
