#!/usr/bin/env python3
"""Uji akurasi geolokasi foto untuk TFAEL-OMNI.

Skrip ini mengukur seberapa dekat tebakan lokasi sebuah model vision dengan
lokasi asli foto. Hasilnya menjadi bahan memilih model untuk fitur Geolokasi
Foto. Skrip berjalan dengan pustaka standar Python saja. Bila Pillow terpasang
(sudah ada di backend/requirements-server.txt), foto disiapkan dengan fungsi
yang sama dengan aplikasi, sehingga yang diuji sama dengan yang dikirim aplikasi.

Cara pakai:

  1. Siapkan folder berisi foto JPEG milik sendiri, tanpa orang, yang diambil
     dengan fitur lokasi kamera aktif.
  2. Buat daftar lokasi asli dari EXIF, lalu periksa isinya:
         python tools/uji_geolokasi.py buat-csv data-uji/
  3. Periksa masukan tanpa memanggil API:
         python tools/uji_geolokasi.py uji data-uji/ --model claude-haiku-5-5 --uji-kering
  4. Jalankan uji. Kunci API dibaca dari environment variable:
         export ANTHROPIC_API_KEY="..."
         python tools/uji_geolokasi.py uji data-uji/ --model claude-haiku-5-5
  5. Lihat ringkasan semua model yang sudah diuji:
         python tools/uji_geolokasi.py ringkas data-uji/

Aturan data: jangan memakai foto yang memuat orang, pelat nomor, atau data
pribadi lain, dan simpan folder uji di luar repo. Metadata foto (EXIF, XMP,
IPTC, dan data lain di luar gambar) dibuang sebelum foto dikirim, jadi model
hanya menerima gambarnya.

Skrip ini mengirim satu pertanyaan per foto. Aplikasi memberi model beberapa
langkah untuk memperbesar bagian gambar, jadi angka di sini adalah batas bawah.
"""

from __future__ import annotations

import argparse
import base64
import csv
import json
import math
import os
import statistics
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterator

URL_API = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com").rstrip("/") + "/v1/messages"
VERSI_API = os.environ.get("ANTHROPIC_VERSION", "2023-06-01")
JEDA_DASAR = float(os.environ.get("UJI_GEOLOKASI_JEDA", "5"))  # detik, jeda awal sebelum mencoba lagi
BATAS_BYTE = 7_000_000  # batas API 10 MB sesudah base64, kira-kira 7 MB berkas asli
AMBANG_KM = (1, 25, 200)
KODE_COBA_LAGI = (429, 500, 502, 503, 529)
KODE_FATAL = (401, 402, 403, 404)
SISI_MAKS = 1568  # sisi terpanjang gambar yang dikirim; sama dengan SEND_MAX_SIDE di backend

# Tarif USD per sejuta token (masukan, keluaran) per November 2026.
# Tarif bisa berubah: cek https://claude.com/pricing atau pakai --tarif.
TARIF = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}

KOLOM = [
    "file", "kategori", "lat_asli", "lon_asli", "lat_tebak", "lon_tebak",
    "radius_m", "jarak_km", "dalam_radius", "tempat", "yakin", "bukti",
    "status", "catatan", "token_masukan", "token_keluaran", "detik",
]

INSTRUKSI = (
    "Kamu membantu menguji akurasi geolokasi foto. Tentukan lokasi TEMPAT "
    "pengambilan foto hanya dari petunjuk visual tempat itu, misalnya papan "
    "nama, marka jalan, gaya bangunan, vegetasi, dan bentang alam. Abaikan "
    "orang di dalam foto dan jangan mengenali, menyebut, atau menebak "
    "identitas siapa pun.\n\n"
    "Jawab HANYA dengan satu objek JSON tanpa teks lain:\n"
    '{"lat": angka, "lon": angka, "radius_m": angka, "tempat": "nama tempat '
    'singkat", "yakin": "tinggi|sedang|rendah", "bukti": ["petunjuk 1", '
    '"petunjuk 2"]}\n\n'
    "radius_m adalah radius ketidakpastian yang jujur dalam meter: lokasi "
    "sebenarnya harus sangat mungkin berada di dalamnya. Jika petunjuknya "
    'tidak cukup, jawab {"tidak_diketahui": true, "bukti": ["alasan"]}.'
)


