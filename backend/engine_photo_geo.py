#!/usr/bin/env python3
"""
TFAEL-OMNI v2.0 — Mesin Geolokasi Foto (OSINT).

Menentukan lokasi TEMPAT pada sebuah foto. Langkah pertama membaca koordinat GPS dari
metadata foto, tanpa AI. Langkah kedua bersifat opsional: model vision menebak lokasi dari
isi gambar dan boleh meminta potongan gambar yang diperbesar, paling banyak MAX_STEPS langkah.

Fitur ini bukan pengenal orang. Pengaman yang berlaku di berkas ini:

- Mati secara bawaan. Aktif hanya dengan OMNI_PHOTO_GEO=1, dan selalu mati saat OMNI_AIRGAP=1.
- Foto diproses di memori saja. Tidak ada yang ditulis ke disk maupun ke frontend/uploads/.
- Foto di-encode ulang sebelum dikirim ke model, sehingga EXIF, XMP, IPTC, profil warna,
  dan data tambahan di belakang gambar tidak ikut terkirim.
- Setiap pencarian masuk audit log: siapa, kapan, alasan, dan hash foto. Isi foto tidak dicatat.
- Jawaban model disaring: hanya data lokasi yang diteruskan, dan radius di bawah
  MIN_RADIUS_M hanya diterima bila buktinya kuat.
- Pemakaian AI dibatasi kuota per pengguna per 24 jam (OMNI_PHOTO_GEO_QUOTA).

Penyamaran orang memakai YOLO, yang opsional (pip install ultralytics). Bila terpasang, orang
di foto disamarkan sebelum foto disimpan di memori, dan foto yang subjek utamanya orang ditolak.
Bila tidak terpasang, pengguna wajib menyatakan bahwa subjek utama foto bukan orang, dan model
diminta menolak foto potret.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import secrets
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import admin

PERM = "run_photo_geo"

MAX_UPLOAD_BYTES = 12 * 1024 * 1024  # ukuran berkas foto asli
MAX_BODY_BYTES = 17 * 1024 * 1024    # badan JSON; base64 menambah kira-kira sepertiga
MAX_PIXELS = 60_000_000
STORE_MAX_SIDE = 4096   # salinan di memori, sumber potongan zoom
SEND_MAX_SIDE = 1568    # sisi terpanjang gambar yang dikirim ke model
MAX_STEPS = 6
MAX_TOKENS = 6000
MAX_CANDIDATES = 3
MIN_RADIUS_M = 250.0    # radius lebih kecil dari ini hanya untuk bukti yang kuat
DEFAULT_QUOTA = 20
QUOTA_WINDOW_HOURS = 24
JOB_TTL_S = 3600        # job dibuang dari memori sesudah satu jam
IMAGE_TTL_S = 900       # foto dibuang dari memori sesudah 15 menit, atau begitu AI selesai
MAX_JOBS = 200

AUDIT_CATEGORY = "OSINT"
ACTION_UPLOAD = "Geolokasi foto: unggah"
ACTION_AI = "Geolokasi foto: pertajam AI"
ACTION_VERDICT = "Geolokasi foto: tandai"
ACTION_MAP = "Geolokasi foto: kirim ke peta C4ISR"
VERDICTS = ("terverifikasi", "salah")
MAP_COLOR = "#93ad57"

PEOPLE_CONF = 0.25          # ambang deteksi orang; sengaja rendah supaya lebih banyak yang tersamarkan
PEOPLE_MAIN_SHARE = 0.25    # satu orang menutupi bagian sebesar ini dari foto = subjek utama
PEOPLE_TOTAL_SHARE = 0.40   # atau semua orang bersama-sama menutupi bagian sebesar ini

Reply = Tuple[Dict[str, Any], int]


# ------------------------------------------------------------------ Konfigurasi

def _env_on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _pillow_ok() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except Exception:
        return False


def availability() -> Tuple[bool, str, str]:
    """Kembalikan (aktif, kode, pesan). Dibaca tiap permintaan, jadi mengikuti environment terkini."""
    if not _env_on("OMNI_PHOTO_GEO"):
        return False, "FEATURE_OFF", "Geolokasi Foto tidak diaktifkan di server ini (OMNI_PHOTO_GEO)."
    if _env_on("OMNI_AIRGAP"):
        return False, "AIRGAP", "Mode air-gap aktif, jadi Geolokasi Foto dimatikan."
    if not _pillow_ok():
        return False, "NO_PILLOW", "Pustaka Pillow tidak terpasang di server."
    return True, "OK", ""


def daily_quota() -> int:
    try:
        return max(0, int(os.environ.get("OMNI_PHOTO_GEO_QUOTA", "").strip() or DEFAULT_QUOTA))
    except ValueError:
        return DEFAULT_QUOTA


def allowed(sess: Dict[str, Any]) -> bool:
    return bool(admin.perms_for(sess["role"]).get(PERM, False))


def quota_for(username: str) -> Dict[str, int]:
    """Kuota AI satu pengguna, dihitung dari audit log dalam 24 jam terakhir."""
    limit = daily_quota()
    since = (datetime.now(timezone.utc) - timedelta(hours=QUOTA_WINDOW_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    used = admin.count_actions(username, AUDIT_CATEGORY, ACTION_AI, "DIMULAI", since)
    return {"limit": limit, "used": used, "left": max(0, limit - used), "window_hours": QUOTA_WINDOW_HOURS}


# ---------------------------------------------------------------- Penyedia model

class ProviderError(RuntimeError):
    """Penyedia model gagal menjawab. Pesannya aman ditampilkan ke pengguna."""


class ClaudeProvider:
    """Penyedia bawaan: Claude lewat Messages API. Kunci hanya dibaca dari environment variable."""

    name = "claude"
    RETRY_CODES = (429, 500, 502, 503, 529)
    RETRY_WAIT_S = (2.0, 6.0)

    def model(self) -> str:
        return os.environ.get("OMNI_PHOTO_GEO_MODEL", "").strip()

    def ready(self) -> Tuple[bool, str]:
        if not self.model():
            return False, "Model belum diatur (OMNI_PHOTO_GEO_MODEL)."
        if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
            return False, "Kunci API belum diatur (ANTHROPIC_API_KEY)."
        return True, ""

    def complete(self, system: str, turns: List[Dict[str, Any]], max_tokens: int) -> str:
        """Kirim percakapan dan kembalikan teks jawaban. Tiap giliran: role, text, dan image (JPEG) opsional."""
        messages = []
        for turn in turns:
            content: List[Dict[str, Any]] = []
            if turn.get("image"):
                content.append({"type": "image", "source": {
                    "type": "base64", "media_type": "image/jpeg",
                    "data": base64.b64encode(turn["image"]).decode("ascii")}})
            content.append({"type": "text", "text": turn["text"]})
            messages.append({"role": turn["role"], "content": content})
        body = json.dumps({"model": self.model(), "max_tokens": max_tokens,
                           "system": system, "messages": messages}).encode("utf-8")
        base_url = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/")
        request = urllib.request.Request(
            base_url + "/v1/messages", data=body, method="POST",
            headers={"content-type": "application/json",
                     "x-api-key": os.environ.get("ANTHROPIC_API_KEY", "").strip(),
                     "anthropic-version": os.environ.get("ANTHROPIC_VERSION", "2023-06-01")})
        attempts = len(self.RETRY_WAIT_S) + 1
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=180) as response:
                    answer = json.load(response)
                break
            except urllib.error.HTTPError as exc:
                if exc.code in self.RETRY_CODES and attempt < attempts - 1:
                    time.sleep(self.RETRY_WAIT_S[attempt])
                    continue
                raise ProviderError(f"Penyedia model menolak permintaan (HTTP {exc.code}): "
                                    f"{_api_error_message(exc)}") from None
            except (urllib.error.URLError, TimeoutError, OSError, ValueError):
                if attempt < attempts - 1:
                    time.sleep(self.RETRY_WAIT_S[attempt])
                    continue
                raise ProviderError("Penyedia model tidak bisa dihubungi.") from None
        if answer.get("stop_reason") == "refusal":
            raise ProviderError("Model menolak memproses foto ini.")
        text = "".join(block.get("text", "") for block in answer.get("content", [])
                       if isinstance(block, dict) and block.get("type") == "text")
        if not text.strip():
            raise ProviderError(f"Model tidak memberi jawaban (stop_reason={answer.get('stop_reason')}).")
        return text


def _api_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", "replace")
    except Exception:
        return ""
    try:
        return _txt(json.loads(raw)["error"]["message"], 200)
    except (ValueError, KeyError, TypeError):
        return _txt(raw, 200)


# Penyedia lain cukup didaftarkan di sini dan dipilih lewat OMNI_PHOTO_GEO_PROVIDER.
PROVIDERS: Dict[str, Callable[[], Any]] = {"claude": ClaudeProvider}


def get_provider() -> Optional[Any]:
    factory = PROVIDERS.get(os.environ.get("OMNI_PHOTO_GEO_PROVIDER", "").strip().lower() or "claude")
    return factory() if factory else None


# ------------------------------------------------------------------------ Gambar

class ImageError(ValueError):
    """Foto tidak bisa dipakai. Pesannya aman ditampilkan ke pengguna."""


def _dms(value: Any) -> Optional[float]:
    try:
        deg, minute, sec = (float(part) for part in value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    result = deg + minute / 60 + sec / 3600
    return result if math.isfinite(result) else None


def _ref(value: Any) -> str:
    if isinstance(value, bytes):
        value = value.decode("ascii", "replace")
    return str(value or "").strip().upper()[:1]


def valid_coord(lat: float, lon: float) -> bool:
    return (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180
            and not (lat == 0 and lon == 0))


def read_gps(img: Any) -> Optional[Dict[str, float]]:
    """Baca koordinat GPS dari EXIF gambar Pillow. None bila tidak ada atau rusak."""
    try:
        gps = img.getexif().get_ifd(0x8825)
        lat, lon = _dms(gps.get(2)), _dms(gps.get(4))
        if lat is None or lon is None:
            return None
        if _ref(gps.get(1)) == "S":
            lat = -lat
        if _ref(gps.get(3)) == "W":
            lon = -lon
        if not valid_coord(lat, lon):
            return None
        out = {"lat": lat, "lon": lon}
        try:
            error_m = float(gps.get(31))  # GPSHPositioningError, bila kamera mencatatnya
            if math.isfinite(error_m) and error_m > 0:
                out["error_m"] = error_m
        except (TypeError, ValueError, ZeroDivisionError):
            pass
        return out
    except Exception:
        return None


def load_image(raw: bytes) -> Tuple[Any, Optional[Dict[str, float]]]:
    """Buka foto dan kembalikan (gambar RGB bersih, GPS dari metadata).

    Gambar hasil sudah diputar mengikuti orientasi EXIF dan tidak lagi membawa metadata apa pun.
    """
    from PIL import Image, ImageOps

    try:
        img = Image.open(io.BytesIO(raw))
        if (img.format or "").upper() not in ("JPEG", "MPO", "PNG", "WEBP"):
            raise ImageError("Format foto tidak didukung. Pakai JPEG, PNG, atau WebP.")
        width, height = img.size
        if width * height > MAX_PIXELS:
            raise ImageError("Resolusi foto terlalu besar. Perkecil dulu.")
        if min(width, height) < 64:
            raise ImageError("Foto terlalu kecil untuk dianalisis.")
        gps = read_gps(img)
        rgb = ImageOps.exif_transpose(img).convert("RGB")
    except ImageError:
        raise
    except Exception:
        raise ImageError("Berkas tidak bisa dibaca sebagai foto.") from None
    rgb.thumbnail((STORE_MAX_SIDE, STORE_MAX_SIDE))
    clean = Image.new("RGB", rgb.size)  # salin piksel saja; info dan metadata tidak ikut
    clean.paste(rgb)
    return clean, gps


def encode_jpeg(img: Any, max_side: Optional[int] = None, quality: int = 90) -> bytes:
    """Encode gambar Pillow menjadi JPEG tanpa metadata, bila perlu diperkecil lebih dulu."""
    if max_side and max(img.size) > max_side:
        img = img.copy()
        img.thumbnail((max_side, max_side))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=quality)
    return out.getvalue()


def sanitize_for_model(raw: bytes, max_side: int = SEND_MAX_SIDE) -> bytes:
    """JPEG persis seperti yang dikirim ke model pada langkah pertama. Dipakai juga oleh tools/uji_geolokasi.py."""
    image, _ = load_image(raw)
    return encode_jpeg(image, max_side)


def parse_box(value: Any) -> Optional[Tuple[float, float, float, float]]:
    """Kotak zoom [x0, y0, x1, y1] dalam pecahan 0..1. None bila tidak sah."""
    try:
        x0, y0, x1, y1 = (float(part) for part in value)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(part) for part in (x0, y0, x1, y1)):
        return None
    x0, x1 = sorted((min(1.0, max(0.0, x0)), min(1.0, max(0.0, x1))))
    y0, y1 = sorted((min(1.0, max(0.0, y0)), min(1.0, max(0.0, y1))))
    if x1 - x0 < 0.02 or y1 - y0 < 0.02:
        return None
    return x0, y0, x1, y1


def crop_jpeg(img: Any, box: Tuple[float, float, float, float]) -> bytes:
    """Potong bagian gambar untuk zoom. Potongan kecil diperbesar supaya detailnya terbaca."""
    width, height = img.size
    x0, y0, x1, y1 = box
    part = img.crop((int(x0 * width), int(y0 * height),
                     max(int(x0 * width) + 1, int(x1 * width)), max(int(y0 * height) + 1, int(y1 * height))))
    longest = max(part.size)
    if longest < 800:
        scale = min(3.0, 800 / longest)
        part = part.resize((max(1, round(part.size[0] * scale)), max(1, round(part.size[1] * scale))))
    return encode_jpeg(part, SEND_MAX_SIDE)


# ------------------------------------------------------------- Penyamaran orang

class PeopleDetectorError(RuntimeError):
    """Pendeteksi orang terpasang tetapi gagal. Foto tidak boleh diteruskan tanpa disamarkan."""


def people_blur_available() -> bool:
    """True bila pendeteksi orang (YOLO lewat ultralytics) terpasang. Tidak memuat modelnya."""
    try:
        return importlib.util.find_spec("ultralytics") is not None
    except (ImportError, ValueError):
        return False


def detect_people(image: Any) -> List[Tuple[float, float, float, float]]:
    """Kotak (x0, y0, x1, y1) tiap orang di gambar, dalam piksel. Memakai pendeteksi di forensic_ai."""
    import forensic_ai

    result = forensic_ai.detect_objects(encode_jpeg(image, quality=92), conf=PEOPLE_CONF)
    if not result.get("available") or result.get("error"):
        raise PeopleDetectorError(str(result.get("reason") or result.get("error") or "tidak tersedia"))
    boxes = []
    for det in result.get("detections", []):
        if det.get("label") == "person":
            x0, y0, x1, y1 = (float(v) for v in det["bbox"])
            boxes.append((x0, y0, x1, y1))
    return boxes


def people_are_main_subject(size: Tuple[int, int], boxes: List[Tuple[float, float, float, float]]) -> bool:
    """True bila orang mendominasi foto, yaitu foto potret atau foto kelompok dari dekat."""
    area = float(size[0] * size[1])
    shares = [max(0.0, x1 - x0) * max(0.0, y1 - y0) / area for x0, y0, x1, y1 in boxes]
    return bool(shares) and (max(shares) >= PEOPLE_MAIN_SHARE or sum(shares) >= PEOPLE_TOTAL_SHARE)


def blur_people(image: Any, boxes: List[Tuple[float, float, float, float]]) -> Any:
    """Samarkan tiap kotak orang dengan mosaik kasar lalu blur, sehingga tidak bisa dikenali lagi."""
    from PIL import Image, ImageFilter

    out = image.copy()
    width, height = out.size
    for x0, y0, x1, y1 in boxes:
        pad_x, pad_y = (x1 - x0) * 0.08, (y1 - y0) * 0.08
        left, top = max(0, int(x0 - pad_x)), max(0, int(y0 - pad_y))
        right, bottom = min(width, int(x1 + pad_x) + 1), min(height, int(y1 + pad_y) + 1)
        if right - left < 2 or bottom - top < 2:
            continue
        region = out.crop((left, top, right, bottom))
        w, h = region.size
        block = max(1.0, min(w, h) / 5)  # kira-kira lima kotak mosaik pada sisi terpendek
        small = region.resize((max(1, round(w / block)), max(1, round(h / block))), Image.BILINEAR)
        region = small.resize((w, h), Image.NEAREST).filter(ImageFilter.GaussianBlur(max(2.0, block / 2)))
        out.paste(region, (left, top))
    return out


# ----------------------------------------------------------------- Jawaban model

SYSTEM_PROMPT = (
    "Kamu membantu analis menentukan lokasi TEMPAT pengambilan sebuah foto, hanya dari petunjuk "
    "visual tempat itu: papan nama, tulisan, marka dan rambu jalan, gaya bangunan, vegetasi, "
    "bentang alam, dan arah bayangan.\n\n"
    "Aturan:\n"
    "- Abaikan orang di dalam foto. Jangan mengenali, menyebut, menggambarkan, atau menebak "
    "identitas siapa pun.\n"
    "- Kode wilayah pada pelat kendaraan boleh dipakai sebagai petunjuk, tetapi jangan menuliskan "
    "nomor pelat.\n"
    "- Jika subjek utama foto adalah orang, misalnya potret atau swafoto, tolak dengan "
    '{"aksi": "jawab", "ditolak": "subjek_orang"}.\n'
    "- Tulis narasi dan bukti dalam bahasa Indonesia, singkat, dan hanya tentang petunjuk lokasi.\n\n"
    "Kamu bekerja paling banyak %(steps)d langkah. Di tiap langkah, jawab HANYA dengan satu objek "
    "JSON tanpa teks lain, yaitu salah satu dari tiga bentuk ini.\n\n"
    "1. Minta potongan gambar yang diperbesar:\n"
    '{"narasi": "apa yang sedang diperiksa", "aksi": "zoom", "kotak": [x0, y0, x1, y1]}\n'
    "kotak berisi pecahan 0 sampai 1 dari lebar dan tinggi foto asli, dengan (0, 0) di pojok kiri atas.\n\n"
    "2. Beri jawaban akhir, paling banyak tiga kandidat, yang paling mungkin lebih dulu:\n"
    '{"narasi": "ringkasan singkat", "aksi": "jawab", "kandidat": [{"lat": angka, "lon": angka, '
    '"radius_m": angka, "tempat": "nama tempat singkat", "wilayah": "kota, provinsi, negara", '
    '"yakin": "tinggi|sedang|rendah", "bukti": ["petunjuk 1", "petunjuk 2"]}]}\n\n'
    "3. Nyatakan tidak tahu:\n"
    '{"narasi": "ringkasan singkat", "aksi": "jawab", "tidak_diketahui": true, "bukti": ["alasan"]}\n\n'
    "radius_m adalah radius ketidakpastian yang jujur dalam meter: lokasi sebenarnya harus sangat "
    "mungkin berada di dalamnya. Radius di bawah 250 m hanya untuk bukti yang kuat, misalnya papan "
    "nama yang terbaca jelas dan cocok dengan satu tempat. Radius besar yang benar lebih baik "
    "daripada radius kecil yang salah. Jika petunjuknya tidak cukup, nyatakan tidak tahu."
)


def _txt(value: Any, limit: int) -> str:
    """Rapikan teks dari luar: satu baris, tanpa karakter kontrol, dipotong sampai batas."""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return ""
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())
    return text[:limit]


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Ambil objek JSON pertama dari jawaban model, walau dibungkus teks lain."""
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start >= 0:
        try:
            obj, _ = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        start = text.find("{", start + 1)
    return None


