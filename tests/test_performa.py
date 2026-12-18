"""Tes performa produk: analysis.product_performance (kelas ABC, label kuadran, Mati, peringatan) + ekspor Excel.

Jalankan dari root repo:  python3 tests/test_performa.py   (atau pytest). Tanpa database.
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import pandas as pd        # noqa: E402
import analysis            # noqa: E402

_n = [0]


def _o(day, item, bruto, hpp_unit, qty=1, batal=False, retur=False, product=None, ch="Shopee"):
    _n[0] += 1
    return dict(platform=ch, channel=ch, order_id=f"o{_n[0]}", created=pd.Timestamp(day), is_unpaid=False, is_batal=batal,
                is_retur=retur, product=product or f"Brand - {item or 'Listing X'}", qty=qty, bruto=float(bruto),
                hpp_item=item, hpp_unit=float(hpp_unit))


def _frame():
    rows = []
    # periode sekarang (pakai d_from/d_to 2026-04-01..2026-06-30), pembanding 2026-01-01..2026-03-31
    rows += [_o("2026-05-01", "BESAR", 600000, 200000)]                 # GPM 66,7% · omzet 60%
    rows += [_o("2026-05-02", "SEDANG", 250000, 200000)]                # GPM 20%   · kumulatif sebelum = 60% → A
    rows += [_o("2026-05-03", "KECIL", 100000, 20000)]                  # GPM 80%   · sebelum = 85% → B
    rows += [_o("2026-05-04", "MINI", 50000, 45000)]                    # GPM 10%   · sebelum = 95% → C
    rows += [_o("2026-05-05", "", 0, 0, product="Brand - listing lepas")]  # omzet 0 tidak dihitung
    rows += [_o("2026-03-01", "LAMA", 300000, 100000)]                  # cuma terjual periode lalu → Mati
    rows += [_o("2026-02-01", "BESAR", 2000000, 200000)]                # BESAR turun dari 2 jt → 600 rb
    rows += [_o("2026-06-01", "SEDANG", 0, 0, batal=True) for _ in range(6)]  # SEDANG batal tinggi
    rows += [_o("2026-07-15", "BESAR", 999999, 1)]                      # di luar periode
    rows += [_o("2026-05-10", "KECIL", 0, 0) for _ in range(30)]           # order normal → rata-rata batal brand 15%
    return pd.DataFrame(rows)


def test_classes_and_labels():
    P = analysis.product_performance(_frame(), None, "all", "2026-04-01", "2026-06-30")
    assert P["period"]["prev_from"] == "2026-01-01" and P["period"]["prev_to"] == "2026-03-31", P["period"]
    R = {r["item"]: r for r in P["rows"]}
    assert R["BESAR"]["cls"] == "A" and R["SEDANG"]["cls"] == "A" and R["KECIL"]["cls"] == "B" and R["MINI"]["cls"] == "C", R
    # median GPM dari 4 item terjual = (20 + 66,7) / 2 = 43,3
    assert abs(P["totals"]["median_gpm"] - 43.3) < 0.1, P["totals"]
    assert R["BESAR"]["label"] == "Bintang"
    assert R["SEDANG"]["label"] == "Penyumbang omzet"
    assert R["KECIL"]["label"] == "Bintang"  # B = laku
    assert R["MINI"]["label"] == "Evaluasi"
    assert R["LAMA"]["label"] == "Mati" and R["LAMA"]["cls"] is None and R["LAMA"]["prev_bruto"] == 300000
    assert R["BESAR"]["trend_pct"] == -70.0 and any("turun" in f for f in R["BESAR"]["flags"]), R["BESAR"]
    assert "batal tinggi" in R["SEDANG"]["flags"], R["SEDANG"]
    assert R["BESAR"]["bruto"] == 600000  # order Juli tidak ikut
    assert P["totals"]["bruto"] == 1000000


def test_unmapped_and_potensial():
    rows = [_o("2026-05-01", "UTAMA", 900000, 600000),   # GPM 33%
            _o("2026-05-02", "NICHE", 40000, 4000),       # GPM 90%, C
            _o("2026-05-03", "", 60000, 0, product="Brand - Listing tanpa HPP")]
    P = analysis.product_performance(pd.DataFrame(rows), None, "all", "2026-04-01", "2026-06-30")
    R = {r["item"]: r for r in P["rows"]}
    # tanpa HPP, kumulatif sebelum = 90% → kelas B, item baru → label cadangan "Laku & naik"
    assert R["Brand - Listing tanpa HPP"]["label"] == "Laku & naik" and not R["Brand - Listing tanpa HPP"]["mapped"], R["Brand - Listing tanpa HPP"]
    assert R["Brand - Listing tanpa HPP"]["gpm_pct"] is None
    assert R["NICHE"]["cls"] == "C" and R["NICHE"]["label"] == "Potensial", R["NICHE"]
    assert P["totals"]["unmapped_pct"] == 6.0


def test_default_period_and_channels():
    rows = [_o("2026-06-30", "X", 100000, 10000), _o("2026-06-01", "X", 50000, 5000, ch="TikTok")]
    P = analysis.product_performance(pd.DataFrame(rows))
    assert P["period"]["d_to"] == "2026-06-30" and P["period"]["d_from"] == "2026-04-01", P["period"]
    R = P["rows"][0]
    assert R["channels"] == {"Shopee": 100000.0, "TikTok": 50000.0}
    P2 = analysis.product_performance(pd.DataFrame(rows), None, "shopee")
    assert P2["rows"][0]["bruto"] == 100000


def test_empty_and_excel():
    assert analysis.product_performance(pd.DataFrame())["rows"] == []
    wb = analysis.export_performance_xlsx("tes", _frame(), "all", "2026-04-01", "2026-06-30")
    ws = wb["Performa produk"]
    assert ws["A5"].value == "BESAR" and ws["B5"].value == "A"
    assert wb["Ringkasan label"].max_row == 10
    assert wb["Label per bulan"]["A1"].value == "Item HPP / listing"


def test_fallback_labels():
    rows = [_o("2026-05-01", "", 500000, 0, product="P naik"), _o("2026-02-01", "", 100000, 0, product="P naik"),
            _o("2026-05-02", "", 400000, 0, product="P turun"), _o("2026-02-02", "", 900000, 0, product="P turun"),
            _o("2026-05-03", "", 20000, 0, product="P kecil turun"), _o("2026-02-03", "", 90000, 0, product="P kecil turun"),
            _o("2026-02-04", "", 50000, 0, product="P mati")]
    P = analysis.product_performance(pd.DataFrame(rows), None, "all", "2026-04-01", "2026-06-30")
    R = {r["item"]: r["label"] for r in P["rows"]}
    assert R == {"P naik": "Laku & naik", "P turun": "Laku tapi turun", "P kecil turun": "Kecil & turun", "P mati": "Mati"}, R
    assert P["counts"]["Laku & naik"]["n"] == 1


def test_monthly():
    rows = [_o("2026-03-10", "A", 100000, 10000), _o("2026-04-10", "A", 300000, 10000), _o("2026-05-10", "A", 100000, 10000),
            _o("2026-04-11", "B", 50000, 45000), _o("2026-05-02", "B", 400000, 360000),
            _o("2026-06-05", "A", 80000, 10000), _o("2026-05-03", "A", 999999, 1)]
    df = pd.DataFrame(rows)
    M = analysis.product_performance_monthly(df, None, "all", "2026-04-01", None)
    assert [m["month"] for m in M["months"]] == ["2026-04", "2026-05", "2026-06"], M["months"]
    jun = M["months"][-1]
    # Juni berjalan (data s.d. 5 Jun) → pembanding 1–5 Mei
    assert jun["partial"] and jun["prev_from"] == "2026-05-01" and jun["prev_to"] == "2026-05-05", jun
    R = {r["item"]: r for r in M["rows"]}
    assert R["A"]["cells"]["2026-04"]["trend_pct"] == 200.0
    assert R["A"]["cells"]["2026-06"]["trend_pct"] == round(100 * (80000 - 999999) / 999999, 1)
    assert R["B"]["cells"]["2026-06"]["label"] == "Mati"
    assert R["B"]["cells"]["2026-05"]["label"] == "Penyumbang omzet", R["B"]["cells"]["2026-05"]
    assert M["rows"][0]["item"] == "A"  # urut omzet bulan terakhir
    # bawaan: Januari tahun berjalan s.d. order terakhir (5 Jun 2026)
    MJ = analysis.product_performance_monthly(df)
    assert [m["month"] for m in MJ["months"]] == ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06"], MJ["months"]
    MJ2 = analysis.product_performance_monthly(pd.DataFrame([_o("2025-11-10", "A", 1, 0), _o("2026-02-10", "A", 1, 0)]))
    assert [m["month"] for m in MJ2["months"]] == ["2026-01", "2026-02"]


def test_month_detail():
    O = pd.DataFrame([
        _o("2026-05-02", "X", 300000, 40000, qty=3),     # 100rb/unit (normal)
        _o("2026-05-03", "X", 80000, 40000, qty=1),      # 80rb < 93% → promo
        _o("2026-05-04", "X", 0, 40000, qty=1),          # gratis
        _o("2026-05-05", "X", 120000, 40000, qty=1),     # 120rb: 1/6 unit = 16,7% ≥ 10% → harga normal tertinggi = 120rb
        _o("2026-05-06", "X", 50000, 40000, qty=1, ch="TikTok"),
    ])
    oid = O["order_id"].tolist()
    # order 1 cair neto 80% → potongan 20%; order lain Shopee belum cair → rata-rata Shopee bulan itu (20%)
    I = pd.DataFrame([dict(order_id=oid[0], is_retur=False, neto=240000.0, harga_produk=300000.0)])
    ads = {"channels": ["SA"], "attribution": {"SA": "shopee"}, "months": {"2026-05": {"SA": 50000}}}
    D = analysis.product_month_detail(O, I, ads, "shopee", "X", True)
    m = D["items"][0]["months"]["2026-05"]
    # normal = 120rb → promo = < 111.600: 100rb×3 + 80rb ikut promo
    assert m["harga_normal"] == 120000 and m["unit_normal"] == 1, m
    assert m["unit_promo"] == 4 and m["harga_promo"] == 95000 and m["unit_gratis"] == 1 and m["unit"] == 6, m
    assert m["bruto"] == 500000 and abs(m["mp"] - 100000) < 1, m
    assert m["hpp"] == 240000 and abs(m["laba_kotor"] - 160000) < 1
    assert abs(m["iklan"] - 50000) < 1 and abs(m["laba_iklan"] - 110000) < 1, m   # ACR Shopee = 50rb / 500rb bruto Shopee
    assert D["items"][0]["moving"] is None or D["items"][0]["moving"].endswith("MOVING")
    wb = analysis.export_performance_xlsx("tes", O, "all", None, None, I=I, ads=ads)
    assert "Dasar per produk" in wb.sheetnames


if __name__ == "__main__":
    for k, f in list(globals().items()):
        if k.startswith("test_") and callable(f):
            f(); print("ok", k)