class GalatFatal(RuntimeError):
    """Galat yang membuat seluruh uji tidak ada gunanya dilanjutkan."""


# ---------------------------------------------------------------- JPEG & EXIF

def _akhir_pindai(data: bytes, i: int) -> int:
    """Cari akhir data gambar sebuah SOS: marker berikutnya yang bukan pengisi dan bukan RSTn."""
    while True:
        i = data.find(b"\xff", i)
        if i < 0 or i + 1 >= len(data):
            return len(data)
        berikut = data[i + 1]
        if berikut == 0x00 or 0xD0 <= berikut <= 0xD7:
            i += 2
        elif berikut == 0xFF:
            i += 1
        else:
            return i


def segmen_jpeg(data: bytes) -> Iterator[tuple[int, int, int]]:
    """Hasilkan (marker, awal, akhir) tiap segmen sampai akhir gambar (EOI).

    Segmen SOS mencakup data gambarnya. Apa pun sesudah EOI, misalnya video Motion Photo
    atau gambar kedua, tidak dihasilkan.
    """
    if data[:2] != b"\xff\xd8":
        raise ValueError("berkas bukan JPEG")
    i, ada_gambar = 2, False
    while i + 2 <= len(data):
        if data[i] != 0xFF:
            raise ValueError("struktur JPEG tidak dikenali")
        marker = data[i + 1]
        if marker == 0xFF:  # byte pengisi
            i += 1
            continue
        if marker == 0xD9:  # EOI
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:  # marker tanpa isi
            i += 2
            continue
        if i + 4 > len(data):
            break
        panjang = int.from_bytes(data[i + 2:i + 4], "big")
        if panjang < 2:
            raise ValueError("struktur JPEG tidak dikenali")
        akhir = i + 2 + panjang
        if marker == 0xDA:
            akhir, ada_gambar = _akhir_pindai(data, akhir), True
        yield marker, i, akhir
        i = akhir
    if not ada_gambar:
        raise ValueError("JPEG tidak lengkap")


def _segmen_tampilan(marker: int, kepala: bytes) -> bool:
    """True untuk segmen APPn yang diperlukan agar gambar tampil benar (JFIF dan penanda warna Adobe)."""
    return (marker == 0xE0 and kepala.startswith(b"JFIF\x00")) or (marker == 0xEE and kepala.startswith(b"Adobe"))


def _segmen_orientasi(orientasi: int) -> bytes:
    """Segmen EXIF sekecil mungkin yang hanya berisi tag orientasi."""
    tiff = (b"MM\x00\x2a\x00\x00\x00\x08" + b"\x00\x01"
            + b"\x01\x12\x00\x03\x00\x00\x00\x01" + bytes([0, orientasi, 0, 0]) + b"\x00\x00\x00\x00")
    isi = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + (len(isi) + 2).to_bytes(2, "big") + isi


def buang_metadata(data: bytes) -> bytes:
    """Kembalikan JPEG yang sama tanpa metadata dan tanpa data di belakang gambar.

    Semua segmen APPn dan komentar dibuang kecuali yang diperlukan untuk menampilkan gambar.
    Tag orientasi dipertahankan sendirian supaya foto potret tidak dibaca miring.
    """
    segmen = []
    for marker, awal, akhir in segmen_jpeg(data):
        if (0xE0 <= marker <= 0xEF or marker == 0xFE) and not _segmen_tampilan(marker, data[awal + 4:awal + 12]):
            continue
        segmen.append(data[awal:akhir])
    orientasi = baca_orientasi(data)
    if 2 <= orientasi <= 8:
        segmen.insert(1 if segmen and segmen[0][1] == 0xE0 else 0, _segmen_orientasi(orientasi))
    return b"\xff\xd8" + b"".join(segmen) + b"\xff\xd9"


def _muat_penyiap():
    """Ambil fungsi penyiap gambar milik backend. None bila Pillow atau backend tidak tersedia."""
    try:
        import PIL  # noqa: F401
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
        from engine_photo_geo import sanitize_for_model
        return sanitize_for_model
    except Exception:
        return None


_PENYIAP = _muat_penyiap()