def level_for(radius_m: float) -> str:
    """Tingkat ketelitian yang diturunkan dari radius."""
    if radius_m <= 1_000:
        return "jalan"
    if radius_m <= 25_000:
        return "kota"
    if radius_m <= 200_000:
        return "wilayah"
    return "negara"


def _evidence(value: Any) -> List[str]:
    items = value if isinstance(value, list) else []
    return [text for text in (_txt(item, 160) for item in items[:6]) if text]


def normalize_candidate(raw: Any) -> Optional[Dict[str, Any]]:
    """Saring satu kandidat dari model. Hanya data lokasi yang diteruskan; None bila tidak sah."""
    if not isinstance(raw, dict):
        return None
    lat, lon, radius = _num(raw.get("lat")), _num(raw.get("lon")), _num(raw.get("radius_m"))
    if lat is None or lon is None or not valid_coord(lat, lon):
        return None
    if radius is None or radius <= 0:
        return None  # radius wajib ada; kandidat tanpa radius tidak ditampilkan
    confidence = _txt(raw.get("yakin"), 10).lower()
    if confidence not in ("tinggi", "sedang", "rendah"):
        confidence = "rendah"
    evidence = _evidence(raw.get("bukti"))
    if radius < MIN_RADIUS_M and not (confidence == "tinggi" and len(evidence) >= 2):
        radius = MIN_RADIUS_M
    radius = float(min(max(radius, 10.0), 20_000_000.0))
    return {
        "lat": round(lat, 6), "lon": round(lon, 6), "radius_m": round(radius),
        "tempat": _txt(raw.get("tempat"), 120), "wilayah": _txt(raw.get("wilayah"), 120),
        "yakin": confidence, "bukti": evidence, "tingkat": level_for(radius), "sumber": "ai",
    }


