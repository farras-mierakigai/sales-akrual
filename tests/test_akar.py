"""Tes sumber data Akar: sambungan kunci, tarik data (respons Akar tiruan), aturan file-penuh vs Akar, gabung ke ringkasan & produk.

Jalankan dari root repo:  python3 tests/test_akar.py   (atau pytest). Pakai SQLite sementara, tanpa jaringan.
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

if "db" in sys.modules:
    import db
    TMP = db.DATA
else:
    TMP = tempfile.mkdtemp(prefix="sa-akar-")
    os.environ.update(SA_MODE="server", SA_DATA_DIR=TMP, SA_DB_URL="sqlite:///" + os.path.join(TMP, "t.db"),
                      SA_ADMIN_USER="farras", SA_ADMIN_PASS="rahasia-tim-2026", SA_SECRET="x" * 32,
                      SA_GOOGLE_CLIENT_ID="id", SA_GOOGLE_CLIENT_SECRET="secret", SA_BASE_URL="https://apps.test")

import pandas as pd                      # noqa: E402
import db, auth, akar, app as appmod     # noqa: E402
from fastapi.testclient import TestClient   # noqa: E402

auth.bootstrap_from_env()
TOKO = "TokoAkar"
KEY = "akr_tes0000000000000000000000000000000000000000"


def farras():
    c = TestClient(appmod.app, base_url="https://apps.test")
    assert c.post("/api/login", json=dict(username="farras", password="rahasia-tim-2026")).status_code == 200
    return c


def shopee_xlsx(path, rows):
    """rows: (order_id, tanggal, status, sku, produk, qty, subtotal)"""
    df = pd.DataFrame([{"No. Pesanan": o, "Waktu Pesanan Dibuat": d, "Status Pesanan": st, "Status Pembatalan/ Pengembalian": "",
                        "Nomor Referensi SKU": sku, "Nama Produk": p, "Nama Variasi": "Hitam", "Jumlah": q, "Subtotal Pesanan": sub,
                        "Harga Awal": sub, "Metode Pembayaran": "COD", "Alasan Pembatalan": "", "Username (Pembeli)": "u" + o,
                        "Nama Penerima": "x", "No. Telepon": "1"} for o, d, st, sku, p, q, sub in rows])
    df.to_excel(path, index=False)


# respons Akar tiruan: Shopee akun 1, TikTok akun 2 (Okt & Nov), Lazada akun 3 (tidak didukung)
LAP = {(1, "2026-10"): dict(gross_sales=1_000_000, order_count=10, cancelled_count=2, cancelled_sales=200_000, retur_total=-100_000,
                            ledger={"dana": 900_000, "biaya": -150_000, "biaya_by_attr": {"Biaya Administrasi": -100_000, "Biaya Layanan": -50_000}}),
       (1, "2026-11"): dict(gross_sales=2_000_000, order_count=20, cancelled_count=4, cancelled_sales=400_000, retur_total=0,
                            ledger={"dana": 1_800_000, "biaya": -300_000, "biaya_by_attr": {"Biaya Administrasi": -300_000}}),
       (1, "2026-09"): dict(gross_sales=999_999, order_count=9, cancelled_count=0, cancelled_sales=0, retur_total=0, ledger={}),
       (2, "2026-11"): dict(gross_sales=500_000, order_count=5, cancelled_count=1, cancelled_sales=50_000, retur_total=0,
                            ledger={"dana": 450_000, "biaya": -60_000, "biaya_by_attr": {"Platform commission fee": -60_000}})}
SKU = {(1, "2026-10", "all"): [dict(sku="SKU1", nama="Kemeja Akar - Hitam", total_qty=12, gross_sales=1_200_000, order_count=12)],
       (1, "2026-10", "cancelled"): [dict(sku="SKU1", nama="Kemeja Akar - Hitam", total_qty=2, gross_sales=200_000, order_count=2)],
       (1, "2026-11", "all"): [dict(sku="SKU1", nama="x", total_qty=20, gross_sales=2_000_000, order_count=20),
                               dict(sku="BARU9", nama="Produk Baru", total_qty=4, gross_sales=400_000, order_count=4)],
       (1, "2026-11", "cancelled"): [dict(sku="BARU9", nama="Produk Baru", total_qty=4, gross_sales=400_000, order_count=4)],
       (2, "2026-11", "all"): [dict(sku="SKU1", nama="Kemeja TT", total_qty=6, gross_sales=550_000, order_count=6)],
       (2, "2026-11", "cancelled"): [dict(sku="SKU1", nama="Kemeja TT", total_qty=1, gross_sales=50_000, order_count=1)]}
CALLS = []


def fake_call(api_key, op, params, tries=3):
    CALLS.append(op)
    if api_key != KEY:
        raise akar.AkarError("UNAUTHORIZED: kunci tidak dikenal")
    if op == "daftar_akun_marketplace":
        return [dict(id=1, toko="Toko S", platform_kode="shopee", is_current=True),
                dict(id=2, toko="Toko T", platform_kode="tiktok-fulfillment", is_current=False),
                dict(id=3, toko="Toko L", platform_kode="lazada", is_current=True)]
    if op == "laporan_marketplace":
        acc, m = params["toko_mp_ids"][0], f"{params['tahun']}-{params['bulan']:02d}"
        x = LAP.get((acc, m))
        if not x:
            return {"by_account": {str(acc): {"gross_sales": 0, "order_count": 0}}}
        per = f"{params['tahun'] % 100:02d}{params['bulan']:02d}"
        a = {k: v for k, v in x.items() if k != "ledger"}
        a["ledger_per_period"] = {per: x["ledger"]}
        return {"by_account": {str(acc): a}}
    if op == "margin_per_sku_marketplace":
        acc, m = params["toko_mp_ids"][0], params["date_from"][:7]
        items = SKU.get((acc, m, params["status"]), [])
        return dict(items=items[params.get("offset", 0):], has_more=False)
    raise AssertionError(op)


akar.call = fake_call


def test_akar_flow():
    c = farras()
    assert c.post("/api/toko", json=dict(name=TOKO)).status_code == 200
    # file Shopee: September penuh (1–30), November hanya tanggal 1
    for name, rows in (("Order.all.sep.xlsx", [("S1", "2026-09-01 10:00", "Selesai", "SKU1", "Kemeja", 1, 100_000),
                                               ("S2", "2026-09-30 10:00", "Selesai", "SKU1", "Kemeja", 2, 200_000)]),
                       ("Order.all.nov.xlsx", [("N1", "2026-11-01 09:00", "Selesai", "SKU1", "Kemeja", 1, 100_000)])):
        sp = os.path.join(TMP, name)
        shopee_xlsx(sp, rows)
        with open(sp, "rb") as fh:
            r = c.post("/api/upload", data=dict(toko=TOKO), files=[("files", (name, fh.read()))])
        assert r.status_code == 200 and r.json()[0]["ok"], r.text
    db.hpp_save(TOKO, master={"items": [dict(name="Kemeja", kode="SKU1", hpp=40_000)], "col": "hpp"})

    # kunci salah ditolak, kunci benar → akun ditemukan (Lazada tidak didukung → tidak aktif)
    assert c.post("/api/akar", json=dict(toko=TOKO, api_key="akr_salah")).status_code == 400
    st = c.post("/api/akar", json=dict(toko=TOKO, api_key=KEY)).json()
    assert st["linked"] and KEY not in json.dumps(st)                          # kunci tidak pernah dikirim balik utuh
    acc = {a["id"]: a for a in st["accounts"]}
    assert acc[1]["aktif"] and acc[2]["aktif"] and not acc[3]["aktif"] and "sambungan lama" in acc[2]["nama"]

    r = c.post("/api/akar/sync", json=dict(toko=TOKO, m_from="2026-09", m_to="2026-11"))
    assert r.status_code == 200, r.text
    stored = {(x["platform"], x["month"]): x for x in r.json()["status"]["stored"]}
    assert not stored[("Shopee", "2026-09")]["dipakai"]                         # file menutup September → tetap file
    assert stored[("Shopee", "2026-10")]["dipakai"] and stored[("Shopee", "2026-11")]["dipakai"]

    S = c.get("/api/summary", params=dict(toko=TOKO)).json()
    rows = {x["month"]: x for x in S["rows"]}
    assert rows["2026-09"]["bruto"] == 300_000 and not rows["2026-09"].get("sumber")      # angka file, Akar Sep diabaikan
    o = rows["2026-10"]
    assert o["sumber"] == "akar" and o["bruto"] == 900_000                    # 1.000.000 − retur 100.000
    assert o["pesanan_terjual"] == 10 and o["pesanan_batal"] == 2 and o["pesanan_masuk"] == 12
    assert o["qty_terjual"] == 10 and o["hpp"] == 400_000                      # qty Akar × HPP master apps (SKU1 = 40.000)
    assert o["biaya_admin"] == -100_000 and o["biaya_layanan"] == -50_000 and o["total_potongan"] == -150_000
    assert o["laba_mp"] == 900_000 - 150_000 - 400_000
    n = rows["2026-11"]
    assert n["bruto"] == 2_000_000 + 500_000                                   # file 1 Nov (100.000) dibuang; Shopee + TikTok Akar
    assert n["hpp"] == 20 * 40_000 + 5 * 40_000                                # BARU9 batal semua → qty 0
    assert "TikTok" in n["akar_note"]
    assert S["totals"]["bruto"] == 300_000 + 900_000 + 2_500_000
    assert S["by_platform"]["shopee"]["bruto"] == 300_000 + 900_000 + 2_000_000
    assert S["by_platform"]["tiktok"]["bruto"] == 500_000 and "tokopedia" not in S["by_platform"]
    assert "2026-10" in S["all_months"] and S["akar"]["months"]

    # filter platform & bulan
    sh = c.get("/api/summary", params=dict(toko=TOKO, platform="shopee", m_from="2026-11", m_to="2026-11")).json()
    assert [x["month"] for x in sh["rows"]] == ["2026-11"] and sh["rows"][0]["bruto"] == 2_000_000

    # produk: SKU Akar memakai nama listing dari file lama (Kemeja / Hitam) supaya menyatu dengan data file
    P = {p["product"]: p for p in S["breakdown"]["products"]}
    assert P["Kemeja"]["qty"] == 3 + 10 + 20 and P["Kemeja"]["akar"]          # nama listing dicocokkan per platform
    assert P["Kemeja TT"]["qty"] == 5 and P["Kemeja TT"]["hpp"] == 5 * 40_000  # SKU TikTok tanpa file lama: nama Akar, HPP lewat kode
    assert P["Produk Baru"]["qty"] == 0 and P["Produk Baru"]["nilai_batal"] == 400_000
    assert S["breakdown"]["products_total"]["bruto"] == 300_000 + 1_000_000 + 2_000_000 + 500_000

    # pilih akun: matikan TikTok → November hanya Shopee
    st = c.post("/api/akar", json=dict(toko=TOKO, aktif=[1])).json()
    S2 = c.get("/api/summary", params=dict(toko=TOKO)).json()
    assert {x["month"]: x for x in S2["rows"]}["2026-11"]["bruto"] == 2_000_000

    # hapus sambungan → kembali ke angka file saja
    assert c.delete("/api/akar", params=dict(toko=TOKO)).status_code == 200
    S3 = c.get("/api/summary", params=dict(toko=TOKO)).json()
    r3 = {x["month"]: x for x in S3["rows"]}
    assert "2026-10" not in r3 and r3["2026-11"]["bruto"] == 100_000


def test_file_full_rule():
    f = [dict(kind="shopee_orders", orders_from="2026-10-01", orders_to="2026-10-15"),
         dict(kind="shopee_orders", orders_from="2026-10-15", orders_to="2026-10-31")]
    assert akar.file_full(f, "Shopee", "2026-10")
    assert not akar.file_full(f, "TikTok", "2026-10")
    assert not akar.file_full([dict(kind="shopee_orders", orders_from="2026-10-01", orders_to="2026-10-20")], "Shopee", "2026-10")
    assert akar.file_full([dict(kind="shopee_orders", orders_from="2026-10-02", orders_to="2026-10-30")], "Shopee", "2026-10")   # toleransi 1 hari


def test_tiktok_estimate():
    O = pd.DataFrame([dict(platform="TikTok", month="2026-09", sku="A", qty=2.0, bruto=200.0, is_batal=False, is_retur=False),
                      dict(platform="TikTok", month="2026-08", sku="B", qty=1.0, bruto=50.0, is_batal=False, is_retur=False),
                      dict(platform="TikTok", month="2026-09", sku="B", qty=9.0, bruto=900.0, is_batal=True, is_retur=False)])
    S = pd.DataFrame([dict(platform="TikTok", month="2026-10", sku="A", qty=15.0, gross=1000.0, orders=15),
                      dict(platform="TikTok", month="2026-10", sku="B", qty=5.0, gross=150.0, orders=5),
                      dict(platform="TikTok", month="2026-10", sku="C", qty=8.0, gross=10.0, orders=8),
                      dict(platform="Shopee", month="2026-10", sku="A", qty=7.0, gross=700.0, orders=7)])
    S["qty_raw"], S["faktor"] = S["qty"], 1.0
    akar._estimate_tiktok(S, O)
    q = dict(zip(zip(S.platform, S.sku), S.qty))
    assert q[("TikTok", "A")] == 10 and q[("TikTok", "B")] == 3        # harga terakhir non-batal: A 100, B 50 (Agustus)
    assert q[("TikTok", "C")] == 5.2                                    # tanpa harga → 8 × (13/20)
    assert q[("Shopee", "A")] == 7                                      # Shopee tidak disentuh


if __name__ == "__main__":
    test_file_full_rule()
    test_tiktok_estimate()
    test_akar_flow()
    print("ok")
