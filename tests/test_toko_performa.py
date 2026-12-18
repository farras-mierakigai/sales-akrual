"""Tes performa toko: parser Performa Produk Shopee + analysis.store_performance (Penjualan = Pengunjung × CR × AOV).

Jalankan dari root repo:  python3 tests/test_toko_performa.py   (atau pytest). Tanpa database.
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import openpyxl            # noqa: E402
import pandas as pd        # noqa: E402
import parsers             # noqa: E402
import analysis            # noqa: E402

HDR = ["Kode Produk", "Produk", "Status Produk Saat Ini", "Kode Variasi", "Nama Variasi", "Status Variasi Saat Ini", "Kode Variasi",
       "SKU Induk", "Total Penjualan (Pesanan Dibuat) (IDR)", "Penjualan (Pesanan Siap Dikirim) (IDR)", "Jumlah Produk Dilihat",
       "Produk Diklik", "Persentase Klik", "Pesanan Dibuat", "Pesanan Siap Dikirim", "Total Pembeli (Pesanan Dibuat)",
       "Pengunjung Produk (Kunjungan)", "Klik Pencarian", "Pengunjung Produk (Menambahkan Produk ke Keranjang)"]


def _xlsx(path, rows):
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = parsers.TRAFFIC_SHEET
    ws.append(HDR)
    for r in rows:
        ws.append(r)
    wb.create_sheet("Iklankan")
    wb.save(path)


def _row(kode, nama, dilihat, klik, pengunjung, keranjang, pembeli, var="-"):
    return [kode, nama, "Normal", var, "-", "-", "-", "-", "1.000.000", "900.000", f"{dilihat:,}".replace(",", "."),
            str(klik), "5,00%", "10", "9", str(pembeli), str(pengunjung), "50", str(keranjang)]


def test_parse_and_detect():
    d = tempfile.mkdtemp()
    p = os.path.join(d, "parentskudetail.20261101_20261130 (2).xlsx")
    _xlsx(p, [_row("1", "Brand - A", 10000, 500, 400, 80, 20), _row("1", "Brand - A", 0, 0, 0, 0, 5, var="111"),
              _row("2", "Brand - B", 2000, 100, 90, 9, 3)])
    assert parsers.detect(p) == "shopee_traffic"
    r = parsers.parse_file(p)
    T = r["traffic"]
    assert len(T) == 2 and T["dilihat"].tolist() == [10000.0, 2000.0], T   # baris variasi dibuang
    assert T["period_from"].iloc[0] == pd.Timestamp("2026-11-01") and r["meta"]["summary"]["pengunjung"] == 490
    bad = os.path.join(d, "performa.xlsx")
    _xlsx(bad, [_row("1", "Brand - A", 1, 1, 1, 1, 1)])
    try:
        parsers.parse_file(bad)
        assert False, "nama file tanpa periode harus ditolak"
    except ValueError:
        pass


def _orders(month, n, price, item="A", qty=1, batal=0):
    rows = []
    for i in range(n + batal):
        rows.append(dict(platform="Shopee", channel="Shopee", order_id=f"{month}-{item}-{i}",
                         created=pd.Timestamp(month + "-01") + pd.offsets.MonthEnd(0) if i == 0 else pd.Timestamp(month + "-10"),
                         is_unpaid=False, is_batal=i >= n, is_retur=False, product=f"Brand - {item}", qty=float(qty),
                         bruto=float(price * qty), hpp_item=item, hpp_unit=1000.0, buyer_key=f"b{i}"))
    return rows


def _traffic(month, kode, item, dilihat, klik, pengunjung, keranjang, pembeli, days=None):
    d0 = pd.Timestamp(month + "-01")
    d1 = d0 + pd.offsets.MonthEnd(0) if days is None else d0 + pd.Timedelta(days=days - 1)
    return dict(platform="Shopee", kode_produk=kode, product=f"Brand - {item}", status="Normal", period_from=d0, period_to=d1,
                dilihat=float(dilihat), diklik=float(klik), pengunjung=float(pengunjung), halaman=0.0, tanpa_beli=0.0, klik_cari=0.0,
                suka=0.0, keranjang_pengunjung=float(keranjang), keranjang_produk=0.0, pesanan_dibuat=0.0, pesanan_siap=0.0,
                unit_dibuat=0.0, unit_siap=0.0, pembeli_dibuat=float(pembeli), pembeli_siap=0.0, penjualan_dibuat=0.0,
                penjualan_siap=0.0, line_key=f"{kode}|{month}|{days}", file="f", file_mtime=1.0)


def test_store_performance_identity_and_recs():
    O, T = [], []
    for m in ("2026-06", "2026-07", "2026-08"):
        O += _orders(m, 40, 100000)
        T.append(_traffic(m, "1", "A", 100000, 5000, 1000, 200, 40))
    # Sep: impresi -50%, pengunjung -50%, CR sama, AOV sama
    O += _orders("2026-09", 20, 100000, batal=10)
    T.append(_traffic("2026-09", "1", "A", 50000, 2500, 500, 100, 20))
    T.append(_traffic("2026-09", "1", "A", 1, 1, 1, 1, 1, days=10))          # file parsial: dikalahkan file sebulan penuh
    P = analysis.store_performance(pd.DataFrame(O), pd.DataFrame(), pd.DataFrame(T), None, None, "shopee", "2026-09")
    c, b = P["cur"], P["bench"]
    assert P["bench_months"] == ["2026-06", "2026-07", "2026-08"]
    assert c["pengunjung"] == 500 and b["pengunjung"] == 1000 and abs(c["cr"] - 0.04) < 1e-9 and abs(b["cr"] - 0.04) < 1e-9
    assert abs(c["aov"] - 100000) < 1e-6 and P["delta"] == 2000000 - 4000000
    e = P["effects"]
    assert abs(e["traffic"] + e["cr"] + e["aov"] - P["delta"]) < 1e-3 and abs(e["traffic"] - P["delta"]) < 1e-3
    titles = [r["title"] for r in P["recommendations"]]
    assert any("impresi" in t for t in titles), titles
    assert any("batal" in t for t in titles), titles                     # 10/30 batal vs 0
    assert P["products"][0]["item"] == "A" and abs(P["products"][0]["e_traffic"] - P["delta"]) < 1e-3


def test_month_without_orders_skipped():
    O = _orders("2026-08", 10, 1000)
    T = [_traffic("2026-08", "1", "A", 100, 10, 10, 2, 1), _traffic("2026-09", "1", "A", 100, 10, 10, 2, 1)]
    P = analysis.store_performance(pd.DataFrame(O), pd.DataFrame(), pd.DataFrame(T), None, None, "shopee")
    assert P["months"] == ["2026-08"] and P["skipped_months"] == ["2026-09"] and P["month"] == "2026-08", P["months"]


def test_tiktok_without_akar():
    P = analysis.store_performance(pd.DataFrame(_orders("2026-09", 5, 1000)), pd.DataFrame(),
                                   pd.DataFrame([_traffic("2026-09", "1", "A", 1, 1, 1, 1, 1)]), None, None, "tiktok")
    assert P["has_traffic"] is False



def test_mtd_scaled_bench_and_ads():
    """Bulan berjalan (Des 1–15, tanpa file traffic): pembanding disetarakan 15 hari, dibedah Pesanan × AOV; iklan per kanal
    dari tab Iklan (Meta reguler & CPAS ke Shopee, TikTok Ads tidak), lalu dari Akar harian bila ada."""
    O, T = [], []
    for m in ("2026-09", "2026-10", "2026-11"):
        O += _orders(m, 30, 100000)
        T.append(_traffic(m, "1", "A", 100000, 5000, 1000, 200, 30))
    dec = [dict(r, created=pd.Timestamp("2026-12-%02d" % (1 + i % 15)))
           for i, r in enumerate(_orders("2026-12", 15, 100000))]
    O += dec
    ads = dict(channels=["Iklan Shopee Ads", "Iklan Meta Ads", "Iklan Shopee CPAS", "Iklan Tiktok Ads"],
               attribution={"Iklan Shopee Ads": "shopee", "Iklan Meta Ads": "shopee", "Iklan Shopee CPAS": "shopee", "Iklan Tiktok Ads": "tiktok"},
               months={m: {"Iklan Shopee Ads": 300000, "Iklan Meta Ads": 200000, "Iklan Shopee CPAS": 100000, "Iklan Tiktok Ads": 999}
                       for m in ("2026-09", "2026-10", "2026-11")})
    ads["months"]["2026-12"] = {"Iklan Shopee Ads": 100000, "Iklan Meta Ads": 50000, "Iklan Shopee CPAS": 0, "Iklan Tiktok Ads": 5}
    P = analysis.store_performance(pd.DataFrame(O), pd.DataFrame(), pd.DataFrame(T), ads, None, "shopee")
    assert P["month"] == "2026-12" and P["days"] == 15 and not P["full"] and P["cur"]["pengunjung"] is None
    b = P["bench"]
    # tiap bulan pembanding disetarakan 15 hari: Sep 30 → ×0,5; Okt 31 → ×15/31; Nov 30 → ×0,5
    f = (0.5 + 15 / 31 + 0.5) / 3
    assert abs(b["penjualan"] - 3000000 * f) < 1e-3 and abs(b["pesanan"] - 30 * f) < 1e-6, b
    e = P["effects"]
    assert e["traffic"] is None and abs(e["pesanan"] + e["aov"] - P["delta"]) < 1e-3
    assert abs(P["projection"]["penjualan"] - 1500000 / 15 * 31) < 1e-3
    S = P["summary"]          # kesimpulan tetap memakai kerangka Pengunjung × Konversi × AOV
    assert S["headline"].startswith("Penjualan Shopee Des 2026 (1–15, MTD)") and "Pengunjung × Konversi" in S["cause"][0]
    assert any(x["var"] == "data" for x in S["actions"]) and S["actions"][-1]["var"] == "data"
    pr = P["products"][0]      # per produk tanpa traffic: pengunjung kosong (bukan 0), efek pesanan + AOV = selisih
    assert pr["pengunjung"] is None and pr["b_pengunjung"] is None and pr["cr"] is None
    assert abs(pr["e_pesanan"] + pr["e_aov"] - pr["d_penjualan"]) < 1e-3
    rows = {r["kanal"]: r for r in P["ads"]["rows"]}
    assert set(rows) == {"Shopee Ads", "Meta Ads", "Meta CPAS"} and rows["Shopee Ads"]["spend"] == 100000
    assert abs(rows["Meta Ads"]["b_spend"] - 200000 * f) < 1e-3 and P["ads"]["total"] == 150000
    # Akar harian menggantikan tab Iklan untuk bulan itu, dengan ROAS
    AD = pd.DataFrame([dict(akun="Eltahj CPAS Shopee", channel="facebook", tanggal="2026-12-03", spend=1000, impressions=100, clicks=10, orders=2, revenue=8000),
                       dict(akun="Eltahj", channel="tiktok", tanggal="2026-12-03", spend=500, impressions=0, clicks=0, orders=1, revenue=900),
                       dict(akun="Eltahj", channel="shopee", tanggal="2026-12-20", spend=7, impressions=1, clicks=1, orders=0, revenue=0)])
    P = analysis.store_performance(pd.DataFrame(O), pd.DataFrame(), pd.DataFrame(T), ads, None, "shopee", AD=AD)
    rows = {r["kanal"]: r for r in P["ads"]["rows"]}
    assert rows["Meta CPAS"]["spend"] == 1000 and rows["Meta CPAS"]["roas"] == 8 and rows["Meta CPAS"]["src"] == "Akar"
    assert "TikTok Ads" not in rows and (rows.get("Shopee Ads") or {}).get("spend") is None   # 20 Des di luar MTD 1–15
    # TikTok: pengunjung dari Akar Analitik Toko
    Ot = [dict(r, platform="TikTok", channel="TikTok") for r in dec]
    AT = pd.DataFrame([dict(akun="Eltahj", channel="tiktok", tanggal="2026-12-%02d" % d, pengunjung=100) for d in range(1, 16)])
    P = analysis.store_performance(pd.DataFrame(Ot), pd.DataFrame(), pd.DataFrame(), ads, None, "tiktok", AT=AT)
    assert P["cur"]["pengunjung"] == 1500 and abs(P["cur"]["cr"] - 15 / 1500) < 1e-12


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_") and callable(f):
            f(); print("ok", k)