def normalize_answer(obj: Dict[str, Any]) -> Dict[str, Any]:
    """Ubah jawaban akhir model menjadi {candidates, unknown, reasons, rejected}."""
    if obj.get("ditolak"):
        return {"candidates": [], "unknown": False, "reasons": [], "rejected": "subjek_orang"}
    if obj.get("tidak_diketahui"):
        return {"candidates": [], "unknown": True, "reasons": _evidence(obj.get("bukti")), "rejected": ""}
    raw_list = obj.get("kandidat")
    if not isinstance(raw_list, list):
        raw_list = [obj] if "lat" in obj else []  # bentuk tunggal tanpa pembungkus kandidat
    candidates = [c for c in (normalize_candidate(raw) for raw in raw_list) if c][:MAX_CANDIDATES]
    if not candidates:
        return {"candidates": [], "unknown": True, "rejected": "",
                "reasons": ["Model tidak memberi koordinat dan radius yang sah."]}
    return {"candidates": candidates, "unknown": False, "reasons": [], "rejected": ""}


def metadata_candidate(gps: Dict[str, float]) -> Dict[str, Any]:
    """Kandidat dari koordinat GPS di metadata foto, tanpa AI."""
    radius = float(min(max(gps.get("error_m", 100.0), 10.0), 20_000_000.0))
    return {
        "lat": round(gps["lat"], 6), "lon": round(gps["lon"], 6), "radius_m": round(radius),
        "tempat": "Koordinat dari metadata foto", "wilayah": "", "yakin": "sedang",
        "bukti": ["Tag GPS di EXIF foto. Metadata bisa disunting, jadi cocokkan dengan isi gambar."],
        "tingkat": level_for(radius), "sumber": "metadata",
    }