def siapkan_gambar(data: bytes, sisi_maks: int = SISI_MAKS) -> bytes:
    """Siapkan JPEG untuk dikirim ke model: tanpa metadata, tegak, dan sisi terpanjang dibatasi.

    Dengan Pillow, hasilnya sama persis dengan yang dikirim aplikasi. Tanpa Pillow, hanya metadata
    yang dibuang: ukuran tetap dan orientasi hanya berupa tag.
    """
    if _PENYIAP is not None:
        return _PENYIAP(data, sisi_maks)
    return buang_metadata(data)


def _tiff_exif(data: bytes) -> bytes | None:
    for marker, awal, akhir in segmen_jpeg(data):
        if marker == 0xE1 and data[awal + 4:awal + 10] == b"Exif\x00\x00":
            return data[awal + 10:akhir]
    return None


def baca_gps_exif(data: bytes) -> tuple[float, float] | None:
    """Baca (lat, lon) dari EXIF sebuah JPEG. None bila tidak ada atau rusak."""
    try:
        tiff = _tiff_exif(data)
        if tiff is None or tiff[:2] not in (b"II", b"MM"):
            return None
        urut = "<" if tiff[:2] == b"II" else ">"

        def u16(posisi: int) -> int:
            return struct.unpack_from(urut + "H", tiff, posisi)[0]

        def u32(posisi: int) -> int:
            return struct.unpack_from(urut + "I", tiff, posisi)[0]

        def entri(ifd: int) -> Iterator[tuple[int, int]]:
            for k in range(u16(ifd)):
                yield u16(ifd + 2 + 12 * k), ifd + 2 + 12 * k + 8

        ifd_gps = next((u32(p) for tag, p in entri(u32(4)) if tag == 0x8825), None)
        if ifd_gps is None:
            return None
        nilai: dict[int, object] = {}
        for tag, p in entri(ifd_gps):
            if tag in (1, 3):  # N/S dan E/W
                nilai[tag] = chr(tiff[p])
            elif tag in (2, 4):  # derajat, menit, detik sebagai tiga pecahan
                q = u32(p)
                d, m, s = (u32(q + 8 * j) / u32(q + 8 * j + 4) for j in range(3))
                nilai[tag] = d + m / 60 + s / 3600
        lat = float(nilai[2]) * (-1 if nilai[1] == "S" else 1)  # type: ignore[arg-type]
        lon = float(nilai[4]) * (-1 if nilai[3] == "W" else 1)  # type: ignore[arg-type]
        return (lat, lon) if koordinat_sah(lat, lon) else None
    except (ValueError, KeyError, IndexError, struct.error, ZeroDivisionError):
        return None


def baca_orientasi(data: bytes) -> int:
    """Baca tag orientasi EXIF (1 sampai 8). 1 bila tidak ada atau rusak."""
    try:
        tiff = _tiff_exif(data)
        if tiff is None or tiff[:2] not in (b"II", b"MM"):
            return 1
        urut = "<" if tiff[:2] == b"II" else ">"
        ifd = struct.unpack_from(urut + "I", tiff, 4)[0]
        for k in range(struct.unpack_from(urut + "H", tiff, ifd)[0]):
            posisi = ifd + 2 + 12 * k
            if struct.unpack_from(urut + "H", tiff, posisi)[0] == 0x0112:
                nilai = struct.unpack_from(urut + "H", tiff, posisi + 8)[0]
                return nilai if 1 <= nilai <= 8 else 1
    except (ValueError, struct.error):
        pass
    return 1


# ------------------------------------------------------------------- Hitungan

def koordinat_sah(lat: float, lon: float) -> bool:
    return -90 <= lat <= 90 and -180 <= lon <= 180 and not (lat == 0 and lon == 0)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Jarak permukaan bumi antara dua titik, dalam kilometer."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0088 * math.asin(min(1.0, math.sqrt(a)))


def angka(nilai: object) -> float | None:
    try:
        hasil = float(nilai)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return hasil if math.isfinite(hasil) and hasil > 0 else None


def ambil_json(teks: str) -> dict | None:
    """Ambil objek JSON pertama dari jawaban model, walau dibungkus teks lain."""
    awal, akhir = teks.find("{"), teks.rfind("}")
    if awal < 0 or akhir <= awal:
        return None
    try:
        hasil = json.loads(teks[awal:akhir + 1])
    except json.JSONDecodeError:
        return None
    return hasil if isinstance(hasil, dict) else None


