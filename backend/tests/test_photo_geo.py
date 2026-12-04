"""Pengujian engine_photo_geo.py: pengaman, penyaringan jawaban model, kuota, dan audit log.

Semua pengujian memakai penyedia model tiruan dan basis data sementara. Tidak ada panggilan jaringan.
Foto uji dibuat di memori, berupa bidang warna polos tanpa orang.
"""

import base64
import io
import json
import os
import sqlite3
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

pytest.importorskip("PIL")
from PIL import Image  # noqa: E402
from PIL.TiffImagePlugin import IFDRational  # noqa: E402

ANALIS = {"user_id": "USR-002", "username": "analis.intel", "role": "ANALIS", "must_reset": False}
ANALIS_LAIN = {"user_id": "USR-900", "username": "analis_dua_demo", "role": "ANALIS", "must_reset": False}
OPERATOR = {"user_id": "USR-003", "username": "operator.c2", "role": "OPERATOR", "must_reset": False}
IP = "127.0.0.1"
MONAS = (-6.175392, 106.827153)


# ---------------------------------------------------------------------------
# Alat bantu
# ---------------------------------------------------------------------------

def _dms(value):
    value = abs(value)
    deg = int(value)
    minute = int((value - deg) * 60)
    sec = round(((value - deg) * 60 - minute) * 60 * 1000)
    return IFDRational(deg, 1), IFDRational(minute, 1), IFDRational(sec, 1000)


def make_photo(gps=None, orientation=None, size=(320, 200), fmt="JPEG"):
    """Foto uji polos. gps=(lat, lon) menambah tag GPS; orientation menambah tag orientasi EXIF."""
    img = Image.new("RGB", size, (90, 140, 110))
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    if gps:
        exif[0x8825] = {1: "S" if gps[0] < 0 else "N", 2: _dms(gps[0]),
                        3: "W" if gps[1] < 0 else "E", 4: _dms(gps[1])}
    out = io.BytesIO()
    img.save(out, fmt, exif=exif.tobytes())
    return out.getvalue()


def b64(raw):
    return base64.b64encode(raw).decode("ascii")


def payload(raw, **extra):
    return {"image_b64": b64(raw), "reason": "Uji lokasi foto contoh", "no_people": True, **extra}


def jpeg_markers(data):
    """Daftar marker segmen JPEG sampai SOS, untuk memastikan tidak ada metadata yang tersisa."""
    assert data[:2] == b"\xff\xd8"
    markers, i = [], 2
    while i + 4 <= len(data):
        assert data[i] == 0xFF
        marker = data[i + 1]
        markers.append(marker)
        if marker == 0xDA:
            break
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return markers


class FakeProvider:
    """Penyedia tiruan: menjawab dari daftar, dan mengulang jawaban terakhir bila daftar habis."""

    name = "tiruan"

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def model(self):
        return "model-tiruan"

    def ready(self):
        return True, ""

    def complete(self, system, turns, max_tokens):
        self.calls.append({"system": system, "turns": [dict(t) for t in turns]})
        reply = self.replies[0] if len(self.replies) == 1 else self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def answer(*candidates, **extra):
    return {"narasi": "Ringkasan bukti lokasi.", "aksi": "jawab", "kandidat": list(candidates), **extra}


def candidate(lat=-6.2, lon=106.8, radius_m=5000, **extra):
    return {"lat": lat, "lon": lon, "radius_m": radius_m, "tempat": "Lapangan contoh",
            "wilayah": "Jakarta Pusat, DKI Jakarta, Indonesia", "yakin": "sedang",
            "bukti": ["papan nama jalan"], **extra}