def run_agent(provider: Any, image: Any, on_narration: Callable[[str], None],
              max_steps: int = MAX_STEPS) -> Dict[str, Any]:
    """Jalankan agen geolokasi: model boleh meminta zoom sampai batas langkah, lalu wajib menjawab."""
    system = SYSTEM_PROMPT % {"steps": max_steps}
    turns: List[Dict[str, Any]] = [{
        "role": "user", "image": encode_jpeg(image, SEND_MAX_SIDE),
        "text": f"Di mana foto ini diambil? Ini langkah 1 dari {max_steps}.",
    }]
    for step in range(1, max_steps + 1):
        reply = provider.complete(system, turns, MAX_TOKENS)
        obj = extract_json(reply)
        if obj is None:
            raise ProviderError("Jawaban model tidak bisa dibaca.")
        narration = _txt(obj.get("narasi"), 280)
        if narration:
            on_narration(narration)
        if obj.get("aksi") != "zoom":
            return {**normalize_answer(obj), "steps": step}
        if step == max_steps:
            break
        note = f"Ini langkah {step + 1} dari {max_steps}."
        if step + 1 == max_steps:
            note += " Ini langkah terakhir, jadi beri jawaban akhir."
        turns.append({"role": "assistant", "text": reply.strip()})
        box = parse_box(obj.get("kotak"))
        if box is None:
            turns.append({"role": "user", "text": "Kotak tidak sah, jadi tidak ada potongan. " + note})
        else:
            turns.append({"role": "user", "image": crop_jpeg(image, box),
                          "text": "Ini potongan yang diperbesar. " + note})
    return {"candidates": [], "unknown": True, "rejected": "", "steps": max_steps,
            "reasons": ["Batas langkah tercapai sebelum model memberi jawaban."]}