def nilai_tebakan(tebakan: dict | None, lat: float, lon: float) -> dict:
    """Bandingkan tebakan model dengan lokasi asli."""
    if tebakan is None:
        return {"status": "jawaban_tidak_terbaca"}
    bukti = tebakan.get("bukti")
    teks_bukti = " | ".join(str(b) for b in bukti) if isinstance(bukti, list) else ""
    if tebakan.get("tidak_diketahui"):
        return {"status": "tidak_diketahui", "bukti": teks_bukti}
    lat_t, lon_t = angka_bebas(tebakan.get("lat")), angka_bebas(tebakan.get("lon"))
    if lat_t is None or lon_t is None:
        return {"status": "jawaban_tidak_terbaca", "bukti": teks_bukti}
    if not koordinat_sah(lat_t, lon_t):
        return {"status": "koordinat_tidak_sah", "bukti": teks_bukti}
    jarak = haversine_km(lat, lon, lat_t, lon_t)
    radius = angka(tebakan.get("radius_m"))
    dalam = "" if radius is None else ("ya" if jarak * 1000 <= radius else "tidak")
    return {
        "status": "ok", "lat_tebak": round(lat_t, 6), "lon_tebak": round(lon_t, 6),
        "radius_m": "" if radius is None else round(radius), "jarak_km": round(jarak, 3),
        "dalam_radius": dalam, "tempat": str(tebakan.get("tempat", ""))[:120],
        "yakin": str(tebakan.get("yakin", ""))[:20], "bukti": teks_bukti,
    }


def angka_bebas(nilai: object) -> float | None:
    try:
        hasil = float(nilai)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return hasil if math.isfinite(hasil) else None


# ------------------------------------------------------------------------ API

def pesan_galat(isi: str) -> str:
    try:
        return str(json.loads(isi)["error"]["message"])[:300]
    except (ValueError, KeyError, TypeError):
        return isi[:300]


def jeda(percobaan: int, kepala: object = None) -> None:
    tunggu = JEDA_DASAR * 3 ** percobaan
    try:
        tunggu = float(kepala.get("retry-after"))  # type: ignore[union-attr]
    except (AttributeError, TypeError, ValueError):
        pass
    time.sleep(min(tunggu, 120.0))


def panggil_api(model: str, gambar: bytes, kunci: str, maks_token: int, effort: str | None) -> dict:
    """Kirim satu foto ke Messages API dan kembalikan jawaban mentahnya."""
    badan: dict = {
        "model": model,
        "max_tokens": maks_token,
        "system": INSTRUKSI,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/jpeg",
                "data": base64.b64encode(gambar).decode("ascii")}},
            {"type": "text", "text": "Di mana foto ini diambil?"},
        ]}],
    }
    if effort:
        badan["output_config"] = {"effort": effort}
    permintaan = urllib.request.Request(
        URL_API, data=json.dumps(badan).encode("utf-8"), method="POST",
        headers={"content-type": "application/json", "x-api-key": kunci,
                 "anthropic-version": VERSI_API})
    for percobaan in range(4):
        try:
            with urllib.request.urlopen(permintaan, timeout=300) as jawaban:
                return json.load(jawaban)
        except urllib.error.HTTPError as galat:
            pesan = pesan_galat(galat.read().decode("utf-8", "replace"))
            if galat.code in KODE_FATAL:
                raise GalatFatal(f"API menolak (HTTP {galat.code}): {pesan}") from None
            if galat.code in KODE_COBA_LAGI and percobaan < 3:
                jeda(percobaan, galat.headers)
                continue
            raise RuntimeError(f"HTTP {galat.code}: {pesan}") from None
        except (urllib.error.URLError, TimeoutError) as galat:
            if percobaan < 3:
                jeda(percobaan)
                continue
            alasan = getattr(galat, "reason", galat)
            if isinstance(alasan, TimeoutError):
                raise RuntimeError("API terlalu lama menjawab") from None
            raise GalatFatal(f"tidak bisa menghubungi API: {alasan}") from None
    raise RuntimeError("API tidak menjawab setelah beberapa percobaan")


