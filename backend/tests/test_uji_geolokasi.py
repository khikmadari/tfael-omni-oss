"""Pengujian tools/uji_geolokasi.py: pembaca EXIF, pembuang metadata, dan penilaian tebakan.

Tidak ada panggilan jaringan. Foto uji dibuat di memori, berupa bidang warna tanpa orang.
"""

import importlib.util
import io
import os
import struct
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402
from PIL.TiffImagePlugin import IFDRational  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "uji_geolokasi", os.path.join(os.path.dirname(__file__), "..", "..", "tools", "uji_geolokasi.py"))
uji = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(uji)

TUGU = (-7.782889, 110.367083)


def _dms(value):
    value = abs(value)
    deg = int(value)
    minute = int((value - deg) * 60)
    sec = round(((value - deg) * 60 - minute) * 60 * 1000)
    return IFDRational(deg, 1), IFDRational(minute, 1), IFDRational(sec, 1000)


def make_jpeg(gps=TUGU, orientation=6, **save):
    img = Image.new("RGB", (96, 64))
    img.putdata([(x * 2 % 256, y * 4 % 256, 120) for y in range(64) for x in range(96)])
    exif = Image.Exif()
    exif[0x010F] = "MerekContoh"
    if orientation:
        exif[0x0112] = orientation
    if gps:
        exif[0x8825] = {1: "S" if gps[0] < 0 else "N", 2: _dms(gps[0]),
                        3: "W" if gps[1] < 0 else "E", 4: _dms(gps[1])}
    out = io.BytesIO()
    img.save(out, "JPEG", exif=exif.tobytes(), comment=b"komentar-contoh", **save)
    return out.getvalue()


def insert_segment(data, marker, body):
    return data[:2] + bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body + data[2:]


def markers(data):
    return [m for m, _, _ in uji.segmen_jpeg(data)]


def test_baca_gps_dan_orientasi():
    data = make_jpeg()
    lat, lon = uji.baca_gps_exif(data)
    assert abs(lat - TUGU[0]) < 1e-5 and abs(lon - TUGU[1]) < 1e-5
    assert uji.baca_gps_exif(make_jpeg(gps=(40.5, -74.25))) == (40.5, -74.25)
    assert uji.baca_gps_exif(make_jpeg(gps=None)) is None
    assert uji.baca_orientasi(data) == 6 and uji.baca_orientasi(make_jpeg(orientation=None)) == 1
    assert uji.baca_gps_exif(b"bukan jpeg") is None and uji.baca_orientasi(b"bukan jpeg") == 1


def test_buang_metadata_hanya_menyisakan_gambar_dan_orientasi():
    data = make_jpeg()
    for marker in (0xE2, 0xE4, 0xEB, 0xEC, 0xED):  # MPF, APP4, JUMBF/C2PA, APP12, IPTC
        data = insert_segment(data, marker, b"RAHASIA-CONTOH")
    data += b"\x00\x00\x00\x18ftypmp42" + b"VIDEO-SESUDAH-GAMBAR" * 3
    clean = uji.buang_metadata(data)

    for bocor in (b"RAHASIA-CONTOH", b"VIDEO-SESUDAH-GAMBAR", b"komentar-contoh", b"MerekContoh"):
        assert bocor not in clean
    assert clean.endswith(b"\xff\xd9")
    app = [m for m in markers(clean) if 0xE0 <= m <= 0xEF or m == 0xFE]
    assert app == [0xE0, 0xE1]  # JFIF dan satu segmen EXIF berisi orientasi saja
    assert uji.baca_gps_exif(clean) is None
    exif = Image.open(io.BytesIO(clean)).getexif()
    assert dict(exif) == {0x0112: 6}
    assert Image.open(io.BytesIO(clean)).tobytes() == Image.open(io.BytesIO(data)).tobytes()


def test_buang_metadata_tanpa_orientasi_tidak_menambah_exif():
    clean = uji.buang_metadata(make_jpeg(orientation=None))
    assert b"Exif" not in clean and 0xE1 not in markers(clean)
    assert b"Exif" not in uji.buang_metadata(make_jpeg(orientation=1))


def test_buang_metadata_jpeg_progresif_dan_restart_marker():
    for save in ({"progressive": True}, {"restart_marker_blocks": 2}, {"quality": 100, "subsampling": 0}):
        data = make_jpeg(**save) + b"EKOR"
        clean = uji.buang_metadata(data)
        assert b"EKOR" not in clean
        assert Image.open(io.BytesIO(clean)).tobytes() == Image.open(io.BytesIO(data)).tobytes()


def test_berkas_bukan_jpeg_ditolak():
    for bad in (b"", b"PNG bukan jpeg", b"\xff\xd8\xff\xd9", b"\xff\xd8\x00\x00"):
        with pytest.raises(ValueError):
            uji.buang_metadata(bad)


def test_siapkan_gambar_sama_dengan_aplikasi():
    import engine_photo_geo

    data = make_jpeg() + b"EKOR"
    sent = uji.siapkan_gambar(data)
    assert sent == engine_photo_geo.sanitize_for_model(data, uji.SISI_MAKS)
    assert uji.SISI_MAKS == engine_photo_geo.SEND_MAX_SIDE
    assert Image.open(io.BytesIO(sent)).size == (64, 96)  # orientasi 6 sudah diterapkan ke piksel
    assert b"Exif" not in sent and b"EKOR" not in sent
    assert max(Image.open(io.BytesIO(uji.siapkan_gambar(data, 48))).size) == 48


def test_nilai_tebakan():
    lat, lon = TUGU
    dekat = uji.nilai_tebakan({"lat": lat + 0.01, "lon": lon, "radius_m": 5000, "bukti": ["a", "b"]}, lat, lon)
    assert dekat["status"] == "ok" and 1.0 < dekat["jarak_km"] < 1.2 and dekat["dalam_radius"] == "ya"
    assert dekat["bukti"] == "a | b"
    assert uji.nilai_tebakan({"lat": lat + 0.01, "lon": lon, "radius_m": 100}, lat, lon)["dalam_radius"] == "tidak"
    assert uji.nilai_tebakan({"tidak_diketahui": True}, lat, lon)["status"] == "tidak_diketahui"
    assert uji.nilai_tebakan({"lat": 0, "lon": 0}, lat, lon)["status"] == "koordinat_tidak_sah"
    assert uji.nilai_tebakan({"lat": "x", "lon": 1}, lat, lon)["status"] == "jawaban_tidak_terbaca"
    assert uji.nilai_tebakan(None, lat, lon)["status"] == "jawaban_tidak_terbaca"
    assert abs(uji.haversine_km(-6.175392, 106.827153, -7.782889, 110.367083) - 430) < 5