@pytest.fixture()
def geo(monkeypatch):
    import admin
    import engine_photo_geo

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setattr(admin, "DB_PATH", tmp.name)
    admin.admin_init()
    admin.auth_init()
    for name in ("OMNI_AIRGAP", "OMNI_PHOTO_GEO_QUOTA", "OMNI_PHOTO_GEO_MODEL", "OMNI_PHOTO_GEO_PROVIDER",
                 "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "ANTHROPIC_VERSION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNI_PHOTO_GEO", "1")
    # Bawaan pengujian: pendeteksi orang tidak terpasang, apa pun isi lingkungan yang menjalankannya.
    monkeypatch.setattr(engine_photo_geo, "people_blur_available", lambda: False)
    engine_photo_geo._JOBS.clear()
    yield engine_photo_geo
    engine_photo_geo._JOBS.clear()
    os.unlink(tmp.name)


def use_provider(geo, monkeypatch, replies):
    fake = FakeProvider(replies)
    monkeypatch.setitem(geo.PROVIDERS, "tiruan", lambda: fake)
    monkeypatch.setenv("OMNI_PHOTO_GEO_PROVIDER", "tiruan")
    return fake


def wait_done(geo, sess, job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        data, _ = geo.job_status(sess, job_id)
        if data.get("status") != "running":
            return data
        time.sleep(0.01)
    raise AssertionError("job tidak selesai")


def db_path():
    import admin
    return admin.DB_PATH  # sudah diarahkan ke berkas sementara oleh fixture geo


def audit_rows(geo):
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM admin_audit_log WHERE action LIKE 'Geolokasi foto%' ORDER BY audit_id")]
    conn.close()
    return rows


def run_ai(geo, monkeypatch, replies, raw=None, sess=ANALIS):
    fake = use_provider(geo, monkeypatch, replies)
    started, status = geo.start(sess, IP, payload(raw or make_photo()))
    assert status == 200, started
    data, status = geo.refine(sess, IP, {"job_id": started["job_id"]})
    assert status == 200, data
    return fake, wait_done(geo, sess, started["job_id"])


# ---------------------------------------------------------------------------
# Status fitur dan izin
# ---------------------------------------------------------------------------

def test_mati_secara_bawaan(geo, monkeypatch):
    monkeypatch.delenv("OMNI_PHOTO_GEO")
    assert geo.info(ANALIS)["enabled"] is False
    data, status = geo.start(ANALIS, IP, payload(make_photo()))
    assert status == 409 and data["code"] == "FEATURE_OFF"
    assert geo._JOBS == {}


def test_mati_saat_airgap(geo, monkeypatch):
    monkeypatch.setenv("OMNI_AIRGAP", "1")
    assert geo.info(ANALIS)["code"] == "AIRGAP"
    data, status = geo.start(ANALIS, IP, payload(make_photo()))
    assert status == 409 and data["code"] == "AIRGAP"
    data, status = geo.refine(ANALIS, IP, {"job_id": "apa-saja"})
    assert status == 409 and data["code"] == "AIRGAP"


def test_izin_bawaan_per_peran(geo):
    import admin
    assert admin.perms_for("KOMANDAN")[geo.PERM] is True
    assert admin.perms_for("ANALIS")[geo.PERM] is True
    for role in ("OPERATOR", "ADMIN", "AUDITOR"):
        assert admin.perms_for(role)[geo.PERM] is False
    assert geo.info(OPERATOR) == {"ok": True, "allowed": False, "enabled": False, "code": "FORBIDDEN",
                                  "reason": "Peran Anda tidak memiliki izin Geolokasi Foto."}


def test_izin_baru_masuk_ke_basis_data_lama(geo):
    import admin
    conn = sqlite3.connect(db_path())
    conn.execute("DELETE FROM rbac_role_perms WHERE perm=?", (geo.PERM,))
    conn.commit()
    conn.close()
    assert admin.perms_for("ANALIS")[geo.PERM] is False
    admin.admin_init()
    assert admin.perms_for("ANALIS")[geo.PERM] is True


def test_info_tanpa_model_atau_kunci(geo, monkeypatch):
    info = geo.info(ANALIS)
    assert info["enabled"] is True and info["ai_ready"] is False and "OMNI_PHOTO_GEO_MODEL" in info["ai_reason"]
    monkeypatch.setenv("OMNI_PHOTO_GEO_MODEL", "model-contoh")
    assert "ANTHROPIC_API_KEY" in geo.info(ANALIS)["ai_reason"]
    assert info["quota"] == {"limit": 20, "used": 0, "left": 20, "window_hours": 24}
    assert info["people_blur"] is False


# ---------------------------------------------------------------------------
# Foto: metadata dibuang, orientasi diterapkan
# ---------------------------------------------------------------------------

def test_metadata_dibuang_dan_orientasi_diterapkan(geo):
    raw = make_photo(gps=MONAS, orientation=6, size=(320, 200))
    raw += b"\x00\x00\x00\x18ftypmp42" + b"DATA-TAMBAHAN" * 4  # data sesudah akhir gambar
    image, gps = geo.load_image(raw)
    assert abs(gps["lat"] - MONAS[0]) < 1e-5 and abs(gps["lon"] - MONAS[1]) < 1e-5
    assert image.size == (200, 320)  # orientasi 6 = diputar 90 derajat
    sent = geo.encode_jpeg(image, geo.SEND_MAX_SIDE)
    assert b"Exif" not in sent and b"DATA-TAMBAHAN" not in sent
    assert all(m == 0xE0 or not (0xE0 <= m <= 0xEF or m == 0xFE) for m in jpeg_markers(sent))
    assert geo.read_gps(Image.open(io.BytesIO(sent))) is None
    assert geo.sanitize_for_model(raw) == sent


def test_foto_besar_diperkecil_sebelum_dikirim(geo):
    image, _ = geo.load_image(make_photo(size=(3000, 1200)))
    assert max(Image.open(io.BytesIO(geo.encode_jpeg(image, geo.SEND_MAX_SIDE))).size) == geo.SEND_MAX_SIDE


def test_png_diterima_dan_berkas_lain_ditolak(geo):
    data, status = geo.start(ANALIS, IP, payload(make_photo(fmt="PNG")))
    assert status == 200 and data["candidates"] == []
    data, status = geo.start(ANALIS, IP, payload(b"%PDF-1.7 bukan foto"))
    assert status == 400 and data["code"] == "BAD_IMAGE"
    data, status = geo.start(ANALIS, IP, {**payload(b""), "image_b64": "bukan base64!"})
    assert status == 400 and data["code"] == "BAD_IMAGE"


def test_foto_terlalu_besar_ditolak(geo, monkeypatch):
    monkeypatch.setattr(geo, "MAX_UPLOAD_BYTES", 1000)
    data, status = geo.start(ANALIS, IP, payload(make_photo() + b"\x00" * 2000))
    assert status == 413 and data["code"] == "TOO_LARGE"


# ---------------------------------------------------------------------------
# Langkah 1: unggah dan metadata
# ---------------------------------------------------------------------------

def test_alasan_dan_pernyataan_wajib(geo):
    raw = make_photo()
    data, status = geo.start(ANALIS, IP, {**payload(raw), "reason": "  ab "})
    assert status == 400 and data["code"] == "NO_REASON"
    data, status = geo.start(ANALIS, IP, {**payload(raw), "no_people": "ya"})
    assert status == 400 and data["code"] == "NO_CONFIRM"
    assert geo._JOBS == {} and audit_rows(geo) == []


def test_kandidat_dari_metadata_tanpa_ai(geo):
    raw = make_photo(gps=MONAS)
    data, status = geo.start(ANALIS, IP, payload(raw))
    assert status == 200 and data["status"] == "ready"
    (cand,) = data["candidates"]
    assert cand["sumber"] == "metadata" and cand["tingkat"] == "jalan" and cand["radius_m"] == 100
    assert abs(cand["lat"] - MONAS[0]) < 1e-5

    import hashlib
    (row,) = audit_rows(geo)
    assert row["actor"] == "analis.intel" and row["category"] == "OSINT" and row["result"] == "SUKSES"
    assert row["action"] == "Geolokasi foto: unggah | alasan: Uji lokasi foto contoh"
    assert row["target_ref"] == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert row["source_ip"] == IP and "GPS di metadata: ada" in row["detail"]
    # alasan dan hash foto ikut dilindungi hash chain
    import admin
    assert admin.verify_audit_chain()["ok"] is True
    conn = sqlite3.connect(db_path())
    conn.execute("UPDATE admin_audit_log SET action='Geolokasi foto: unggah | alasan: diubah' WHERE audit_id=?",
                 (row["audit_id"],))
    conn.commit()
    conn.close()
    assert admin.verify_audit_chain()["ok"] is False


def test_isi_foto_tidak_masuk_audit_log_maupun_disk(geo, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = make_photo(gps=MONAS)
    geo.start(ANALIS, IP, payload(raw))
    assert list(tmp_path.iterdir()) == []
    with open(db_path(), "rb") as f:
        db = f.read()
    assert raw[:64] not in db and b64(raw)[:64].encode() not in db


# ---------------------------------------------------------------------------
# Langkah 2: agen AI
# ---------------------------------------------------------------------------

def test_zoom_lalu_jawab(geo, monkeypatch):
    replies = [{"narasi": "Memeriksa papan nama di kiri.", "aksi": "zoom", "kotak": [0.0, 0.2, 0.5, 0.8]},
               answer(candidate(), candidate(lat=-6.9, lon=107.6, radius_m=30000))]
    fake, data = run_ai(geo, monkeypatch, replies, raw=make_photo(gps=MONAS, size=(1200, 800)))
    assert data["status"] == "done" and data["steps"] == 2 and data["unknown"] is False
    assert data["narration"] == ["Memeriksa papan nama di kiri.", "Ringkasan bukti lokasi."]
    assert [c["sumber"] for c in data["candidates"]] == ["metadata", "ai", "ai"]
    assert [c["tingkat"] for c in data["candidates"]] == ["jalan", "kota", "wilayah"]
    assert data["has_image"] is False  # foto dibuang dari memori begitu AI selesai

    first, second = fake.calls
    assert [t["role"] for t in second["turns"]] == ["user", "assistant", "user"]
    for turn in (first["turns"][0], second["turns"][2]):
        assert b"Exif" not in turn["image"] and geo.read_gps(Image.open(io.BytesIO(turn["image"]))) is None
    crop = Image.open(io.BytesIO(second["turns"][2]["image"]))
    assert crop.size[0] > crop.size[1] * 0.9  # potongan 600x480 dari foto 1200x800, diperbesar
    assert "jangan" in first["system"].lower() and "identitas" in first["system"]

    assert [r["result"] for r in audit_rows(geo)] == ["SUKSES", "DIMULAI", "SELESAI"]
    assert audit_rows(geo)[1]["action"] == "Geolokasi foto: pertajam AI | alasan: Uji lokasi foto contoh"
    assert "model-tiruan" in audit_rows(geo)[1]["detail"]


def test_batas_langkah(geo, monkeypatch):
    zoom = {"narasi": "Memeriksa lagi.", "aksi": "zoom", "kotak": [0.1, 0.1, 0.6, 0.6]}
    fake, data = run_ai(geo, monkeypatch, [zoom])
    assert len(fake.calls) == geo.MAX_STEPS == 6
    assert data["status"] == "done" and data["unknown"] is True and data["candidates"] == []
    assert "terakhir" in fake.calls[-1]["turns"][-1]["text"]


def test_kotak_zoom_tidak_sah_tidak_mengirim_potongan(geo, monkeypatch):
    fake, data = run_ai(geo, monkeypatch, [{"aksi": "zoom", "kotak": [0.5, 0.5, 0.5, 0.5]}, answer(candidate())])
    assert "image" not in fake.calls[1]["turns"][2] and data["steps"] == 2


def test_model_boleh_tidak_tahu(geo, monkeypatch):
    _, data = run_ai(geo, monkeypatch, [{"narasi": "Petunjuk tidak cukup.", "aksi": "jawab",
                                         "tidak_diketahui": True, "bukti": ["dinding polos"]}])
    assert data["unknown"] is True and data["reasons"] == ["dinding polos"] and data["candidates"] == []


def test_foto_potret_ditolak_model(geo, monkeypatch):
    _, data = run_ai(geo, monkeypatch, [{"aksi": "jawab", "ditolak": "subjek_orang",
                                         "kandidat": [candidate()]}])
    assert data["rejected"] == "subjek_orang" and data["candidates"] == []
    assert "subjek utama foto adalah orang" in audit_rows(geo)[-1]["detail"]


def test_galat_penyedia_dan_coba_lagi(geo, monkeypatch):
    fake = use_provider(geo, monkeypatch, [geo.ProviderError("Penyedia model tidak bisa dihubungi."),
                                           answer(candidate())])
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    data = wait_done(geo, ANALIS, started["job_id"])
    assert data["status"] == "error" and data["error"] == "Penyedia model tidak bisa dihubungi."
    assert data["has_image"] is True
    geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    data = wait_done(geo, ANALIS, started["job_id"])
    assert data["status"] == "done" and len(data["candidates"]) == 1 and len(fake.calls) == 2
    assert [r["result"] for r in audit_rows(geo)] == ["SUKSES", "DIMULAI", "GAGAL", "DIMULAI", "SELESAI"]
    assert geo.quota_for("analis.intel")["used"] == 2


def test_galat_tak_terduga_tidak_bocor_ke_pengguna(geo, monkeypatch):
    use_provider(geo, monkeypatch, [RuntimeError("rahasia internal /etc/contoh")])
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    data = wait_done(geo, ANALIS, started["job_id"])
    assert data["status"] == "error" and "rahasia" not in data["error"]


def test_jawaban_tidak_terbaca(geo, monkeypatch):
    _, data = run_ai(geo, monkeypatch, ["Maaf, saya tidak bisa menjawab dalam JSON."])
    assert data["status"] == "error" and data["error"] == "Jawaban model tidak bisa dibaca."


# ---------------------------------------------------------------------------
# Penyaringan jawaban model
# ---------------------------------------------------------------------------

def test_radius_kecil_hanya_untuk_bukti_kuat(geo):
    lemah = geo.normalize_candidate(candidate(radius_m=40, yakin="sedang", bukti=["a", "b"]))
    satu_bukti = geo.normalize_candidate(candidate(radius_m=40, yakin="tinggi", bukti=["a"]))
    kuat = geo.normalize_candidate(candidate(radius_m=40, yakin="tinggi", bukti=["papan nama", "nomor gedung"]))
    assert lemah["radius_m"] == 250 and satu_bukti["radius_m"] == 250 and kuat["radius_m"] == 40
    assert geo.normalize_candidate(candidate(radius_m=3, yakin="tinggi", bukti=["a", "b"]))["radius_m"] == 10


def test_kandidat_tidak_sah_dibuang(geo):
    for bad in (candidate(lat=91), candidate(lon=-181), candidate(lat=0, lon=0), candidate(lat="x"),
                candidate(radius_m=None), candidate(radius_m=0), candidate(radius_m=-5),
                candidate(lat=float("nan")), candidate(lat=True), "bukan objek", None):
        assert geo.normalize_candidate(bad) is None
    assert geo.normalize_answer(answer(candidate(radius_m=None)))["unknown"] is True


def test_hanya_data_lokasi_yang_diteruskan(geo):
    kotor = candidate(nama_orang="Nama Contoh_demo", catatan="apa saja", tempat="Taman\nKota\x00 " + "x" * 300,
                      yakin="PASTI", bukti=["a" * 500, {"x": 1}, 7] + ["b"] * 10)
    cand = geo.normalize_candidate(kotor)
    assert set(cand) == {"lat", "lon", "radius_m", "tempat", "wilayah", "yakin", "bukti", "tingkat", "sumber"}
    assert cand["tempat"].startswith("Taman Kota") and len(cand["tempat"]) == 120
    assert cand["yakin"] == "rendah" and len(cand["bukti"]) <= 6 and len(cand["bukti"][0]) == 160


def test_paling_banyak_tiga_kandidat(geo, monkeypatch):
    many = [candidate(lat=-6.0 - i / 10) for i in range(5)]
    assert len(geo.normalize_answer(answer(*many))["candidates"]) == 3
    _, data = run_ai(geo, monkeypatch, [answer(*many)], raw=make_photo(gps=MONAS))
    assert len(data["candidates"]) == 3 and data["candidates"][0]["sumber"] == "metadata"


def test_tingkat_dari_radius(geo):
    assert [geo.level_for(r) for r in (10, 1000, 1001, 25000, 25001, 200000, 200001)] == \
        ["jalan", "jalan", "kota", "kota", "wilayah", "wilayah", "negara"]


def test_extract_json(geo):
    assert geo.extract_json('Jawaban:\n```json\n{"lat": 1}\n```') == {"lat": 1}
    assert geo.extract_json('{"aksi": "zoom"} lalu {"aksi": "jawab"}') == {"aksi": "zoom"}
    assert geo.extract_json('teks {rusak lalu {"ok": true}') == {"ok": True}
    assert geo.extract_json("tanpa objek [1, 2]") is None


# ---------------------------------------------------------------------------
# Kuota, kepemilikan job, dan penanda verifikasi
# ---------------------------------------------------------------------------

def test_kuota_per_pengguna(geo, monkeypatch):
    monkeypatch.setenv("OMNI_PHOTO_GEO_QUOTA", "1")
    fake, data = run_ai(geo, monkeypatch, [answer(candidate())])
    assert data["status"] == "done" and geo.quota_for("analis.intel")["left"] == 0

    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    data, status = geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    assert status == 429 and data["code"] == "QUOTA" and len(fake.calls) == 1
    assert audit_rows(geo)[-1]["result"] == "DITOLAK"
    assert geo.job_status(ANALIS, started["job_id"])[0]["status"] == "ready"

    # kuota dihitung per pengguna, dan catatan lama di luar jendela 24 jam tidak dihitung
    assert geo.quota_for("analis_dua_demo")["left"] == 1
    conn = sqlite3.connect(db_path())
    conn.execute("UPDATE admin_audit_log SET timestamp='2020-01-01T00:00:00Z' WHERE result='DIMULAI'")
    conn.commit()
    conn.close()
    assert geo.quota_for("analis.intel")["left"] == 1


def test_kuota_nol_mematikan_ai(geo, monkeypatch):
    monkeypatch.setenv("OMNI_PHOTO_GEO_QUOTA", "0")
    fake = use_provider(geo, monkeypatch, [answer(candidate())])
    started, _ = geo.start(ANALIS, IP, payload(make_photo(gps=MONAS)))
    assert len(started["candidates"]) == 1  # langkah metadata tetap jalan
    assert geo.refine(ANALIS, IP, {"job_id": started["job_id"]})[1] == 429 and fake.calls == []


def test_ai_belum_siap(geo, monkeypatch):
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    data, status = geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    assert status == 409 and data["code"] == "AI_NOT_READY"
    monkeypatch.setenv("OMNI_PHOTO_GEO_PROVIDER", "tidak-ada")
    assert geo.refine(ANALIS, IP, {"job_id": started["job_id"]})[0]["code"] == "AI_NOT_READY"
    assert [r["result"] for r in audit_rows(geo)] == ["SUKSES"]


def test_job_hanya_untuk_pemiliknya(geo, monkeypatch):
    use_provider(geo, monkeypatch, [answer(candidate())])
    started, _ = geo.start(ANALIS, IP, payload(make_photo(gps=MONAS)))
    job_id = started["job_id"]
    assert geo.job_status(ANALIS_LAIN, job_id)[1] == 404
    assert geo.refine(ANALIS_LAIN, IP, {"job_id": job_id})[1] == 404
    assert geo.set_verdict(ANALIS_LAIN, IP, {"job_id": job_id, "index": 0, "verdict": "salah"})[1] == 404
    assert geo.job_status(ANALIS, "tidak-ada")[1] == 404 and geo.job_status(ANALIS, None)[1] == 404


def test_job_tidak_bisa_dijalankan_dua_kali(geo, monkeypatch):
    _, data = run_ai(geo, monkeypatch, [answer(candidate())])
    out, status = geo.refine(ANALIS, IP, {"job_id": data["job_id"]})
    assert status == 409 and out["code"] == "BAD_STATE"


def test_tandai_terverifikasi_dan_salah(geo, monkeypatch):
    _, data = run_ai(geo, monkeypatch, [answer(candidate())], raw=make_photo(gps=MONAS))
    job_id = data["job_id"]
    out, status = geo.set_verdict(ANALIS, IP, {"job_id": job_id, "index": 1, "verdict": "terverifikasi"})
    assert status == 200 and out["candidates"][1]["verdict"] == "terverifikasi"
    out, _ = geo.set_verdict(ANALIS, IP, {"job_id": job_id, "index": 0, "verdict": "salah"})
    assert [c.get("verdict") for c in out["candidates"]] == ["salah", "terverifikasi"]
    for bad in ({"index": 5, "verdict": "salah"}, {"index": "0", "verdict": "salah"},
                {"index": True, "verdict": "salah"}, {"index": 0, "verdict": "mungkin"}):
        assert geo.set_verdict(ANALIS, IP, {"job_id": job_id, **bad})[1] == 400
    rows = [r for r in audit_rows(geo) if r["action"].startswith("Geolokasi foto: tandai")]
    assert [r["action"] for r in rows] == ["Geolokasi foto: tandai terverifikasi", "Geolokasi foto: tandai salah"]
    assert rows[0]["detail"].startswith("kandidat 2 (ai)") and rows[0]["target_ref"] == "sha256:" + data["sha256"]


def test_foto_dan_job_lama_dibuang_dari_memori(geo):
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    job = geo._JOBS[started["job_id"]]
    job["created"] -= geo.IMAGE_TTL_S + 1
    data, _ = geo.job_status(ANALIS, started["job_id"])
    assert data["has_image"] is False and job["image"] is None
    assert geo.refine(ANALIS, IP, {"job_id": started["job_id"]})[0]["code"] in ("AI_NOT_READY", "IMAGE_GONE")
    job["created"] -= geo.JOB_TTL_S
    assert geo.job_status(ANALIS, started["job_id"])[1] == 404 and geo._JOBS == {}


def test_foto_dibuang_tepat_waktu_tanpa_permintaan_baru(geo, monkeypatch):
    monkeypatch.setattr(geo, "IMAGE_TTL_S", 0.05)
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    job = geo._JOBS[started["job_id"]]
    assert job["image"] is not None
    deadline = time.time() + 5
    while job["image"] is not None and time.time() < deadline:
        time.sleep(0.05)
    assert job["image"] is None


# ---------------------------------------------------------------------------
# Penyamaran orang (pendeteksi tiruan; YOLO sungguhan tidak dipakai di pengujian)
# ---------------------------------------------------------------------------

def make_textured_photo(size=(400, 300)):
    """Foto uji bermotif, supaya penyamaran terlihat sebagai hilangnya detail."""
    img = Image.new("RGB", size)
    img.putdata([((x * 37) % 256, (y * 53) % 256, ((x + y) * 11) % 256) for y in range(size[1]) for x in range(size[0])])
    out = io.BytesIO()
    img.save(out, "JPEG", quality=95)
    return out.getvalue()


def use_detector(geo, monkeypatch, boxes):
    monkeypatch.setattr(geo, "people_blur_available", lambda: True)
    if isinstance(boxes, Exception):
        def detect(image):
            raise boxes
    else:
        def detect(image):
            return list(boxes)
    monkeypatch.setattr(geo, "detect_people", detect)


def detail_level(img, box):
    """Jumlah warna berbeda di dalam kotak: ukuran kasar banyaknya detail."""
    return len(img.crop(box).getcolors(maxcolors=1 << 24))


def test_orang_disamarkan_sebelum_disimpan_dan_dikirim(geo, monkeypatch):
    box = (100, 80, 160, 200)  # 60x120 px dari 400x300 = 6% foto
    use_detector(geo, monkeypatch, [box])
    fake = use_provider(geo, monkeypatch, [answer(candidate())])
    raw = make_textured_photo()
    started, status = geo.start(ANALIS, IP, {**payload(raw), "no_people": False})  # centang tidak diperlukan
    assert status == 200 and started["people_blurred"] == 1

    original = Image.open(io.BytesIO(raw)).convert("RGB")
    stored = Image.open(io.BytesIO(geo._JOBS[started["job_id"]]["image"])).convert("RGB")
    inner, outside = (110, 90, 150, 190), (250, 80, 310, 200)
    assert detail_level(stored, inner) < detail_level(original, inner) / 5
    assert detail_level(stored, outside) > detail_level(original, outside) / 2

    geo.refine(ANALIS, IP, {"job_id": started["job_id"]})
    wait_done(geo, ANALIS, started["job_id"])
    sent = Image.open(io.BytesIO(fake.calls[0]["turns"][0]["image"])).convert("RGB")
    assert detail_level(sent, inner) < detail_level(original, inner) / 5
    assert "penyamaran orang: 1 orang" in audit_rows(geo)[0]["detail"]
    assert geo.info(ANALIS)["people_blur"] is True


def test_tanpa_orang_tidak_ada_yang_disamarkan(geo, monkeypatch):
    use_detector(geo, monkeypatch, [])
    raw = make_textured_photo()
    started, _ = geo.start(ANALIS, IP, payload(raw))
    assert started["people_blurred"] == 0
    stored = Image.open(io.BytesIO(geo._JOBS[started["job_id"]]["image"])).convert("RGB")
    original = Image.open(io.BytesIO(raw)).convert("RGB")
    assert detail_level(stored, (100, 80, 160, 200)) > detail_level(original, (100, 80, 160, 200)) / 2


def test_foto_dengan_subjek_utama_orang_ditolak(geo, monkeypatch):
    use_detector(geo, monkeypatch, [(50, 20, 250, 290)])  # 200x270 px = 45% foto
    data, status = geo.start(ANALIS, IP, payload(make_textured_photo()))
    assert status == 400 and data["code"] == "PEOPLE_MAIN_SUBJECT" and geo._JOBS == {}
    (row,) = audit_rows(geo)
    assert row["result"] == "DITOLAK" and row["target_ref"].startswith("sha256:")


def test_ambang_subjek_utama(geo):
    size = (1000, 1000)
    assert geo.people_are_main_subject(size, []) is False
    assert geo.people_are_main_subject(size, [(0, 0, 400, 400)]) is False               # 16%
    assert geo.people_are_main_subject(size, [(0, 0, 500, 500)]) is True                # 25%
    assert geo.people_are_main_subject(size, [(0, 0, 400, 400)] * 3) is True            # 48% bersama-sama
    assert geo.people_are_main_subject(size, [(0, 0, 300, 300)] * 3) is False           # 27% bersama-sama


def test_pendeteksi_gagal_berarti_foto_tidak_diproses(geo, monkeypatch):
    use_detector(geo, monkeypatch, RuntimeError("model rusak /jalur/internal"))
    data, status = geo.start(ANALIS, IP, payload(make_textured_photo()))
    assert status == 500 and data["code"] == "PEOPLE_DETECTOR_FAILED" and "internal" not in data["error"]
    assert geo._JOBS == {} and audit_rows(geo)[0]["result"] == "GAGAL"


def test_tanpa_pendeteksi_centang_tetap_wajib(geo):
    data, status = geo.start(ANALIS, IP, {**payload(make_photo()), "no_people": False})
    assert status == 400 and data["code"] == "NO_CONFIRM"
    started, _ = geo.start(ANALIS, IP, payload(make_photo()))
    assert started["people_blurred"] is None
    assert "pendeteksi tidak terpasang" in audit_rows(geo)[0]["detail"]


# ---------------------------------------------------------------------------
# Kirim kandidat terverifikasi ke peta C4ISR
# ---------------------------------------------------------------------------

def use_map(geo, monkeypatch, fail=False):
    saved = []

    def add(**kwargs):
        if fail:
            raise RuntimeError("basis data terkunci")
        saved.append(kwargs)
        return {"ok": True, "anno_id": f"ANN-{len(saved)}", "kind": kwargs["kind"]}

    monkeypatch.setattr(geo, "_add_annotation", add)
    return saved


def test_kirim_ke_peta_hanya_untuk_kandidat_terverifikasi(geo, monkeypatch):
    saved = use_map(geo, monkeypatch)
    nakal = candidate(radius_m=400, tempat='Alun-alun <img src=x onerror="alert(1)"> & taman')
    _, data = run_ai(geo, monkeypatch, [answer(nakal)])
    job_id = data["job_id"]
    out, status = geo.send_to_map(ANALIS, IP, {"job_id": job_id, "index": 0})
    assert status == 409 and out["code"] == "NOT_VERIFIED" and saved == []

    geo.set_verdict(ANALIS, IP, {"job_id": job_id, "index": 0, "verdict": "terverifikasi"})
    out, status = geo.send_to_map(ANALIS, IP, {"job_id": job_id, "index": 0})
    assert status == 200 and out["candidates"][0]["on_map"] is True
    circle, pin = saved
    assert (circle["kind"], circle["radius_m"]) == ("circle", 400) and (pin["kind"], pin["radius_m"]) == ("marker", 0.0)
    for anno in saved:
        assert (anno["lat"], anno["lon"], anno["created_by"]) == (-6.2, 106.8, "analis.intel")
        assert not set(anno["label"]) & set("<>&\"'`")
        assert anno["label"].startswith("Geolokasi foto: Alun-alun") and "radius 400 m" in anno["label"]

    assert geo.send_to_map(ANALIS, IP, {"job_id": job_id, "index": 0})[0]["code"] == "ALREADY_SENT"
    assert geo.set_verdict(ANALIS, IP, {"job_id": job_id, "index": 0, "verdict": "salah"})[0]["code"] == "ALREADY_SENT"
    assert geo.send_to_map(ANALIS_LAIN, IP, {"job_id": job_id, "index": 0})[1] == 404
    assert geo.send_to_map(ANALIS, IP, {"job_id": job_id, "index": 9})[1] == 400
    assert len(saved) == 2
    row = audit_rows(geo)[-1]
    assert row["action"] == "Geolokasi foto: kirim ke peta C4ISR" and "anotasi ANN-1, ANN-2" in row["detail"]


def test_kirim_ke_peta_gagal_bisa_diulang(geo, monkeypatch):
    use_map(geo, monkeypatch, fail=True)
    _, data = run_ai(geo, monkeypatch, [answer(candidate())])
    geo.set_verdict(ANALIS, IP, {"job_id": data["job_id"], "index": 0, "verdict": "terverifikasi"})
    out, status = geo.send_to_map(ANALIS, IP, {"job_id": data["job_id"], "index": 0})
    assert status == 500 and out["code"] == "MAP_FAILED"
    saved = use_map(geo, monkeypatch)
    assert geo.send_to_map(ANALIS, IP, {"job_id": data["job_id"], "index": 0})[1] == 200 and len(saved) == 2


def test_kirim_ke_peta_mati_bersama_fitur(geo, monkeypatch):
    saved = use_map(geo, monkeypatch)
    monkeypatch.setenv("OMNI_AIRGAP", "1")
    assert geo.send_to_map(ANALIS, IP, {"job_id": "x", "index": 0})[0]["code"] == "AIRGAP" and saved == []


# ---------------------------------------------------------------------------
# Penyedia Claude: bentuk permintaan, tanpa jaringan
# ---------------------------------------------------------------------------

class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_penyedia_claude_bentuk_permintaan(geo, monkeypatch):
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"], seen["headers"] = request.full_url, dict(request.header_items())
        seen["body"] = json.loads(request.data.decode("utf-8"))
        return _FakeResponse(json.dumps({"stop_reason": "end_turn", "content": [
            {"type": "thinking", "thinking": "..."}, {"type": "text", "text": '{"aksi": "jawab"}'}]}).encode())

    monkeypatch.setattr(geo.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OMNI_PHOTO_GEO_MODEL", "model-contoh")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "kunci-uji-bukan-rahasia")
    provider = geo.get_provider()
    assert provider.name == "claude" and provider.ready() == (True, "")
    text = provider.complete("sistem", [{"role": "user", "text": "halo", "image": b"\xff\xd8JPEG"}], 123)
    assert text == '{"aksi": "jawab"}'
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"]["X-api-key"] == "kunci-uji-bukan-rahasia"
    body = seen["body"]
    assert set(body) == {"model", "max_tokens", "system", "messages"}  # tanpa temperature
    assert body["model"] == "model-contoh" and body["max_tokens"] == 123
    image, text_block = body["messages"][0]["content"]
    assert image["source"] == {"type": "base64", "media_type": "image/jpeg", "data": b64(b"\xff\xd8JPEG")}
    assert text_block == {"type": "text", "text": "halo"}


def test_penyedia_claude_galat_tidak_membocorkan_kunci(geo, monkeypatch):
    import urllib.error

    def fake_urlopen(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(
            json.dumps({"error": {"message": "invalid x-api-key"}}).encode()))

    monkeypatch.setattr(geo.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setenv("OMNI_PHOTO_GEO_MODEL", "model-contoh")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "kunci-uji-bukan-rahasia")
    with pytest.raises(geo.ProviderError) as err:
        geo.get_provider().complete("sistem", [{"role": "user", "text": "halo"}], 10)
    assert "HTTP 401" in str(err.value) and "kunci-uji" not in str(err.value)