def uji_satu_foto(berkas: Path, lokasi: dict, model: str, kunci: str, args: argparse.Namespace) -> dict:
    """Uji satu foto dan kembalikan satu baris hasil."""
    baris = {"file": berkas.name, "kategori": lokasi["kategori"],
             "lat_asli": lokasi["lat"], "lon_asli": lokasi["lon"]}
    mulai = time.monotonic()
    try:
        gambar = siapkan_gambar(berkas.read_bytes(), args.sisi_maks)
        if len(gambar) > BATAS_BYTE:
            raise RuntimeError("berkas lebih dari 7 MB, perkecil dulu")
        jawaban = panggil_api(model, gambar, kunci, args.maks_token, args.effort)
    except GalatFatal:
        raise
    except (OSError, ValueError, RuntimeError) as galat:
        return {**baris, "status": "galat", "catatan": str(galat)[:300]}
    teks = "".join(b.get("text", "") for b in jawaban.get("content", []) if b.get("type") == "text")
    pakai = jawaban.get("usage", {})
    baris.update(nilai_tebakan(ambil_json(teks), lokasi["lat"], lokasi["lon"]))
    if baris["status"] != "ok":
        baris.setdefault("catatan", f"stop_reason={jawaban.get('stop_reason')}")
    baris.update(token_masukan=pakai.get("input_tokens", 0), token_keluaran=pakai.get("output_tokens", 0),
                 detik=round(time.monotonic() - mulai, 1))
    return baris


# ---------------------------------------------------------------- Berkas data

def daftar_jpeg(folder: Path) -> list[Path]:
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in (".jpg", ".jpeg"))


def muat_lokasi(folder: Path) -> dict[str, dict]:
    """Baca lokasi.csv menjadi {nama_berkas: {lat, lon, kategori}}."""
    berkas = folder / "lokasi.csv"
    if not berkas.exists():
        raise SystemExit(f"{berkas} belum ada. Jalankan perintah buat-csv lebih dulu.")
    lokasi: dict[str, dict] = {}
    with berkas.open(newline="", encoding="utf-8") as f:
        for nomor, baris in enumerate(csv.DictReader(f), start=2):
            lat, lon = angka_bebas(baris.get("lat")), angka_bebas(baris.get("lon"))
            if lat is None or lon is None or not koordinat_sah(lat, lon):
                raise SystemExit(f"lokasi.csv baris {nomor}: koordinat tidak sah.")
            lokasi[baris["file"]] = {"lat": lat, "lon": lon, "kategori": (baris.get("kategori") or "").strip()}
    if not lokasi:
        raise SystemExit("lokasi.csv kosong.")
    return lokasi


def muat_hasil(berkas: Path) -> list[dict]:
    if not berkas.exists():
        return []
    with berkas.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def tulis_hasil(berkas: Path, semua: list[dict]) -> None:
    berkas.parent.mkdir(parents=True, exist_ok=True)
    sementara = berkas.with_suffix(".tmp")
    with sementara.open("w", newline="", encoding="utf-8") as f:
        penulis = csv.DictWriter(f, fieldnames=KOLOM, extrasaction="ignore")
        penulis.writeheader()
        penulis.writerows(semua)
    os.replace(sementara, berkas)  # ganti sekaligus supaya hasil tidak rusak bila terhenti


# ------------------------------------------------------------------ Ringkasan

def tarif_model(model: str, tarif: list[float] | None) -> tuple[float, float] | None:
    return (tarif[0], tarif[1]) if tarif else TARIF.get(model)