# --------------------------------------------------------------------------- Job

_JOBS: Dict[str, Dict[str, Any]] = {}
_LOCK = threading.Lock()


def _err(message: str, code: str, status: int) -> Reply:
    return {"ok": False, "error": message, "code": code}, status


def _purge_locked(now: float) -> None:
    """Buang job dan foto yang sudah lewat masa simpannya. Panggil sambil memegang _LOCK."""
    for job_id in [j for j, job in _JOBS.items()
                   if job["status"] != "running" and now - job["created"] > JOB_TTL_S]:
        del _JOBS[job_id]
    for job in _JOBS.values():
        if job["status"] != "running" and job["image"] is not None and now - job["created"] > IMAGE_TTL_S:
            job["image"] = None
    idle = sorted((job["created"], j) for j, job in _JOBS.items() if job["status"] != "running")
    for _, job_id in idle[:max(0, len(_JOBS) - MAX_JOBS)]:
        del _JOBS[job_id]


def _purge() -> None:
    with _LOCK:
        _purge_locked(time.time())


def _public(job_id: str, job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "ok": True, "job_id": job_id, "status": job["status"], "sha256": job["sha256"],
        "narration": list(job["narration"]), "candidates": [dict(c) for c in job["candidates"]],
        "unknown": job["unknown"], "reasons": list(job["reasons"]), "rejected": job["rejected"],
        "error": job["error"], "steps": job["steps"], "has_image": job["image"] is not None,
        "people_blurred": job["people_blurred"],
    }