def ringkas(model: str, semua: list[dict], tarif: tuple[float, float] | None, kurs: float) -> None:
    """Cetak ringkasan akurasi dan biaya untuk satu model."""
    n = len(semua)
    if n == 0:
        print(f"\n{model}: belum ada hasil.")
        return
    jarak = [float(b["jarak_km"]) for b in semua if b["status"] == "ok"]
    tak_tahu = sum(1 for b in semua if b["status"] == "tidak_diketahui")
    print(f"\n=== {model} ===")
    print(f"Foto diuji        : {n}")
    print(f"Memberi koordinat : {len(jarak)}   Tidak diketahui: {tak_tahu}   Gagal: {n - len(jarak) - tak_tahu}")
    if jarak:
        print(f"Median selisih    : {statistics.median(jarak):.2f} km (dari foto yang diberi koordinat)")
        for ambang in AMBANG_KM:
            kena = sum(1 for j in jarak if j <= ambang)
            print(f"Selisih <= {ambang:>3} km : {kena}/{n} foto ({100 * kena / n:.0f}%)")
        beradius = [b for b in semua if b["status"] == "ok" and b["dalam_radius"]]
        if beradius:
            jujur = sum(1 for b in beradius if b["dalam_radius"] == "ya")
            print(f"Radius jujur      : {jujur}/{len(beradius)} tebakan memuat lokasi asli di dalam radiusnya")
    ringkas_kategori(semua)
    masuk = sum(int(b["token_masukan"] or 0) for b in semua)
    keluar = sum(int(b["token_keluaran"] or 0) for b in semua)
    print(f"Token             : {masuk} masukan, {keluar} keluaran")
    if tarif:
        usd = (masuk * tarif[0] + keluar * tarif[1]) / 1_000_000
        print(f"Perkiraan biaya   : ${usd:.4f} (sekitar Rp{usd * kurs:,.0f}), ${usd / n:.4f} per foto")
    else:
        print("Perkiraan biaya   : tarif model ini tidak dikenal, pakai --tarif MASUKAN KELUARAN")


def ringkas_kategori(semua: list[dict]) -> None:
    kategori = sorted({b["kategori"] for b in semua if b["kategori"]})
    for nama in kategori:
        jarak = [float(b["jarak_km"]) for b in semua if b["kategori"] == nama and b["status"] == "ok"]
        total = sum(1 for b in semua if b["kategori"] == nama)
        median = f"{statistics.median(jarak):.2f} km" if jarak else "-"
        print(f"  {nama:<16}: {len(jarak)}/{total} diberi koordinat, median {median}")


# -------------------------------------------------------------------- Perintah

def perintah_buat_csv(args: argparse.Namespace) -> None:
    folder = Path(args.folder)
    tujuan = folder / "lokasi.csv"
    if tujuan.exists() and not args.timpa:
        raise SystemExit(f"{tujuan} sudah ada. Pakai --timpa untuk menggantinya.")
    ada, tanpa = [], []
    for berkas in daftar_jpeg(folder):
        gps = baca_gps_exif(berkas.read_bytes())
        (ada if gps else tanpa).append((berkas.name, gps))
    with tujuan.open("w", newline="", encoding="utf-8") as f:
        penulis = csv.writer(f)
        penulis.writerow(["file", "lat", "lon", "kategori"])
        for nama, gps in ada:
            penulis.writerow([nama, f"{gps[0]:.6f}", f"{gps[1]:.6f}", ""])
    print(f"{len(ada)} foto dengan koordinat ditulis ke {tujuan}.")
    if tanpa:
        print(f"{len(tanpa)} foto tanpa koordinat EXIF dilewati:")
        for nama, _ in tanpa:
            print(f"  - {nama}")
    print("Periksa isinya, lalu isi kolom kategori bila perlu (misalnya kota, perumahan, alam, dalam-ruangan).")


def periksa_masukan(folder: Path, lokasi: dict[str, dict], sisi_maks: int = SISI_MAKS) -> list[Path]:
    """Pastikan tiap foto di lokasi.csv ada, berupa JPEG, dan ukurannya wajar."""
    foto, masalah = [], []
    for nama in lokasi:
        berkas = folder / nama
        try:
            ukuran = len(siapkan_gambar(berkas.read_bytes(), sisi_maks))
        except (OSError, ValueError) as galat:
            masalah.append(f"{nama}: {galat}")
            continue
        if ukuran > BATAS_BYTE:
            masalah.append(f"{nama}: lebih dari 7 MB, perkecil dulu")
        else:
            foto.append(berkas)
    for baris in masalah:
        print(f"Dilewati - {baris}")
    return foto