def _owned_locked(job_id: Any, username: str) -> Optional[Dict[str, Any]]:
    job = _JOBS.get(job_id) if isinstance(job_id, str) else None
    return job if job and job["owner"] == username else None


def _clean_reason(value: Any) -> str:
    return _txt(value, 200).replace("|", "/")


def info(sess: Dict[str, Any]) -> Dict[str, Any]:
    """Status fitur untuk satu pengguna. Dipakai web untuk memutuskan apa yang ditampilkan."""
    if not allowed(sess):
        return {"ok": True, "allowed": False, "enabled": False, "code": "FORBIDDEN",
                "reason": "Peran Anda tidak memiliki izin Geolokasi Foto."}
    enabled, code, reason = availability()
    out: Dict[str, Any] = {"ok": True, "allowed": True, "enabled": enabled, "code": code, "reason": reason,
                           "ai_ready": False, "ai_reason": "", "people_blur": people_blur_available(),
                           "max_bytes": MAX_UPLOAD_BYTES, "max_steps": MAX_STEPS}
    if enabled:
        provider = get_provider()
        if provider is None:
            out["ai_reason"] = "Penyedia model tidak dikenal (OMNI_PHOTO_GEO_PROVIDER)."
        else:
            out["ai_ready"], out["ai_reason"] = provider.ready()
            out["provider"], out["model"] = provider.name, provider.model()
        out["quota"] = quota_for(sess["username"])
    return out


def start(sess: Dict[str, Any], ip: str, payload: Dict[str, Any]) -> Reply:
    """Terima foto, baca GPS dari metadata, dan buat job. Belum ada panggilan ke model di sini."""
    enabled, code, reason_off = availability()
    if not enabled:
        return _err(reason_off, code, 409)
    reason = _clean_reason(payload.get("reason"))
    if len(reason) < 5:
        return _err("Alasan pencarian wajib diisi, minimal 5 karakter.", "NO_REASON", 400)
    can_blur = people_blur_available()
    if not can_blur and payload.get("no_people") is not True:
        return _err("Nyatakan dulu bahwa subjek utama foto bukan orang.", "NO_CONFIRM", 400)
    image_b64 = payload.get("image_b64")
    if not isinstance(image_b64, str) or not image_b64:
        return _err("Parameter image_b64 diperlukan.", "NO_IMAGE", 400)
    try:
        raw = base64.b64decode(image_b64, validate=True)
    except (binascii.Error, ValueError):
        return _err("image_b64 tidak valid.", "BAD_IMAGE", 400)
    if len(raw) > MAX_UPLOAD_BYTES:
        return _err(f"Foto lebih dari {MAX_UPLOAD_BYTES // (1024 * 1024)} MB. Perkecil dulu.", "TOO_LARGE", 413)
    sha256 = hashlib.sha256(raw).hexdigest()
    try:
        image, gps = load_image(raw)
    except ImageError as exc:
        return _err(str(exc), "BAD_IMAGE", 400)
    del raw
    action, target = f"{ACTION_UPLOAD} | alasan: {reason}", f"sha256:{sha256}"
    people_blurred: Optional[int] = None  # None = pendeteksi tidak terpasang, jadi tidak ada penyamaran
    if can_blur:
        try:
            boxes = detect_people(image)
        except Exception as exc:
            if not isinstance(exc, PeopleDetectorError):
                traceback.print_exc()
            admin.log_action(sess["username"], AUDIT_CATEGORY, action, target, "GAGAL", ip, "Pendeteksi orang gagal")
            return _err("Pendeteksi orang gagal, jadi foto tidak diproses.", "PEOPLE_DETECTOR_FAILED", 500)
        if people_are_main_subject(image.size, boxes):
            admin.log_action(sess["username"], AUDIT_CATEGORY, action, target, "DITOLAK", ip,
                             "Subjek utama foto adalah orang")
            return _err("Foto ditolak karena subjek utamanya orang. Fitur ini hanya untuk lokasi tempat.",
                        "PEOPLE_MAIN_SUBJECT", 400)
        image = blur_people(image, boxes)  # hanya versi tersamar yang disimpan dan dikirim
        people_blurred = len(boxes)
    job_id = secrets.token_urlsafe(16)
    job = {
        "owner": sess["username"], "created": time.time(), "status": "ready", "sha256": sha256,
        "reason": reason, "image": encode_jpeg(image, quality=92), "narration": [],
        "candidates": [metadata_candidate(gps)] if gps else [], "unknown": False, "reasons": [],
        "rejected": "", "error": "", "steps": 0, "people_blurred": people_blurred,
    }
    with _LOCK:
        _purge_locked(job["created"])
        _JOBS[job_id] = job
        out = _public(job_id, job)
    timer = threading.Timer(IMAGE_TTL_S + 0.5, _purge)  # foto dibuang tepat waktu walau tidak ada permintaan lagi
    timer.daemon = True
    timer.start()
    blur_note = "pendeteksi tidak terpasang" if people_blurred is None else f"{people_blurred} orang"
    admin.log_action(sess["username"], AUDIT_CATEGORY, action, target, "SUKSES", ip,
                     f"{image.size[0]}x{image.size[1]} px, GPS di metadata: {'ada' if gps else 'tidak ada'}, "
                     f"penyamaran orang: {blur_note}")
    return out, 200


def refine(sess: Dict[str, Any], ip: str, payload: Dict[str, Any]) -> Reply:
    """Jalankan agen AI untuk job yang sudah ada. Memakai satu kuota per percobaan."""
    enabled, code, reason_off = availability()
    if not enabled:
        return _err(reason_off, code, 409)
    provider = get_provider()
    if provider is None:
        return _err("Penyedia model tidak dikenal (OMNI_PHOTO_GEO_PROVIDER).", "AI_NOT_READY", 409)
    ready, why = provider.ready()
    if not ready:
        return _err(why, "AI_NOT_READY", 409)
    username = sess["username"]
    job_id = payload.get("job_id")
    with _LOCK:
        _purge_locked(time.time())
        job = _owned_locked(job_id, username)
        if job is None:
            return _err("Pencarian tidak ditemukan atau sudah kedaluwarsa.", "NO_JOB", 404)
        if job["status"] not in ("ready", "error"):
            return _err("Pencarian ini sedang atau sudah dijalankan.", "BAD_STATE", 409)
        if job["image"] is None:
            return _err("Foto sudah dihapus dari memori server. Unggah ulang.", "IMAGE_GONE", 410)
        if any(j["status"] == "running" and j["owner"] == username for j in _JOBS.values()):
            return _err("Masih ada pencarian Anda yang berjalan.", "BUSY", 409)
        target, action = f"sha256:{job['sha256']}", f"{ACTION_AI} | alasan: {job['reason']}"
        quota = quota_for(username)
        if quota["left"] <= 0:
            admin.log_action(username, AUDIT_CATEGORY, action, target, "DITOLAK", ip,
                             f"Kuota {quota['limit']} per {QUOTA_WINDOW_HOURS} jam habis")
            return _err(f"Kuota AI Anda habis ({quota['limit']} per {QUOTA_WINDOW_HOURS} jam).", "QUOTA", 429)
        admin.log_action(username, AUDIT_CATEGORY, action, target, "DIMULAI", ip,
                         f"penyedia: {provider.name}, model: {provider.model()}")
        job.update(status="running", error="", narration=[], steps=0, unknown=False, reasons=[], rejected="")
        quota = {**quota, "used": quota["used"] + 1, "left": quota["left"] - 1}
    threading.Thread(target=_run_job, args=(job_id, provider, username, ip), daemon=True).start()
    return {"ok": True, "job_id": job_id, "status": "running", "quota": quota}, 200


def _narrate(job_id: str, text: str) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job is not None:
            job["narration"].append(text)


def _log_end(username: str, action: str, target: str, result: str, ip: str, detail: str) -> None:
    """Catat akhir sebuah percobaan AI. Dicatat sebelum status job berubah, dan galat pencatatan
    tidak boleh membuat job menggantung di status berjalan."""
    try:
        admin.log_action(username, AUDIT_CATEGORY, action, target, result, ip, detail)
    except Exception:
        traceback.print_exc()


def _run_job(job_id: str, provider: Any, username: str, ip: str) -> None:
    """Badan thread: jalankan agen, simpan hasil, lalu buang foto dari memori."""
    with _LOCK:
        job = _JOBS.get(job_id)
        image_bytes = job["image"] if job else None
    if job is None or image_bytes is None:
        return
    target, action = f"sha256:{job['sha256']}", f"{ACTION_AI} | alasan: {job['reason']}"
    try:
        from PIL import Image
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
        result = run_agent(provider, image, lambda text: _narrate(job_id, text))
    except Exception as exc:
        if isinstance(exc, ProviderError):
            message = str(exc)
        else:
            traceback.print_exc()
            message = "Terjadi galat saat memproses foto."
        _log_end(username, action, target, "GAGAL", ip, message[:200])
        with _LOCK:
            job.update(status="error", error=message)  # foto dipertahankan sampai IMAGE_TTL_S agar bisa dicoba lagi
            _purge_locked(time.time())
        return
    if result["rejected"]:
        detail = "Ditolak model: subjek utama foto adalah orang"
    else:
        detail = f"{len(result['candidates'])} kandidat dari AI, {result['steps']} langkah"
    _log_end(username, action, target, "SELESAI", ip, detail)
    with _LOCK:
        kept = [c for c in job["candidates"] if c["sumber"] == "metadata"]
        job.update(status="done", image=None, steps=result["steps"], unknown=result["unknown"],
                   reasons=result["reasons"], rejected=result["rejected"],
                   candidates=(kept + result["candidates"])[:MAX_CANDIDATES])