def perintah_uji(args: argparse.Namespace) -> None:
    folder = Path(args.folder)
    lokasi = muat_lokasi(folder)
    foto = periksa_masukan(folder, lokasi, args.sisi_maks)[: args.batas or None]
    print(f"{len(foto)} foto siap diuji dengan model: {', '.join(args.model)}.")
    if _PENYIAP is None:
        print("Catatan: Pillow atau folder backend tidak ditemukan. Foto dikirim dengan ukuran asli dan "
              "orientasinya hanya berupa tag, jadi hasil bisa berbeda dari aplikasi.")
    if args.uji_kering:
        print("Uji kering selesai. Tidak ada foto yang dikirim.")
        return
    kunci = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not kunci:
        raise SystemExit("ANTHROPIC_API_KEY belum diset. Isi lewat environment variable, jangan di dalam kode.")
    for model in args.model:
        berkas_hasil = folder / "hasil" / f"hasil_{model}.csv"
        semua = [] if args.ulang else muat_hasil(berkas_hasil)
        selesai = {b["file"] for b in semua if b["status"] != "galat"}
        semua = [b for b in semua if b["file"] in selesai]
        for nomor, berkas in enumerate(foto, start=1):
            if berkas.name in selesai:
                continue
            try:
                baris = uji_satu_foto(berkas, lokasi[berkas.name], model, kunci, args)
            except GalatFatal as galat:
                if semua:
                    tulis_hasil(berkas_hasil, semua)
                raise SystemExit(f"Uji dihentikan: {galat}\nHasil sejauh ini tersimpan. "
                                 "Jalankan perintah yang sama untuk melanjutkan.") from None
            semua.append(baris)
            tulis_hasil(berkas_hasil, semua)
            rincian = f"{baris['jarak_km']} km" if baris["status"] == "ok" else baris["status"]
            print(f"[{model}] {nomor}/{len(foto)} {berkas.name}: {rincian}")
        ringkas(model, semua, tarif_model(model, args.tarif), args.kurs)
    print(f"\nRincian per foto ada di {folder / 'hasil'}.")


def perintah_ringkas(args: argparse.Namespace) -> None:
    folder = Path(args.folder) / "hasil"
    berkas = sorted(folder.glob("hasil_*.csv")) if folder.exists() else []
    if not berkas:
        raise SystemExit(f"Belum ada hasil di {folder}.")
    for b in berkas:
        model = b.stem[len("hasil_"):]
        ringkas(model, muat_hasil(b), tarif_model(model, args.tarif), args.kurs)


def buat_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Uji akurasi geolokasi foto untuk TFAEL-OMNI.")
    sub = parser.add_subparsers(dest="perintah", required=True)

    p = sub.add_parser("buat-csv", help="buat lokasi.csv dari koordinat EXIF foto")
    p.add_argument("folder")
    p.add_argument("--timpa", action="store_true", help="ganti lokasi.csv yang sudah ada")
    p.set_defaults(jalan=perintah_buat_csv)

    p = sub.add_parser("uji", help="kirim foto ke model dan ukur selisih jaraknya")
    p.add_argument("folder")
    p.add_argument("--model", action="append", required=True, help="boleh diulang untuk beberapa model")
    p.add_argument("--batas", type=int, default=0, help="uji N foto pertama saja")
    p.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], help="bawaan: setelan model")
    p.add_argument("--maks-token", type=int, default=6000)
    p.add_argument("--sisi-maks", type=int, default=SISI_MAKS,
                   help=f"sisi terpanjang gambar yang dikirim, dalam piksel (bawaan {SISI_MAKS}; perlu Pillow)")
    p.add_argument("--uji-kering", action="store_true", help="periksa masukan tanpa memanggil API")
    p.add_argument("--ulang", action="store_true", help="abaikan hasil lama dan uji semua foto lagi")
    p.set_defaults(jalan=perintah_uji)

    p = sub.add_parser("ringkas", help="cetak ringkasan semua model yang sudah diuji")
    p.add_argument("folder")
    p.set_defaults(jalan=perintah_ringkas)

    for p in (sub.choices["uji"], sub.choices["ringkas"]):
        p.add_argument("--tarif", type=float, nargs=2, metavar=("MASUKAN", "KELUARAN"),
                       help="tarif USD per sejuta token, menggantikan tabel bawaan")
        p.add_argument("--kurs", type=float, default=18300.0, help="rupiah per dolar")
    return parser


def main() -> None:
    args = buat_parser().parse_args()
    args.jalan(args)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nDihentikan. Hasil yang sudah ada tetap tersimpan.")