def job_status(sess: Dict[str, Any], job_id: Any) -> Reply:
    with _LOCK:
        _purge_locked(time.time())
        job = _owned_locked(job_id, sess["username"])
        if job is None:
            return _err("Pencarian tidak ditemukan atau sudah kedaluwarsa.", "NO_JOB", 404)
        return _public(job_id, job), 200


def set_verdict(sess: Dict[str, Any], ip: str, payload: Dict[str, Any]) -> Reply:
    """Analis menandai satu kandidat sebagai terverifikasi atau salah. Tercatat di audit log."""
    verdict, index = payload.get("verdict"), payload.get("index")
    if verdict not in VERDICTS:
        return _err("verdict harus 'terverifikasi' atau 'salah'.", "BAD_VERDICT", 400)
    job_id = payload.get("job_id")
    with _LOCK:
        job = _owned_locked(job_id, sess["username"])
        if job is None:
            return _err("Pencarian tidak ditemukan atau sudah kedaluwarsa.", "NO_JOB", 404)
        if job["status"] == "running":
            return _err("Tunggu sampai pencarian selesai.", "BAD_STATE", 409)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(job["candidates"]):
            return _err("Kandidat tidak ditemukan.", "BAD_INDEX", 400)
        candidate = job["candidates"][index]
        if candidate.get("on_map"):
            return _err("Kandidat ini sudah dikirim ke peta C4ISR, jadi tandanya tidak bisa diubah. "
                        "Bila keliru, hapus anotasinya di C4ISR.", "ALREADY_SENT", 409)
        candidate["verdict"] = verdict
        sha256, out = job["sha256"], _public(job_id, job)
    admin.log_action(sess["username"], AUDIT_CATEGORY, f"{ACTION_VERDICT} {verdict}", f"sha256:{sha256}",
                     "SUKSES", ip, f"kandidat {index + 1} ({candidate['sumber']}): {candidate['lat']}, "
                     f"{candidate['lon']} radius {candidate['radius_m']} m")
    return out, 200


def _add_annotation(**kwargs: Any) -> Dict[str, Any]:
    """Simpan satu anotasi peta C4ISR. Diimpor di sini supaya modul ini tetap ringan saat dipakai tools/."""
    from engine_map import add_map_annotation

    return add_map_annotation(**kwargs)


def _map_label(candidate: Dict[str, Any], username: str) -> str:
    """Label anotasi. Popup peta menampilkannya sebagai HTML, jadi karakter markup dibuang."""
    radius = candidate["radius_m"]
    radius_text = f"{radius} m" if radius < 1000 else f"{radius / 1000:.1f} km"
    place = candidate["tempat"] or "tanpa nama tempat"
    label = f"Geolokasi foto: {place} (radius {radius_text}, diverifikasi {username})"
    return " ".join(re.sub(r"[<>&\"'`]", " ", label).split())[:160]


def send_to_map(sess: Dict[str, Any], ip: str, payload: Dict[str, Any]) -> Reply:
    """Kirim kandidat yang sudah ditandai terverifikasi ke peta C4ISR sebagai lingkaran radius dan pin."""
    enabled, code, reason_off = availability()
    if not enabled:
        return _err(reason_off, code, 409)
    job_id, index = payload.get("job_id"), payload.get("index")
    with _LOCK:
        job = _owned_locked(job_id, sess["username"])
        if job is None:
            return _err("Pencarian tidak ditemukan atau sudah kedaluwarsa.", "NO_JOB", 404)
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(job["candidates"]):
            return _err("Kandidat tidak ditemukan.", "BAD_INDEX", 400)
        candidate = job["candidates"][index]
        if candidate.get("verdict") != "terverifikasi":
            return _err("Hanya kandidat yang sudah ditandai terverifikasi yang bisa dikirim ke peta.",
                        "NOT_VERIFIED", 409)
        if candidate.get("on_map"):
            return _err("Kandidat ini sudah ada di peta C4ISR.", "ALREADY_SENT", 409)
        candidate["on_map"] = True  # ditandai lebih dulu supaya dua permintaan bersamaan tidak mengirim dua kali
        sha256 = job["sha256"]
    common = {"lat": candidate["lat"], "lon": candidate["lon"], "label": _map_label(candidate, sess["username"]),
              "color": MAP_COLOR, "created_by": sess["username"]}
    try:
        circle = _add_annotation(kind="circle", radius_m=candidate["radius_m"], **common)
        time.sleep(0.005)  # id anotasi berbasis waktu; jeda kecil mencegah pin menimpa lingkarannya
        pin = _add_annotation(kind="marker", radius_m=0.0, **common)
    except Exception:
        traceback.print_exc()
        with _LOCK:
            candidate["on_map"] = False
        return _err("Anotasi peta tidak bisa disimpan.", "MAP_FAILED", 500)
    admin.log_action(sess["username"], AUDIT_CATEGORY, ACTION_MAP, f"sha256:{sha256}", "SUKSES", ip,
                     f"kandidat {index + 1} ({candidate['sumber']}): {candidate['lat']}, {candidate['lon']} "
                     f"radius {candidate['radius_m']} m; anotasi {circle.get('anno_id')}, {pin.get('anno_id')}")
    with _LOCK:
        return _public(job_id, job), 200

