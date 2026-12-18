"""Agregasi akrual: semua angka diakui di BULAN ORDER DIBUAT, biaya dicocokkan ke order-nya."""
import os
import glob
import re
import numpy as np
import pandas as pd
import parsers
import db
import hpp as hppmod
import ads as adsmod
from parsers import SHOPEE, TIKTOK, TOKOPEDIA

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.abspath(os.path.expanduser(os.environ.get("SA_DATA_DIR") or os.path.join(ROOT, "data")))

# baris potongan per platform (key, label) — nilai di income bertanda negatif
FEE_LINES = {
    SHOPEE: [
        ("biaya_admin", "Biaya Administrasi"),
        ("biaya_proses", "Biaya Proses Pesanan"),
        ("biaya_xtra", "Biaya Gratis Ongkir XTRA"),
        ("biaya_layanan", "Biaya Layanan (SPayLater/Transaksi)"),
        ("komisi_ams", "Biaya Komisi AMS (Afiliasi)"),
        ("promosi_lain", "Biaya Promosi lain (AMS fee/Kampanye)"),
        ("biaya_lainnya", "Biaya Lainnya (Premi/FBS/Pre-Order)"),
        ("pph22", "PPh 22"),
    ],
    TIKTOK: [
        ("komisi_platform", "Komisi platform"),
        ("komisi_dinamis", "Komisi dinamis"),
        ("biaya_proses", "Biaya pemrosesan pesanan"),
        ("afiliasi", "Komisi afiliasi (+mitra & iklan toko)"),
        ("ongkir_net", "Ongkir ditanggung penjual (net)"),
        ("pph22", "PPh Pasal 22"),
        ("biaya_lainnya", "Biaya lainnya (payment/program/ads)"),
    ],
}
# baris non-biaya yang juga mengurangi/menambah dana (Shopee)
OTHER_LINES = {
    SHOPEE: [("ongkir_net", "Ongkir (net: dibayar pembeli − ke kurir + subsidi)"),
             ("voucher_penjual", "Voucher/Cashback ditanggung Penjual")],
    TIKTOK: [],
}


# ---------------------------------------------------------------- loading

def list_toko():
    return db.list_toko()


def toko_dir(toko):
    """Folder arsip file export mentah (<DATA>/<toko>/). Data yang dihitung dibaca dari database."""
    return db.archive_dir(toko)


def load_toko(toko):
    """→ (O, I, A, files, raw) dari database — bentuk persis sama seperti saat masih membaca file."""
    O, I, A, U, files = db.load_frames(toko)
    for m in files:
        if m["kind"] in ("shopee_orders", "tiktok_orders") and len(O):
            top = O[O["file"] == m["file"]]["product"].str.split(r"\s[-–]\s", n=1).str[0].str.strip()
            m["hint"] = top.value_counts().index[0] if len(top) else ""
    if len(U):
        U = U.sort_values("file_mtime").drop_duplicates("line_key", keep="last").reset_index(drop=True)
    # petunjuk toko untuk file tanpa nama toko/produk: cocokkan nomor order ke file pesanan di toko ini
    if len(O):
        brand_of = O.drop_duplicates("order_id").set_index("order_id")["product"].str.split(r"\s[-–]\s", n=1).str[0].str.strip()
        for m in files:
            if m.get("hint"):
                continue
            src = None
            if m["kind"] in ("shopee_income", "tiktok_income") and len(I):
                src = I[I["file"] == m["file"]]["order_id"]
            elif m["kind"] == "tiktok_unsettled" and len(U):
                uu = U[U["file"] == m["file"]]
                top = uu["product"].str.split(r"\s[-–]\s", n=1).str[0].str.strip() if "product" in uu else pd.Series(dtype=str)
                top = top[top != ""]
                if len(top):
                    m["hint"] = top.value_counts().index[0]
                    continue
                src = uu["order_id"]
            if src is None or not len(src):
                continue
            ids = set(src)
            hit = brand_of[brand_of.index.isin(ids)]
            n = int(hit.index.nunique())
            if n:
                m["hint"] = f"{hit.value_counts().index[0]} (via {n:,} order cocok)".replace(",", ".")
                m["match"] = n
            else:
                m["hint"] = "⚠ 0 order cocok dengan file pesanan di toko ini"
                m["match"] = 0
            if m.get("seller"):
                m["hint"] = f"{m['seller']} · " + m["hint"]
    raw = dict(orders=O.copy() if len(O) else O, income=I.copy() if len(I) else I, adj=A.copy() if len(A) else A, unsettled=U)
    # dedup: baris sama di beberapa export → ambil dari file terbaru (status paling mutakhir)
    if len(O):
        O = O.sort_values("file_mtime").drop_duplicates("line_key", keep="last").reset_index(drop=True)
        O["month"] = _ym(O["created"])
    if len(I):
        I = I.sort_values("file_mtime").drop_duplicates("line_key", keep="last").reset_index(drop=True)
    # aturan Farras 2026-10-08: dana dikembalikan penuh = retur → keluar dari bruto walau status non-batal
    retur_ids = full_refund_ids(I)
    if len(I):
        I["is_retur"] = I["order_id"].isin(retur_ids)
    if len(O):
        O["is_retur"] = O["order_id"].isin(retur_ids) & ~O["is_batal"]
        O = hppmod.apply(O, toko)
    if len(A):
        A = A.drop_duplicates(["id", "type", "settled", "amount"]).reset_index(drop=True)
    return O, I, A, files, raw


def full_refund_ids(I):
    """Order yang refund-nya ≥ 99% harga produk (dana dikembalikan penuh)."""
    if not len(I):
        return set()
    g = I.groupby("order_id").agg(h=("harga_produk", "sum"), r=("refund", "sum"))
    return set(g[(g["h"] > 0) & (g["r"] <= -0.99 * g["h"])].index)


def _ym(s, unit="M"):
    """= s.dt.strftime("%Y-%m") (unit "M") / "%Y-%m-%d" (unit "D"), NaT → NaN — tapi yang diformat hanya nilai uniknya
    (jutaan baris → puluhan/ratusan string), jauh lebih cepat."""
    fmt = "%Y-%m" if unit == "M" else "%Y-%m-%d"
    if not len(s) or str(s.dtype) != "datetime64[ns]":
        return s.dt.strftime(fmt)
    codes, uniq = pd.factorize(s.values.astype(f"datetime64[{unit}]"))
    lab = pd.DatetimeIndex(uniq).strftime(fmt).to_numpy(dtype=object)
    out = np.full(len(codes), np.nan, dtype=object)
    ok = codes >= 0
    out[ok] = lab[codes[ok]]
    return pd.Series(out, index=s.index, name=s.name)


def _group_min_str(keys, s):
    """= s.groupby(keys).transform("min") untuk kolom teks (mis. "YYYY-MM"), lewat kode angka berurutan supaya tidak jatuh
    ke jalur Python per kelompok (ratusan ribu pelanggan → puluhan detik)."""
    codes, uniq = pd.factorize(s, sort=True)
    big = len(uniq)
    m = pd.Series(np.where(codes < 0, big, codes), index=s.index).groupby(keys.values).transform("min").to_numpy()
    out = np.full(len(m), np.nan, dtype=object)
    ok = m < big
    out[ok] = np.asarray(uniq, dtype=object)[m[ok]]
    return pd.Series(out, index=s.index, name=s.name)


def _cols(df, cols):
    """Hanya kolom yang dipakai (kolom yang tidak ada dilewati) → filter/salin baris jauh lebih ringan."""
    return df[[c for c in cols if c in df.columns]] if len(df.columns) else df


def filter_dates(O, I, d_from=None, d_to=None):
    """Batasi ke order yang dibuat dalam rentang tanggal (inklusif). Income ikut order-nya; income tanpa order ikut tanggal order di income."""
    if not d_from and not d_to:
        return O, I
    lo = pd.Timestamp(d_from) if d_from else None
    hi = (pd.Timestamp(d_to) + pd.Timedelta(days=1)) if d_to else None
    def inrange(ts):
        m = pd.Series(True, index=ts.index)
        if lo is not None:
            m &= ts >= lo
        if hi is not None:
            m &= ts < hi
        return m
    if len(O):
        O = O[inrange(O["created"])].reset_index(drop=True)
    if len(I):
        if len(O):
            known = set(O["order_id"])
            allO = I["order_id"].isin(known)
            I = I[allO | (~I["order_id"].isin(known) & inrange(I["created"]))]
            # order yang ada di file pesanan tapi di luar rentang: buang (sudah tidak ada di O)
        else:
            I = I[inrange(I["created"])]
        I = I.reset_index(drop=True)
    return O, I


def month_fraction(month, d_from=None, d_to=None):
    """Porsi hari bulan tsb yang masuk rentang tanggal (buat prorata iklan)."""
    import calendar, datetime as dt
    y, m = int(month[:4]), int(month[5:7])
    nd = calendar.monthrange(y, m)[1]
    a, b = dt.date(y, m, 1), dt.date(y, m, nd)
    if d_from:
        a = max(a, dt.date.fromisoformat(d_from))
    if d_to:
        b = min(b, dt.date.fromisoformat(d_to))
    return max(0, (b - a).days + 1) / nd


# ---------------------------------------------------------------- agregasi

def _month_range(months, m_from, m_to):
    ms = sorted(m for m in months if m and m != "NaT")
    if m_from:
        ms = [m for m in ms if m >= m_from]
    if m_to:
        ms = [m for m in ms if m <= m_to]
    return ms


def _channel_filter(df, platform):
    if not len(df) or platform in (None, "", "all"):
        return df
    if platform == "shopee":
        return df[df["platform"] == SHOPEE]
    if platform == "tiktok":
        return df[(df["platform"] == TIKTOK) & (df["channel"] == TIKTOK)]
    if platform == "tokopedia":
        return df[df["channel"] == TOKOPEDIA]
    if platform == "tiktok_all":
        return df[df["platform"] == TIKTOK]
    return df


_MONTHLY_O = ["platform", "channel", "order_id", "month", "is_unpaid", "is_batal", "is_retur", "bruto", "qty", "hpp_unit", "harga_awal"]
_MONTHLY_I = list(dict.fromkeys(["platform", "channel", "order_id", "created", "is_retur", "neto", "harga_produk", "refund"]
                                + [k for v in FEE_LINES.values() for k, _ in v] + [k for v in OTHER_LINES.values() for k, _ in v]))


def monthly(O, I, platform="all", m_from=None, m_to=None, U=None, ads=None, d_from=None, d_to=None):
    """Tabel per bulan + ringkasan. Semua bulan = bulan order dibuat. U = estimasi resmi TikTok (opsional)."""
    O = _cols(O, _MONTHLY_O)
    I = _cols(I, _MONTHLY_I)
    O = _channel_filter(O, platform)
    I = _channel_filter(I, platform)
    if not len(O) and not len(I):
        return dict(months=[], rows=[], fee_lines=[], other_lines=[], totals={}, coverage=[])

    # bulan income: ikut bulan order (dari file pesanan); kalau order tidak ada di file pesanan, pakai tanggal di income
    if len(I):
        I = I.copy()
        if len(O):
            om = O.drop_duplicates("order_id").set_index("order_id")["month"]
            I["month"] = I["order_id"].map(om)
        else:
            I["month"] = None
        I["month"] = I["month"].fillna(_ym(I["created"]))
        I["matched"] = I["order_id"].isin(set(O["order_id"])) if len(O) else False

    months = set()
    if len(O):
        months |= set(O["month"].dropna())
    if len(I):
        months |= set(I["month"].dropna())
    months = _month_range(months, m_from, m_to)

    plats = set(O["platform"]) if len(O) else set(I["platform"])
    fee_lines = []
    other_lines = []
    for p in (SHOPEE, TIKTOK):
        if p in plats:
            fee_lines += [(k, l) for k, l in FEE_LINES[p] if (k, l) not in fee_lines]
            other_lines += [(k, l) for k, l in OTHER_LINES[p] if (k, l) not in other_lines]

    # rasio neto/bruto-settle per (platform, bulan) → dasar taksiran order yang belum cair
    # (tanpa order yang dananya dikembalikan penuh: harga produknya masih tercantum di laporan tapi neto & biaya 0,
    #  kalau ikut dihitung rasio dan % potongan jadi terlalu rendah — temuan Farras 2026-11-02, TikTok 9,5% vs hitung manual 12,5%)
    ratio_pm, ratio_p = {}, {}
    if len(I):
        I_ok = I[~I["is_retur"]] if "is_retur" in I else I
        g = I_ok.groupby(["platform", "month"]).agg(n=("neto", "sum"), h=("harga_produk", "sum"), c=("order_id", "nunique"))
        for (pl, mo), x in g.iterrows():
            if x["h"] > 0 and x["c"] >= 30:
                ratio_pm[(pl, mo)] = x["n"] / x["h"]
        gp = I_ok.groupby("platform").agg(n=("neto", "sum"), h=("harga_produk", "sum"))
        for pl, x in gp.iterrows():
            if x["h"] > 0:
                ratio_p[pl] = x["n"] / x["h"]
    U_est = {}
    if U is not None and len(U):
        U_est = U.groupby("order_id")["est_neto"].sum().to_dict()

    # pecah per bulan sekali jalan (dulu: satu filter penuh per bulan)
    o_by = {k: g for k, g in O.groupby("month", sort=False)} if len(O) else {}
    i_by = {k: g for k, g in I.groupby("month", sort=False)} if len(I) else {}
    rows = []
    for m in months:
        o = o_by.get(m, O.iloc[:0])
        i = i_by.get(m, I.iloc[:0])
        r = dict(month=m)
        if len(o):
            live = o[~o["is_unpaid"]]
            sold = live[(~live["is_batal"]) & (~live["is_retur"])]
            canc = live[live["is_batal"]]
            ret = live[live["is_retur"]]
            r["retur_order"] = int(ret["order_id"].nunique())
            r["retur_nilai"] = float(ret["bruto"].sum())
            r["pesanan_masuk"] = int(live["order_id"].nunique())
            r["pesanan_batal"] = int(canc["order_id"].nunique())
            r["nilai_batal"] = float(canc["bruto"].sum())
            r["nilai_masuk"] = float(live["bruto"].sum())            # ≈ angka dashboard (belum dipotong batal)
            r["pesanan_terjual"] = int(sold["order_id"].nunique())
            r["qty_terjual"] = float(sold["qty"].sum())
            r["bruto"] = float(sold["bruto"].sum())
            if "hpp_unit" in sold:
                r["hpp"] = float((sold["qty"] * sold["hpp_unit"]).sum())
                r["qty_hpp"] = float(sold[sold["hpp_unit"] > 0]["qty"].sum())
            else:
                r["hpp"] = 0.0; r["qty_hpp"] = 0.0
            r["belum_bayar"] = int(o[o["is_unpaid"]]["order_id"].nunique())
            r["harga_awal"] = float(sold["harga_awal"].sum())
            sold_ids = set(sold["order_id"])
        else:
            for k in ("pesanan_masuk", "pesanan_batal", "nilai_batal", "nilai_masuk", "pesanan_terjual",
                      "qty_terjual", "bruto", "belum_bayar", "harga_awal", "retur_order", "retur_nilai", "hpp", "qty_hpp"):
                r[k] = 0
            sold_ids = set()
        if len(i):
            r["refund"] = float(i[~i["is_retur"]]["refund"].sum())
            r["refund_retur"] = float(i[i["is_retur"]]["refund"].sum())
            for k, _ in fee_lines:
                r[k] = float(i[k].sum()) if k in i else 0.0
            for k, _ in other_lines:
                r[k] = float(i[k].sum()) if k in i else 0.0
            r["total_potongan"] = float(sum(r[k] for k, _ in fee_lines))
            r["neto"] = float(i["neto"].sum())
            ok = i[~i["is_retur"]] if "is_retur" in i else i      # basis %: hanya order yang dananya tidak dikembalikan penuh
            r["bruto_income"] = float(ok["harga_produk"].sum())
            r["bruto_refund"] = float(i["harga_produk"].sum() - r["bruto_income"])
            r["order_settled"] = int(ok["order_id"].nunique())
            r["order_refund"] = int(i["order_id"].nunique() - r["order_settled"])
            settled_ids = set(i["order_id"])
        else:
            r["refund"] = 0.0
            r["refund_retur"] = 0.0
            for k, _ in fee_lines + other_lines:
                r[k] = 0.0
            r["total_potongan"] = r["neto"] = r["bruto_income"] = r["bruto_refund"] = 0.0
            r["order_settled"] = r["order_refund"] = 0
            settled_ids = set()
        # cakupan: order terjual yang belum muncul di laporan penghasilan
        if len(o):
            sold = o[(~o["is_unpaid"]) & (~o["is_batal"]) & (~o["is_retur"])]
            uns = sold[~sold["order_id"].isin(settled_ids)]
            r["belum_settle_order"] = int(uns["order_id"].nunique())
            r["belum_settle_bruto"] = float(uns["bruto"].sum())
            r["settle_pct"] = round(100.0 * (1 - r["belum_settle_bruto"] / r["bruto"]), 1) if r["bruto"] else 0.0
            # taksiran dana akan cair
            est, est_resmi, basis = 0.0, 0, set()
            for pl, grp in uns.groupby("platform"):
                per_order = grp.groupby("order_id")["bruto"].sum()
                for oid, b in per_order.items():
                    if oid in U_est:
                        est += U_est[oid]; est_resmi += 1
                    else:
                        rt = ratio_pm.get((pl, m))
                        if rt is None:
                            rt = ratio_p.get(pl)
                            basis.add(f"{pl}: rasio semua bulan")
                        else:
                            basis.add(f"{pl}: rasio {m}")
                        est += b * (rt if rt is not None else 0.0)
                        if rt is None:
                            basis.add(f"{pl}: belum ada laporan penghasilan → 0")
            r["est_neto"] = float(est)
            r["est_resmi_order"] = int(est_resmi)
            r["est_basis"] = "; ".join(sorted(basis))
        else:
            r["belum_settle_order"] = 0
            r["belum_settle_bruto"] = 0.0
            r["settle_pct"] = 0.0
            r["est_neto"] = 0.0
            r["est_resmi_order"] = 0
            r["est_basis"] = ""
        r["neto_proyeksi"] = r["neto"] + r["est_neto"]
        r["gross_profit"] = r["bruto"] - r["hpp"]
        r["gpm_pct"] = round(100.0 * r["gross_profit"] / r["bruto"], 1) if r["bruto"] else 0.0
        r["laba_mp"] = r["neto_proyeksi"] - r["hpp"]           # setelah potongan marketplace, sebelum iklan & opex
        r["laba_mp_pct"] = round(100.0 * r["laba_mp"] / r["bruto"], 1) if r["bruto"] else 0.0
        r["hpp_cover_pct"] = round(100.0 * r["qty_hpp"] / r["qty_terjual"], 1) if r["qty_terjual"] else 0.0
        if ads:
            r["iklan"], r["iklan_detail"] = adsmod.spend_for(ads, m, platform)
            if (d_from or d_to) and ads.get("prorate"):   # opsional: rentang tanggal parsial → iklan diprorata per hari
                fr = month_fraction(m, d_from, d_to)
                r["iklan"] *= fr
                r["iklan_detail"] = {k: v * fr for k, v in r["iklan_detail"].items()}
                r["iklan_prorata"] = round(fr * 100)
        else:
            r["iklan"], r["iklan_detail"] = 0.0, {}
        r["acr_pct"] = round(100.0 * r["iklan"] / r["bruto"], 1) if r["bruto"] else 0.0
        r["laba_iklan"] = r["laba_mp"] - r["iklan"]
        r["laba_iklan_pct"] = round(100.0 * r["laba_iklan"] / r["bruto"], 1) if r["bruto"] else 0.0
        r["batal_pct"] = round(100.0 * r["pesanan_batal"] / r["pesanan_masuk"], 1) if r["pesanan_masuk"] else 0.0
        r["potongan_pct"] = round(100.0 * -r["total_potongan"] / r["bruto_income"], 1) if r["bruto_income"] else 0.0
        r["neto_pct"] = round(100.0 * r["neto"] / r["bruto_income"], 1) if r["bruto_income"] else 0.0
        rows.append(r)

    totals = {}
    if rows:
        for k in rows[0]:
            if k == "month":
                continue
            if k.endswith("_pct") or k in ("est_basis", "iklan_detail"):
                continue
            totals[k] = sum(r[k] for r in rows)
        totals["iklan_detail"] = {}
        for r in rows:
            for c, v in r.get("iklan_detail", {}).items():
                totals["iklan_detail"][c] = totals["iklan_detail"].get(c, 0.0) + v
        totals["batal_pct"] = round(100.0 * totals["pesanan_batal"] / totals["pesanan_masuk"], 1) if totals["pesanan_masuk"] else 0
        totals["potongan_pct"] = round(100.0 * -totals["total_potongan"] / totals["bruto_income"], 1) if totals["bruto_income"] else 0
        totals["neto_pct"] = round(100.0 * totals["neto"] / totals["bruto_income"], 1) if totals["bruto_income"] else 0
        totals["settle_pct"] = round(100.0 * (1 - totals["belum_settle_bruto"] / totals["bruto"]), 1) if totals["bruto"] else 0
        totals["gpm_pct"] = round(100.0 * totals["gross_profit"] / totals["bruto"], 1) if totals["bruto"] else 0
        totals["laba_mp_pct"] = round(100.0 * totals["laba_mp"] / totals["bruto"], 1) if totals["bruto"] else 0
        totals["hpp_cover_pct"] = round(100.0 * totals["qty_hpp"] / totals["qty_terjual"], 1) if totals["qty_terjual"] else 0
        totals["acr_pct"] = round(100.0 * totals["iklan"] / totals["bruto"], 1) if totals["bruto"] else 0
        totals["laba_iklan_pct"] = round(100.0 * totals["laba_iklan"] / totals["bruto"], 1) if totals["bruto"] else 0
    totals["ratio_pm"] = {f"{k[0]} {k[1]}": round(v * 100, 1) for k, v in ratio_pm.items()}
    totals["ratio_p"] = {k: round(v * 100, 1) for k, v in ratio_p.items()}
    return dict(months=months, rows=rows, fee_lines=fee_lines, other_lines=other_lines, totals=totals)


def unsettled_by_status(O, I, platform="all", m_from=None, m_to=None, U=None):
    """Order terjual yang belum ada di laporan penghasilan, dipecah per status + taksiran dana."""
    O = _cols(O, ["platform", "channel", "order_id", "status", "is_unpaid", "is_batal", "is_retur", "month", "bruto", "created"])
    I = _cols(I, ["platform", "channel", "order_id", "created", "is_retur", "neto", "harga_produk"])
    O = _channel_filter(O, platform)
    I = _channel_filter(I, platform)
    if not len(O):
        return []
    O = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])]
    O = _filter_months(O, "month", m_from, m_to)
    settled = set(I["order_id"]) if len(I) else set()
    uns = O[~O["order_id"].isin(settled)]
    if not len(uns):
        return []
    ratio_p, ratio_pm = {}, {}
    if len(I):
        I = I.copy()
        om = O.drop_duplicates("order_id").set_index("order_id")["month"]
        I["month"] = I["order_id"].map(om).fillna(_ym(I["created"]))
        if "is_retur" in I:
            I = I[~I["is_retur"]]      # rasio neto/bruto tanpa order refund penuh (neto 0, harga produk masih tercantum)
        gp = I.groupby("platform").agg(n=("neto", "sum"), h=("harga_produk", "sum"))
        ratio_p = {pl: (x["n"] / x["h"] if x["h"] > 0 else 0.0) for pl, x in gp.iterrows()}
        g = I.groupby(["platform", "month"]).agg(n=("neto", "sum"), h=("harga_produk", "sum"), c=("order_id", "nunique"))
        ratio_pm = {k: x["n"] / x["h"] for k, x in g.iterrows() if x["h"] > 0 and x["c"] >= 30}
    U_est = U.groupby("order_id")["est_neto"].sum().to_dict() if (U is not None and len(U)) else {}
    per = uns.groupby(["platform", "status", "order_id"]).agg(bruto=("bruto", "sum"), created=("created", "min"), month=("month", "first")).reset_index()
    per["est"] = [U_est.get(oid, b * ratio_pm.get((pl, mo), ratio_p.get(pl, 0.0))) for pl, oid, b, mo in zip(per["platform"], per["order_id"], per["bruto"], per["month"])]
    per["risk"] = per["status"].str.lower().str.contains("pembatalan|pengembalian|retur|return|belum")
    g = per.groupby(["platform", "status"]).agg(order=("order_id", "nunique"), bruto=("bruto", "sum"), est=("est", "sum"),
                                                 tertua=("created", "min"), risk=("risk", "first")).reset_index()
    g["tertua"] = g["tertua"].dt.strftime("%Y-%m-%d")
    return g.sort_values("bruto", ascending=False).to_dict("records")


def _filter_months(df, col, m_from, m_to):
    if m_from:
        df = df[df[col] >= m_from]
    if m_to:
        df = df[df[col] <= m_to]
    return df


def breakdowns(O, I, platform="all", m_from=None, m_to=None, top=40):
    O = _cols(O, ["platform", "channel", "order_id", "created", "month", "status", "is_unpaid", "is_batal", "is_retur", "product",
                  "variation", "qty", "bruto", "hpp_unit", "hpp_item", "cancel_reason", "payment"])
    O = _channel_filter(O, platform)
    if not len(O):
        return dict(products=[], status=[], cancel_reasons=[], payment=[], daily=[], channels=[])
    O = O[~O["is_unpaid"]]
    if m_from:
        O = O[O["month"] >= m_from]
    if m_to:
        O = O[O["month"] <= m_to]
    O = O.assign(status=O["status"].where(~O["is_retur"], "Retur penuh (dana dikembalikan, keluar dari bruto)"))
    sold = O[(~O["is_batal"]) & (~O["is_retur"])]
    canc = O[O["is_batal"]]

    # produk
    g = O.groupby("product")
    hpp_series = (sold["qty"] * sold["hpp_unit"]).groupby(sold["product"]).sum() if "hpp_unit" in sold else None
    prod = pd.DataFrame({
        "qty": sold.groupby("product")["qty"].sum(),
        "bruto": sold.groupby("product")["bruto"].sum(),
        "hpp": hpp_series,
        "hpp_item": sold.groupby("product")["hpp_item"].first() if "hpp_item" in sold else None,
        "order": sold.groupby("product")["order_id"].nunique(),
        "order_masuk": g["order_id"].nunique(),
        "nilai_batal": canc.groupby("product")["bruto"].sum(),
    }).fillna(0)
    prod["batal_pct"] = (100 * (prod["order_masuk"] - prod["order"]) / prod["order_masuk"]).round(1)
    prod["hpp"] = prod["hpp"].fillna(0)
    prod["gross_profit"] = prod["bruto"] - prod["hpp"]
    prod["gpm_pct"] = (100 * prod["gross_profit"] / prod["bruto"].replace(0, pd.NA)).fillna(0).round(1)
    prod["avg"] = (prod["bruto"] / prod["qty"].replace(0, pd.NA)).fillna(0).round(0)
    prod = prod.sort_values("bruto", ascending=False)
    tot = dict(n=int(len(prod)), order=float(prod["order"].sum()), qty=float(prod["qty"].sum()), bruto=float(prod["bruto"].sum()),
               hpp=float(prod["hpp"].sum()), gross_profit=float(prod["gross_profit"].sum()), order_masuk=float(prod["order_masuk"].sum()),
               nilai_batal=float(prod["nilai_batal"].sum()))
    tot["avg"] = round(tot["bruto"] / tot["qty"]) if tot["qty"] else 0
    tot["gpm_pct"] = round(100 * tot["gross_profit"] / tot["bruto"], 1) if tot["bruto"] else 0
    tot["batal_pct"] = round(100 * (tot["order_masuk"] - tot["order"]) / tot["order_masuk"], 1) if tot["order_masuk"] else 0
    tot["qty_hpp"] = float(sold[sold["hpp_unit"] > 0]["qty"].sum()) if "hpp_unit" in sold else 0.0
    if top:
        prod = prod.head(top)
    prod = prod.reset_index()
    products = prod.to_dict("records")
    # varian (warna/ukuran) per listing
    gv = O.groupby(["product", "variation"])
    sv = sold.groupby(["product", "variation"])
    cv = canc.groupby(["product", "variation"])
    var = pd.DataFrame({
        "qty": sv["qty"].sum(), "bruto": sv["bruto"].sum(), "order": sv["order_id"].nunique(),
        "hpp": (sold["qty"] * sold["hpp_unit"]).groupby([sold["product"], sold["variation"]]).sum() if "hpp_unit" in sold else None,
        "order_masuk": gv["order_id"].nunique(), "nilai_batal": cv["bruto"].sum(),
    }).fillna(0).reset_index()
    var["variation"] = var["variation"].replace("", "(tanpa varian)")
    var["gross_profit"] = var["bruto"] - var["hpp"]
    var["gpm_pct"] = (100 * var["gross_profit"] / var["bruto"].replace(0, pd.NA)).fillna(0).round(1)
    var["batal_pct"] = (100 * (var["order_masuk"] - var["order"]) / var["order_masuk"].replace(0, pd.NA)).fillna(0).round(1)
    var["avg"] = (var["bruto"] / var["qty"].replace(0, pd.NA)).fillna(0).round(0)
    var = var.sort_values(["product", "bruto"], ascending=[True, False])
    variants = {}
    for rec in var.to_dict("records"):
        variants.setdefault(rec["product"], []).append(rec)

    # status
    st = O.groupby("status").agg(order=("order_id", "nunique"), nilai=("bruto", "sum")).sort_values("order", ascending=False).reset_index()
    # alasan batal
    cr = canc[canc["cancel_reason"].ne("")].groupby("cancel_reason").agg(order=("order_id", "nunique"), nilai=("bruto", "sum")).sort_values("order", ascending=False).head(15).reset_index()
    # metode bayar: batal rate
    pm = O.groupby("payment").agg(masuk=("order_id", "nunique")).join(canc.groupby("payment").agg(batal=("order_id", "nunique"))).fillna(0)
    pm["batal_pct"] = (100 * pm["batal"] / pm["masuk"]).round(1)
    pm = pm.sort_values("masuk", ascending=False).head(12).reset_index()
    # harian
    d = sold.groupby(_ym(sold["created"], "D")).agg(bruto=("bruto", "sum"), order=("order_id", "nunique")).reset_index().rename(columns={"created": "date"})
    # channel split
    ch = O.groupby("channel").agg(masuk=("order_id", "nunique")).join(sold.groupby("channel").agg(terjual=("order_id", "nunique"), bruto=("bruto", "sum"))).fillna(0).reset_index()
    return dict(products=products, products_total=tot, variants=variants, status=st.to_dict("records"), cancel_reasons=cr.to_dict("records"),
                payment=pm.to_dict("records"), daily=d.to_dict("records"), channels=ch.to_dict("records"))


def adjustments(A, m_from=None, m_to=None):
    if not len(A):
        return []
    A = A.copy()
    A["month"] = _ym(A["settled"])
    if m_from:
        A = A[A["month"] >= m_from]
    if m_to:
        A = A[A["month"] <= m_to]
    g = A.groupby(["month", "type"]).agg(jumlah=("amount", "sum"), n=("id", "count")).reset_index()
    return g.sort_values(["month", "type"]).to_dict("records")


def reconcile(O, I):
    """Cek silang: bruto per order dari file pesanan vs 'harga produk' di laporan penghasilan."""
    if not len(O) or not len(I):
        return dict(matched=0, exact=0, mismatch=[])
    O = _cols(O, ["order_id", "is_unpaid", "is_batal", "is_retur", "bruto"])
    I = _cols(I, ["order_id", "harga_produk"])
    sold = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])]
    ob = sold.groupby("order_id")["bruto"].sum()
    ib = I.groupby("order_id")["harga_produk"].sum()
    j = ob.to_frame("orders").join(ib.to_frame("income"), how="inner")
    j["diff"] = j["orders"] - j["income"]
    mm = j[j["diff"].abs() >= 1].sort_values("diff", key=abs, ascending=False).head(20).reset_index()
    return dict(matched=int(len(j)), exact=int((j["diff"].abs() < 1).sum()), mismatch=mm.to_dict("records"))


# ---------------------------------------------------------------- export excel

def export_produk_xlsx(toko, O, I, platform="all", m_from=None, m_to=None):
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = "Produk"
    plat_label = {"all": "Gabungan", "shopee": "Shopee", "tiktok": "TikTok Shop", "tokopedia": "Tokopedia", "tiktok_all": "TikTok + Tokopedia"}.get(platform, platform)
    ws["A1"] = f"PRODUK — BRUTO TERJUAL, HPP, GROSS PROFIT & BATAL — {toko.upper()}"; ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = f"Platform: {plat_label} · Periode (bulan order): {m_from or 'awal'} s.d. {m_to or 'akhir'} · order non-batal non-retur · HPP dari master toko"
    ws.append([])
    hdr = ["Produk (listing)", "Item HPP", "Order terjual", "Qty", "Bruto", "Rata-rata/pcs", "HPP", "Gross profit", "GPM %", "Order masuk", "% batal", "Nilai batal"]
    ws.append(hdr)
    for c in ws[4]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="EFE9FF")
    P = breakdowns(O, I, platform, m_from, m_to, top=None)["products"]
    for p in P:
        ws.append([p["product"], p.get("hpp_item") or "(belum dipetakan)", p["order"], p["qty"], p["bruto"], p["avg"], p["hpp"], p["gross_profit"],
                   (p["gpm_pct"] / 100.0) if p.get("hpp_item") else None, p["order_masuk"], p["batal_pct"] / 100.0, p["nilai_batal"]])
    n = ws.max_row
    ws.append(["TOTAL", "", f"=SUM(C5:C{n})", f"=SUM(D5:D{n})", f"=SUM(E5:E{n})", f"=IFERROR(E{n+1}/D{n+1},0)", f"=SUM(G5:G{n})", f"=SUM(H5:H{n})",
               f"=IFERROR(H{n+1}/E{n+1},0)", f"=SUM(J5:J{n})", f"=IFERROR(1-C{n+1}/J{n+1},0)", f"=SUM(L5:L{n})"])
    for c in ws[n + 1]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="FFF1EA")
    ws.column_dimensions["A"].width = 70; ws.column_dimensions["B"].width = 28
    for col, w in zip("CDEFGHIJKL", [13, 9, 15, 13, 14, 15, 9, 12, 9, 14]):
        ws.column_dimensions[col].width = w
    for r in range(5, n + 2):
        for col in "CDEFGHJL":
            ws[f"{col}{r}"].number_format = "#,##0"
        for col in "IK":
            ws[f"{col}{r}"].number_format = "0.0%"
    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:L{n}"
    # sheet varian
    B = breakdowns(O, I, platform, m_from, m_to, top=None)
    wv = wb.create_sheet("Per varian")
    wv.append(["Produk (listing)", "Varian", "Order terjual", "Qty", "Bruto", "Rata-rata/pcs", "HPP", "Gross profit", "GPM %", "Order masuk", "% batal", "Nilai batal"])
    for c in wv[1]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="EFE9FF")
    for p in B["products"]:
        for v in B["variants"].get(p["product"], []):
            wv.append([p["product"], v["variation"], v["order"], v["qty"], v["bruto"], v["avg"], v["hpp"], v["gross_profit"],
                       (v["gpm_pct"] / 100.0) if p.get("hpp_item") else None, v["order_masuk"], v["batal_pct"] / 100.0, v["nilai_batal"]])
    wv.column_dimensions["A"].width = 70; wv.column_dimensions["B"].width = 26
    for col, w in zip("CDEFGHIJKL", [13, 9, 15, 13, 14, 15, 9, 12, 9, 14]):
        wv.column_dimensions[col].width = w
    for r in range(2, wv.max_row + 1):
        for col in "CDEFGHJL":
            wv[f"{col}{r}"].number_format = "#,##0"
        for col in "IK":
            wv[f"{col}{r}"].number_format = "0.0%"
    wv.freeze_panes = "A2"; wv.auto_filter.ref = f"A1:L{wv.max_row}"
    return wb

def export_xlsx(toko, O, I, m_from=None, m_to=None, U=None, ads=None, d_from=None, d_to=None):
    import openpyxl
    from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    thin = Side(style="thin", color="DDDDDD")
    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="EFE9FF")
    tot_fill = PatternFill("solid", fgColor="FFF1EA")
    sections = [("Gabungan", "all"), ("Shopee", "shopee"), ("TikTok", "tiktok"), ("Tokopedia", "tokopedia")]
    for title, plat in sections:
        res = monthly(O, I, plat, m_from, m_to, U, ads, d_from, d_to)
        if not res["rows"]:
            continue
        ws = wb.create_sheet(title)
        months = res["months"]
        ws["A1"] = f"LAPORAN PENJUALAN {toko.upper()} — {title.upper()} — BASIS AKRUAL"
        ws["A1"].font = Font(bold=True, size=13)
        ws["A2"] = "Semua angka diakui di bulan order dibuat · biaya dicocokkan ke order-nya · pesanan batal & belum bayar tidak diakui · Rupiah" + (f" · rentang tanggal order {d_from or 'awal'} s.d. {d_to or 'akhir'} (iklan diprorata per hari)" if (d_from or d_to) else "")
        hdr = ["No", "Keterangan"] + months + ["TOTAL"]
        ws.append([]); ws.append(hdr)
        for c in ws[4]:
            c.font = bold; c.fill = head_fill
        lines = [
            ("1", "Pesanan masuk (jumlah order, incl. batal)", "pesanan_masuk"),
            ("2", "Nilai pesanan masuk (≈ angka dashboard)", "nilai_masuk"),
            ("3", "Pembatalan (jumlah order)", "pesanan_batal"),
            ("4", "Pembatalan (nilai)", "nilai_batal"),
            ("4b", "Retur penuh — dana dikembalikan, keluar dari bruto (jumlah order)", "retur_order"),
            ("4c", "Retur penuh (nilai)", "retur_nilai"),
            ("5", "Pesanan terjual (non-batal, non-retur)", "pesanan_terjual"),
            ("6", "PENJUALAN — Peredaran Bruto", "bruto"),
            ("", "Potongan Marketplace:", None),
        ]
        rows = res["rows"]; T = res["totals"]
        def put(no, label, key, neg=False, is_total=False):
            vals = [(-r[key] if neg else r[key]) if key else "" for r in rows]
            tot = ((-T[key] if neg else T[key]) if key else "")
            ws.append([no, label] + vals + [tot])
            if is_total or no in ("6", "8", "9") or label.startswith("PEN"):
                for c in ws[ws.max_row]:
                    c.font = bold
                    c.fill = tot_fill
        for no, label, key in lines:
            put(no, label, key)
        for n, (k, label) in enumerate(res["fee_lines"]):
            put(f"7{chr(97+n)}", "   " + label, k, neg=True)
        put("7", "TOTAL Potongan Marketplace", "total_potongan", neg=True, is_total=True)
        put("8", "Refund ke Pembeli (parsial, order yang tetap diakui)", "refund", neg=True)
        for k, label in res["other_lines"]:
            put("", "   " + label + " (+ tambah / − kurang)", k)
        put("9", "PENGHASILAN NETO (dana diterima)", "neto", is_total=True)
        ws.append([])
        put("", "Order terjual belum muncul di laporan penghasilan (jumlah)", "belum_settle_order")
        put("", "Order terjual belum muncul di laporan penghasilan (nilai bruto)", "belum_settle_bruto")
        put("", "TAKSIRAN dana akan cair dari order belum settle (rasio neto/bruto order yang sudah cair; TikTok: estimasi resmi bila ada)", "est_neto")
        put("10", "NETO PROYEKSI (dana diterima + taksiran)", "neto_proyeksi", is_total=True)
        ws.append([])
        ws.append(["", "HPP & LABA (HPP dari master per toko; hanya qty yang punya HPP)"])
        put("11", "HPP produk terjual", "hpp")
        put("12", "GROSS PROFIT (bruto − HPP)", "gross_profit", is_total=True)
        put("", "GPM % (gross profit / bruto)", "gpm_pct")
        put("13", "LABA SETELAH MARKETPLACE (neto proyeksi − HPP; sebelum iklan & opex)", "laba_mp", is_total=True)
        put("", "Cakupan HPP (% qty terjual yang punya HPP)", "hpp_cover_pct")
        ws.append([])
        ws.append(["", "IKLAN (input manual; atribusi channel ke platform sesuai tab Iklan)"])
        chans = sorted({c for r in rows for c in r.get("iklan_detail", {})})
        for n, c in enumerate(chans):
            ws.append([f"14{chr(97+n)}", "   " + c] + [r["iklan_detail"].get(c, 0) for r in rows] + [T["iklan_detail"].get(c, 0)])
        put("14", "TOTAL BIAYA IKLAN", "iklan", is_total=True)
        put("", "ACR % (iklan / bruto)", "acr_pct")
        put("15", "LABA SETELAH IKLAN (laba setelah marketplace − iklan; sebelum opex)", "laba_iklan", is_total=True)
        put("", "Laba setelah iklan % dari bruto", "laba_iklan_pct")
        ws.append([])
        ws.append(["CATATAN:"])
        ws.append(["1. Bruto = nilai produk setelah diskon penjual (Shopee: Subtotal Pesanan; TikTok: subtotal sebelum diskon − diskon penjual), hanya order non-batal, per bulan order."])
        ws.append(["1b. Order yang dananya dikembalikan penuh (refund ≥ 99% harga produk) diperlakukan sebagai retur: dikeluarkan dari bruto walau status pesanan bukan batal (aturan 2026-10-08)."])
        ws.append(["2. Potongan & refund diambil dari laporan penghasilan dan dipasangkan ke order-nya, lalu diakui di bulan order (bukan bulan dana cair)."])
        ws.append(["3. Neto untuk bulan yang belum 100% settle masih parsial — lihat baris 'belum muncul di laporan penghasilan'."])
        ws.column_dimensions["B"].width = 58
        for col in range(3, 3 + len(months) + 1):
            L = openpyxl.utils.get_column_letter(col)
            ws.column_dimensions[L].width = 16
            for r in range(5, ws.max_row + 1):
                ws[f"{L}{r}"].number_format = "#,##0"
                ws[f"{L}{r}"].alignment = Alignment(horizontal="right")
    return wb


# ---------------------------------------------------------------- pelanggan berulang (repeat purchase) per platform

CHANNEL_LABEL = {SHOPEE: "Shopee", TIKTOK: "TikTok Shop", TOKOPEDIA: "Tokopedia"}
ORDER_BUCKETS = [("1", 1, 1), ("2", 2, 2), ("3", 3, 3), ("4–5", 4, 5), ("6+", 6, 10**9)]
GAP_BUCKETS = [("≤ 7 hari", 0, 7), ("8–30 hari", 8, 30), ("31–60 hari", 31, 60), ("61–90 hari", 61, 90),
               ("91–180 hari", 91, 180), ("> 180 hari", 181, 10**9)]


def _buyer_orders(O):
    """Satu baris per ORDER terjual (non-batal, non-retur, sudah bayar) beserta identitas pembeli."""
    sold = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])]
    if not len(sold):
        return pd.DataFrame(columns=["channel", "order_id", "buyer_key", "buyer", "created", "month", "bruto", "qty", "product"])
    if "buyer_key" not in sold:
        sold = sold.assign(buyer_key="", buyer="")
    sold = sold.assign(buyer_key=sold["buyer_key"].fillna("").astype(str), buyer=sold["buyer"].fillna("").astype(str))
    od = sold.groupby(["channel", "order_id"], sort=False).agg(
        buyer_key=("buyer_key", "first"), buyer=("buyer", "first"), created=("created", "min"), month=("month", "first"),
        bruto=("bruto", "sum"), qty=("qty", "sum"), product=("product", "first")).reset_index()
    return od


def _repeat_stats(x, lo):
    """Ringkasan satu kelompok order (sudah ada kolom seq, n_total, first_month, gap_days). lo = bulan awal periode."""
    if not len(x):
        return None
    per = x.groupby("ckey").agg(n=("order_id", "nunique"), n_total=("n_total", "first"), bruto=("bruto", "sum"),
                                first_month=("first_month", "first"))
    cust = int(len(per))
    orders = int(per["n"].sum())
    bruto = float(per["bruto"].sum())
    rep = per[per["n_total"] >= 2]
    ret_orders = x[x["seq"] > 1]
    gaps = ret_orders["gap_days"].dropna()
    new = per[per["first_month"] >= lo] if lo else per
    return dict(
        customers=cust, orders=orders, bruto=bruto,
        new_customers=int(len(new)), returning_customers=cust - int(len(new)),
        repeat_customers=int(len(rep)), repeat_pct=round(100 * len(rep) / cust, 1) if cust else 0.0,
        repeat_orders=int(len(ret_orders)), repeat_orders_pct=round(100 * len(ret_orders) / orders, 1) if orders else 0.0,
        repeat_bruto=float(ret_orders["bruto"].sum()), repeat_bruto_pct=round(100 * ret_orders["bruto"].sum() / bruto, 1) if bruto else 0.0,
        orders_per_customer=round(orders / cust, 2) if cust else 0.0,
        bruto_per_customer=round(bruto / cust) if cust else 0.0,
        aov=round(bruto / orders) if orders else 0.0,
        gap_median=float(gaps.median()) if len(gaps) else None,
        gap_avg=round(float(gaps.mean()), 1) if len(gaps) else None,
    )


HABIT_CATS = [("new", "Produk baru"), ("variant", "Warna/varian baru, produk sama"), ("same", "Item sama persis")]
SEQ_BUCKETS = [("ke-2", 2, 2), ("ke-3", 3, 3), ("ke-4–5", 4, 5), ("ke-6+", 6, 10**9)]
LAUNCH_QUIET_MONTHS = 3     # produk dianggap baru bila tidak ada penjualan di 1–3 bulan sebelumnya
LAUNCH_MIN_ORDERS = 3       # minimal order di bulan rilis supaya tidak menghitung produk sporadis
LAUNCH_WINDOW = 3           # pembeli dihitung di bulan rilis + 2 bulan berikutnya


def _norm_key(s):
    return s.fillna("").astype(str).str.strip().str.lower().str.replace(r"\s+", " ", regex=True)


_TITLE_SEP = re.compile(r"\s+[-–—|]\s+")


def product_names(titles):
    """Nama produk ringkas dari judul listing marketplace (Series) → Series nama.

    Judul dipecah pada ' - ', ' – ', ' | '. Segmen pertama yang pendek (≤ 3 kata) dan dipakai ≥ 15% judul (≥ 2 judul)
    dianggap prefix brand (mis. "Eltahj", "KARMEN") dan dibuang; nama produk = segmen berikutnya ("Eltahj – Runa Sport
    Hijab Basic - Kerudung …" → "Runa Sport Hijab Basic"). Jadi listing yang judulnya diganti/diuji A-B tetap satu produk
    selama segmen namanya sama. Boleh lebih dari satu brand di satu toko.
    """
    t = titles.fillna("").astype(str).str.strip()
    uniq = pd.Series(t.unique())
    segs = {v: [p.strip() for p in _TITLE_SEP.split(v) if p.strip()] or [v] for v in uniq}
    firsts = pd.Series([segs[v][0].lower() for v in uniq if len(segs[v]) > 1])
    vc = firsts.value_counts()
    brands = {b for b, n in vc.items() if n >= 2 and n >= 0.15 * len(uniq) and len(b.split()) <= 3}
    name = {}
    for v in uniq:
        l = segs[v]
        if len(l) > 1 and l[0].lower() in brands:
            l = l[1:]
        name[v] = l[0]
    return t.map(name)


def _habit_group(x, key):
    """Ringkasan kategori (new/variant/same) untuk satu kelompok order ulang."""
    n = int(len(x))
    out = dict(orders=n, bruto=float(x["bruto"].sum()))
    for cat, _ in HABIT_CATS:
        b = x[x["cat"] == cat]
        out[cat] = int(len(b))
        out[cat + "_pct"] = round(100 * len(b) / n, 1) if n else 0.0
        out[cat + "_bruto"] = float(b["bruto"].sum())
    out.update(key)
    return out


def repeat_habits(O, od, sel, top=20):
    """Kebiasaan order ulang: tiap order ke-2 dst dibandingkan dengan SEMUA item yang pernah dibeli pelanggan itu sebelumnya.

    Kategori per order diambil yang paling "baru": produk baru (ada item yang produknya belum pernah dibeli) >
    warna/varian baru (produk sudah pernah, variannya belum) > item sama persis (semua item pernah dibeli persis).
    Produk = nama listing di marketplace, varian = teks variasi (warna/ukuran) apa adanya; listing yang diganti nama akan
    terbaca sebagai produk baru. Riwayat dihitung dari semua data; laporan dibatasi order ulang yang ada di `sel` (periode).
    Mengembalikan juga `by_ckey` (kebiasaan per pelanggan sepanjang data) untuk daftar pelanggan teratas.
    """
    empty = dict(channels=[], totals=None, seq=[], products=[], new_products=[], pairs=[], has_variation=False, by_ckey={},
                 launches=dict(items=[], channels=[], totals=None))
    sold = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])]
    if not len(sold) or not len(od):
        return empty
    L = sold[["channel", "order_id", "product", "qty", "bruto"]].copy()
    L["variation"] = sold["variation"] if "variation" in sold else ""
    L["product"] = product_names(L["product"])
    L["variation"] = L["variation"].fillna("").astype(str).str.strip()
    L["pkey"] = _norm_key(L["product"])
    L["vkey"] = L["pkey"] + "|" + _norm_key(L["variation"])
    L = L.merge(od[["channel", "order_id", "ckey", "seq", "month", "n_total"]], on=["channel", "order_id"], how="inner")
    if not len(L):
        return empty
    empty["has_variation"] = bool((L["variation"] != "").any())
    labels = {k: v for k, v in zip(zip(L["channel"], L["pkey"]), L["product"])}
    L = L.sort_values(["ckey", "seq", "order_id"]).reset_index(drop=True)
    in_sel = set(zip(sel["channel"], sel["order_id"]))

    orders, lines, pairs = [], [], {}
    seen_p = seen_v = None
    cur = None          # (ckey, order_id)
    items = []          # item di order yang sedang dibaca

    def flush(order):
        nonlocal items
        if order is None:
            return
        if order["seq"] > 1:
            n = dict(new=0, variant=0, same=0)
            bruto = 0.0
            newp = set()
            for pkey, vkey, product, qty, b in items:
                cat = "new" if pkey not in seen_p else ("variant" if vkey not in seen_v else "same")
                n[cat] += 1
                bruto += b
                lines.append(dict(channel=order["channel"], ckey=order["ckey"], order_id=order["order_id"], pkey=pkey, cat=cat, qty=qty, bruto=b))
                if cat == "new":
                    newp.add(pkey)
            cat = "new" if n["new"] else ("variant" if n["variant"] else "same")
            orders.append(dict(order, cat=cat, n_new=n["new"], n_variant=n["variant"], n_same=n["same"], bruto=bruto))
            if newp and (order["channel"], order["order_id"]) in in_sel:
                for np_ in newp:
                    for op in seen_p:
                        pairs.setdefault((order["channel"], op, np_), set()).add(order["ckey"])
        for pkey, vkey, *_ in items:
            seen_p.add(pkey)
            seen_v.add(vkey)
        items = []

    # pelanggan dengan 1 order tidak punya order ulang → tidak perlu ditelusuri (hasilnya sama, jauh lebih cepat)
    M = L[L["n_total"] > 1]
    for ckey, channel, order_id, seq, month, pkey, vkey, product, qty, bruto in zip(
            M["ckey"].tolist(), M["channel"].tolist(), M["order_id"].tolist(), M["seq"].tolist(), M["month"].tolist(),
            M["pkey"].tolist(), M["vkey"].tolist(), M["product"].tolist(), M["qty"].tolist(), M["bruto"].tolist()):
        if cur is None or ckey != cur["ckey"]:
            flush(cur)
            seen_p, seen_v = set(), set()
            cur = dict(ckey=ckey, channel=channel, order_id=order_id, seq=int(seq), month=month)
        elif order_id != cur["order_id"]:
            flush(cur)
            cur = dict(ckey=ckey, channel=channel, order_id=order_id, seq=int(seq), month=month)
        items.append((pkey, vkey, product, float(qty or 0), float(bruto or 0)))
    flush(cur)
    if not orders:
        return empty

    OD = pd.DataFrame(orders)
    LN = pd.DataFrame(lines)
    # kebiasaan per pelanggan (sepanjang data) untuk daftar pelanggan teratas
    bc = OD[["ckey"]].assign(n_new=OD["cat"].eq("new").astype(int), n_variant=OD["cat"].eq("variant").astype(int),
                             n_same=OD["cat"].eq("same").astype(int)).groupby("ckey").sum()
    empty["by_ckey"] = {k: dict(new=int(a), variant=int(b), same=int(c))
                        for k, a, b, c in zip(bc.index, bc["n_new"].tolist(), bc["n_variant"].tolist(), bc["n_same"].tolist())}

    mask = [(c, o) in in_sel for c, o in zip(OD["channel"], OD["order_id"])]
    OD = OD[mask]
    if not len(OD):
        return empty
    LN = LN[[(c, o) in in_sel for c, o in zip(LN["channel"], LN["order_id"])]]

    channels = []
    for ch in [c for c in (SHOPEE, TIKTOK, TOKOPEDIA) if c in set(OD["channel"])]:
        channels.append(_habit_group(OD[OD["channel"] == ch], dict(channel=ch, label=CHANNEL_LABEL.get(ch, ch))))
    totals = _habit_group(OD, dict(channel="all", label="Gabungan"))
    seq = [_habit_group(OD[(OD["seq"] >= lo) & (OD["seq"] <= hi)], dict(bucket=label)) for label, lo, hi in SEQ_BUCKETS]
    seq = [s for s in seq if s["orders"]]

    def prod_table(df, cats):
        d = df[df["cat"].isin(cats)]
        if not len(d):
            return []
        g = d.groupby(["channel", "pkey"]).agg(lines=("cat", "size"), customers=("ckey", "nunique"), qty=("qty", "sum"), bruto=("bruto", "sum"),
                                               same=("cat", lambda s: int((s == "same").sum())), variant=("cat", lambda s: int((s == "variant").sum())))
        g = g.sort_values(["customers", "lines"], ascending=False).head(top)
        return [dict(channel=CHANNEL_LABEL.get(ch, ch), product=labels.get((ch, pk), pk), lines=int(r.lines), customers=int(r.customers),
                     qty=float(r.qty), bruto=float(r.bruto), same=int(r.same), variant=int(r.variant)) for (ch, pk), r in g.iterrows()]

    products = prod_table(LN, ["same", "variant"])
    new_products = prod_table(LN, ["new"])
    pr = sorted(pairs.items(), key=lambda kv: -len(kv[1]))[:top]
    pair_rows = [dict(channel=CHANNEL_LABEL.get(ch, ch), src=labels.get((ch, a), a), dst=labels.get((ch, b), b), customers=len(cs)) for (ch, a, b), cs in pr]
    empty.update(channels=channels, totals=totals, seq=seq, products=products, new_products=new_products, pairs=pair_rows,
                 launches=product_launches(sold, L, sel))
    return empty


def product_launches(sold, L, sel):
    """Produk baru diluncurkan & siapa pembelinya (orang baru vs pelanggan lama).

    Produk (nama dari `product_names`) dianggap BARU di bulan M bila ada penjualan di M, tidak ada penjualan di M-1..M-3,
    data channel itu sudah mencakup M-1, dan order di M ≥ LAUNCH_MIN_ORDERS (semua order terjual, termasuk tanpa identitas).
    Pembeli dihitung dari pelanggan teridentifikasi di bulan rilis + 2 bulan berikutnya (dibatasi periode): tiap pelanggan
    sekali, status = order pertamanya membeli produk itu → "baru" bila itu order pertamanya di toko (seq 1), selain itu "lama".
    Hanya rilis yang bulannya masuk periode terpilih yang ditampilkan.
    """
    out = dict(items=[], channels=[], totals=None)
    if not len(sold) or not len(sel):
        return out
    PM = pd.DataFrame(dict(channel=sold["channel"].values, pkey=_norm_key(product_names(sold["product"])).values,
                           month=sold["month"].values, order_id=sold["order_id"].values))
    PM = PM[PM["month"].notna() & (PM["month"].astype(str) != "") & (PM["month"].astype(str) != "NaT")]
    if not len(PM):
        return out
    PM["month"] = PM["month"].astype(str)
    ch_start = PM.groupby("channel")["month"].min().to_dict()
    cnt = PM.groupby(["channel", "pkey", "month"])["order_id"].nunique()
    sel_months = sorted(set(sel["month"].dropna().astype(str)))
    if not sel_months:
        return out
    lo, hi = sel_months[0], sel_months[-1]
    labels = {k: v for k, v in zip(zip(L["channel"], L["pkey"]), L["product"])}

    launches = []
    for (ch, pk), g in cnt.groupby(level=[0, 1]):
        months = {m: int(n) for (_, _, m), n in g.items()}
        start = pd.Period(ch_start[ch], "M")
        for m in sorted(months):
            P = pd.Period(m, "M")
            if P <= start or m < lo or m > hi or months[m] < LAUNCH_MIN_ORDERS:
                continue
            if any(str(P - k) in months for k in range(1, LAUNCH_QUIET_MONTHS + 1)):
                continue
            launches.append((ch, pk, m, [str(P + k) for k in range(LAUNCH_WINDOW) if str(P + k) <= hi]))
    if not launches:
        return out

    items = []
    by_prod = {k: g for k, g in L.groupby(["channel", "pkey"], sort=False)}
    for ch, pk, m, window in launches:
        x = by_prod.get((ch, pk), L.iloc[:0])
        x = x[x["month"].astype(str).isin(window)]
        if not len(x):
            items.append(dict(channel=ch, label=CHANNEL_LABEL.get(ch, ch), product=labels.get((ch, pk), pk), month=m,
                              buyers=0, new=0, old=0, new_pct=0.0, old_pct=0.0, orders=0, bruto=0.0))
            continue
        first = x.sort_values("seq").drop_duplicates("ckey")
        new = int((first["seq"] == 1).sum())
        buyers = int(len(first))
        items.append(dict(channel=ch, label=CHANNEL_LABEL.get(ch, ch), product=labels.get((ch, pk), pk), month=m, buyers=buyers,
                          new=new, old=buyers - new, new_pct=round(100 * new / buyers, 1) if buyers else 0.0,
                          old_pct=round(100 * (buyers - new) / buyers, 1) if buyers else 0.0,
                          orders=int(x["order_id"].nunique()), bruto=float(x["bruto"].sum())))
    items.sort(key=lambda r: (r["month"], -r["buyers"]))
    items.reverse()

    def agg(rows, key):
        b = sum(r["buyers"] for r in rows)
        n = sum(r["new"] for r in rows)
        return dict(key, launches=len(rows), buyers=b, new=n, old=b - n, new_pct=round(100 * n / b, 1) if b else 0.0,
                    old_pct=round(100 * (b - n) / b, 1) if b else 0.0, orders=sum(r["orders"] for r in rows), bruto=sum(r["bruto"] for r in rows))

    channels = [agg([r for r in items if r["channel"] == ch], dict(channel=ch, label=CHANNEL_LABEL.get(ch, ch)))
                for ch in (SHOPEE, TIKTOK, TOKOPEDIA) if any(r["channel"] == ch for r in items)]
    out.update(items=items, channels=channels, totals=agg(items, dict(channel="all", label="Gabungan")))
    return out


def repeat_customers(O, platform="all", m_from=None, m_to=None, top=None):
    """Analisa transaksi berulang per pelanggan & per platform.

    Basis = order TERJUAL (non-batal, non-retur, sudah bayar) dari file pesanan. Identitas pelanggan: Shopee = username pembeli;
    TikTok/Tokopedia = pola username + telepon yang disamarkan TikTok (jadi bisa sedikit meleset). Pelanggan tidak bisa
    dicocokkan lintas platform (username berbeda), karena itu semua angka per channel; "gabungan" = penjumlahan.
    Urutan order per pelanggan dihitung dari SEMUA data toko, baru dibatasi ke periode terpilih → "pelanggan baru" =
    order pertamanya memang jatuh di periode itu.
    """
    O = _cols(O, ["platform", "channel", "order_id", "created", "month", "is_unpaid", "is_batal", "is_retur", "buyer_key", "buyer",
                  "bruto", "qty", "product", "variation"])
    O = _channel_filter(O, platform)
    empty = dict(channels=[], monthly=[], months=[], dist=[], gap=[], cohorts=[], cohort_cols=0, top=[], totals=None,
                 no_id=0, no_id_bruto=0.0, has_buyer=False, habits=None)
    if not len(O):
        return empty
    od = _buyer_orders(O)
    if not len(od):
        return empty
    empty["has_buyer"] = bool((od["buyer_key"] != "").any())
    noid = od[od["buyer_key"] == ""]
    od = od[od["buyer_key"] != ""].copy()
    if m_from:
        noid = noid[noid["month"] >= m_from]
    if m_to:
        noid = noid[noid["month"] <= m_to]
    empty["no_id"] = int(len(noid))
    empty["no_id_bruto"] = float(noid["bruto"].sum())
    if not len(od):
        return empty

    od["ckey"] = od["channel"] + "|" + od["buyer_key"]
    od = od.sort_values(["created", "order_id"]).reset_index(drop=True)
    g = od.groupby("ckey", sort=False)
    od["seq"] = g.cumcount() + 1
    od["n_total"] = g["order_id"].transform("count")
    od["first_month"] = _group_min_str(od["ckey"], od["month"])
    od["first_created"] = g["created"].transform("min")
    od["last_created"] = g["created"].transform("max")
    od["gap_days"] = (od["created"] - g["created"].shift()).dt.days

    sel = od
    if m_from:
        sel = sel[sel["month"] >= m_from]
    if m_to:
        sel = sel[sel["month"] <= m_to]
    if not len(sel):
        return empty
    months = sorted(m for m in sel["month"].dropna().unique() if m and m != "NaT")

    # per channel + gabungan
    channels = []
    for ch in [c for c in (SHOPEE, TIKTOK, TOKOPEDIA) if c in set(sel["channel"])]:
        s = _repeat_stats(sel[sel["channel"] == ch], m_from or (months[0] if months else None))
        s.update(channel=ch, label=CHANNEL_LABEL.get(ch, ch))
        channels.append(s)
    totals = _repeat_stats(sel, m_from or (months[0] if months else None))
    totals.update(channel="all", label="Gabungan")

    # per bulan: pelanggan baru vs lama (per bulan tiap pelanggan hanya salah satu: bulan order pertamanya = baru)
    monthly = []
    sel_by = {k: g for k, g in sel.groupby("month", sort=False)}
    for m in months:
        x = sel_by.get(m, sel.iloc[:0])
        per = x.groupby("ckey").agg(first_month=("first_month", "first"), bruto=("bruto", "sum"), n=("order_id", "nunique"))
        new = per[per["first_month"] == m]
        old = per[per["first_month"] != m]
        rep = x[x["seq"] > 1]
        monthly.append(dict(month=m, customers=int(len(per)), new=int(len(new)), returning=int(len(old)),
                            returning_pct=round(100 * len(old) / len(per), 1) if len(per) else 0.0,
                            orders=int(x["order_id"].nunique()), repeat_orders=int(len(rep)),
                            repeat_orders_pct=round(100 * len(rep) / x["order_id"].nunique(), 1) if len(x) else 0.0,
                            bruto=float(x["bruto"].sum()), bruto_new=float(new["bruto"].sum()), bruto_returning=float(old["bruto"].sum())))

    # distribusi jumlah order per pelanggan (sepanjang data) untuk pelanggan yang aktif di periode
    per_all = sel.groupby("ckey").agg(n_total=("n_total", "first"), bruto=("bruto", "sum"))
    dist = []
    for label, lo, hi in ORDER_BUCKETS:
        b = per_all[(per_all["n_total"] >= lo) & (per_all["n_total"] <= hi)]
        dist.append(dict(bucket=label, customers=int(len(b)), customers_pct=round(100 * len(b) / len(per_all), 1) if len(per_all) else 0.0,
                         bruto=float(b["bruto"].sum()), bruto_pct=round(100 * b["bruto"].sum() / per_all["bruto"].sum(), 1) if per_all["bruto"].sum() else 0.0))

    # jarak order ulang (hari sejak order sebelumnya) untuk order ke-2 dst di periode
    rep = sel[(sel["seq"] > 1) & sel["gap_days"].notna()]
    gap = []
    for label, lo, hi in GAP_BUCKETS:
        b = rep[(rep["gap_days"] >= lo) & (rep["gap_days"] <= hi)]
        gap.append(dict(bucket=label, orders=int(len(b)), orders_pct=round(100 * len(b) / len(rep), 1) if len(rep) else 0.0,
                        bruto=float(b["bruto"].sum())))
    second = od[od["seq"] == 2]["gap_days"].dropna()        # khusus jarak order ke-1 → ke-2 (sepanjang data)
    gap_second = dict(n=int(len(second)), median=float(second.median()) if len(second) else None,
                      p25=float(second.quantile(.25)) if len(second) else None, p75=float(second.quantile(.75)) if len(second) else None)

    # retensi kohort: kohort = bulan order pertama; kolom k = % pelanggan kohort yang order lagi k bulan kemudian
    cohorts = []
    cohort_cols = 0
    if months:
        act = od[["ckey", "month", "first_month"]].drop_duplicates(["ckey", "month"])
        act = act[act["month"].notna() & act["first_month"].notna()]
        try:
            def _mi(s):      # "YYYY-MM" → nomor bulan absolut
                s = s.astype(str)
                return s.str.slice(0, 4).astype(int) * 12 + s.str.slice(5, 7).astype(int)
            act = act.assign(k=(_mi(act["month"]) - _mi(act["first_month"])).astype(int))
        except Exception:
            act = act.assign(k=0)
        sizes = act.groupby("first_month")["ckey"].nunique()
        nk = act.groupby(["first_month", "k"])["ckey"].nunique()
        last = pd.Period(months[-1], "M")
        for cm in months:
            size = int(sizes.get(cm, 0))
            if not size:
                continue
            kmax = min(11, (last - pd.Period(cm, "M")).n)
            cohort_cols = max(cohort_cols, kmax + 1)
            row = dict(cohort=cm, size=size, pct=[])
            for k in range(kmax + 1):
                n = int(nk.get((cm, k), 0))
                row["pct"].append(round(100 * n / size, 1))
            cohorts.append(row)

    # kebiasaan order ulang: produk baru / warna-varian baru / item sama persis
    H = repeat_habits(O, od, sel)
    by_ckey = H.pop("by_ckey", {})

    # pelanggan teratas (aktif di periode): urut jumlah order sepanjang data lalu bruto periode
    per_top = sel.groupby("ckey").agg(channel=("channel", "first"), buyer=("buyer", "first"), orders=("order_id", "nunique"),
                                      n_total=("n_total", "first"), qty=("qty", "sum"), bruto=("bruto", "sum"),
                                      first=("first_created", "first"), last=("last_created", "first"))
    per_top = per_top[per_top["n_total"] >= 2].sort_values(["n_total", "bruto"], ascending=[False, False])
    if top:
        per_top = per_top.head(top)
    top_rows = []
    if len(per_top):
        # produk paling sering per pelanggan: hitung (ckey, produk) sekali, ambil yang terbanyak
        pc = od[od["ckey"].isin(per_top.index)].groupby(["ckey", "product"]).size().reset_index(name="n")
        pc = pc.sort_values(["ckey", "n"], ascending=[True, False]).drop_duplicates("ckey")
        prods = pc.set_index("ckey")["product"]
        for key, r in per_top.iterrows():
            span = (r["last"] - r["first"]).days if pd.notna(r["last"]) and pd.notna(r["first"]) else None
            top_rows.append(dict(channel=CHANNEL_LABEL.get(r["channel"], r["channel"]), buyer=r["buyer"] or "(tanpa nama)",
                                 orders=int(r["orders"]), orders_total=int(r["n_total"]), qty=float(r["qty"]), bruto=float(r["bruto"]),
                                 first=str(r["first"])[:10], last=str(r["last"])[:10], span_days=span,
                                 gap_avg=round(span / (r["n_total"] - 1), 1) if span is not None and r["n_total"] > 1 else None,
                                 product=prods.get(key, ""), habit=by_ckey.get(key)))

    empty.update(channels=channels, totals=totals, monthly=monthly, months=months, dist=dist, gap=gap, gap_second=gap_second,
                 cohorts=cohorts, cohort_cols=cohort_cols, top=top_rows, habits=H)
    return empty


# ---------------------------------------------------------------- demografi wilayah pembeli (provinsi / kota / pulau)

REGIONS = [
    ("Jawa", ["DKI Jakarta", "Jawa Barat", "Banten", "Jawa Tengah", "DI Yogyakarta", "Jawa Timur"]),
    ("Sumatera", ["Aceh", "Sumatera Utara", "Sumatera Barat", "Riau", "Kepulauan Riau", "Jambi", "Sumatera Selatan",
                  "Kepulauan Bangka Belitung", "Bengkulu", "Lampung"]),
    ("Kalimantan", ["Kalimantan Barat", "Kalimantan Tengah", "Kalimantan Selatan", "Kalimantan Timur", "Kalimantan Utara"]),
    ("Sulawesi", ["Sulawesi Utara", "Gorontalo", "Sulawesi Tengah", "Sulawesi Barat", "Sulawesi Selatan", "Sulawesi Tenggara"]),
    ("Bali & Nusa Tenggara", ["Bali", "Nusa Tenggara Barat", "Nusa Tenggara Timur"]),
    ("Maluku & Papua", ["Maluku", "Maluku Utara", "Papua", "Papua Barat", "Papua Tengah", "Papua Pegunungan", "Papua Selatan", "Papua Barat Daya"]),
]
REGION_OF = {p: r for r, ps in REGIONS for p in ps}
REGION_OTHER = "Tidak dikenali"
JABODETABEK = {"Kota Bogor", "Kab. Bogor", "Kota Depok", "Kota Tangerang", "Kab. Tangerang", "Kota Tangerang Selatan", "Kota Bekasi", "Kab. Bekasi"}
AREA_LABELS = ["Jabodetabek", "Jawa di luar Jabodetabek", "Luar Jawa"]
GEO_TOP_PROV_CHART = 8      # provinsi yang digambar sendiri di grafik per bulan (sisanya "Lainnya")
GEO_TOP_PROV_PRODUCT = 10   # provinsi untuk tabel produk favorit
GEO_TOP_PRODUCT = 5         # produk per provinsi
GEO_MATRIX_PRODUCTS = 12    # produk di matriks produk × provinsi


def _area_of(province, city):
    if province == "DKI Jakarta" or city in JABODETABEK:
        return AREA_LABELS[0]
    if REGION_OF.get(province) == "Jawa":
        return AREA_LABELS[1]
    return AREA_LABELS[2]


def _geo_orders(O):
    """Satu baris per ORDER terjual (non-batal, non-retur, sudah bayar) beserta provinsi, kota, dan pembeli."""
    sold = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])]
    cols = ["channel", "order_id", "province", "city", "district", "buyer_key", "created", "month", "bruto", "qty", "product"]
    if not len(sold):
        return pd.DataFrame(columns=cols)
    for c in ("province", "city", "district", "buyer_key"):
        sold = sold.assign(**{c: sold[c].fillna("").astype(str) if c in sold else ""})
    # baris yang punya wilayah didahulukan supaya 'first' mengambil nilai yang terisi
    sold = sold.assign(_noprov=(sold["province"] == "")).sort_values("_noprov", kind="stable")
    od = sold.groupby(["channel", "order_id"], sort=False).agg(
        province=("province", "first"), city=("city", "first"), district=("district", "first"), buyer_key=("buyer_key", "first"), created=("created", "min"),
        month=("month", "first"), bruto=("bruto", "sum"), qty=("qty", "sum"), product=("product", "first")).reset_index()
    return od


_CITY_TYPE = re.compile(r"^(Kota|Kab\.) ")


def _merge_bare_cities(od):
    """Kota tanpa jenis ('Bogor', dari export TikTok lama) digabung ke 'Kota Bogor'/'Kab. Bogor' bila di provinsi itu hanya ada satu;
    kalau dua-duanya ada (kota & kabupaten) tetap dipisah dengan tanda '(?)' karena tidak bisa dipastikan."""
    if not len(od):
        return od
    typed = od[od["city"].str.match(_CITY_TYPE)]
    bare = od[(od["city"] != "") & ~od["city"].str.match(_CITY_TYPE)]
    if not len(bare):
        return od
    cand = typed.assign(base=typed["city"].str.replace(_CITY_TYPE, "", regex=True)).groupby(["province", "base"])["city"].agg(lambda s: sorted(set(s)))
    mp = {}
    for prov, name in bare[["province", "city"]].drop_duplicates().itertuples(index=False):
        c = cand.get((prov, name))
        mp[(prov, name)] = c[0] if c is not None and len(c) == 1 else name + " (?)"
    key = list(zip(od["province"], od["city"]))
    od = od.assign(city=[mp.get(k, k[1]) for k in key])
    return od


def _geo_group(df, by, total_orders, total_bruto, label_col=None):
    """Agregasi per wilayah → list dict terurut jumlah order."""
    if not len(df):
        return []
    # _oid / _ck = kode angka order & pelanggan (dibuat di geo_customers) → nunique jauh lebih cepat daripada teks; hasil sama
    oid = "_oid" if "_oid" in df else "order_id"
    g = df.groupby(by, sort=False)
    rows = g.agg(orders=(oid, "nunique"), bruto=("bruto", "sum"), qty=("qty", "sum"))
    ck = df["_ck"] if "_ck" in df else df["ckey"].where(df["ckey"] != "")
    rows["customers"] = ck.groupby([df[c] for c in by], sort=False).nunique().reindex(rows.index).fillna(0).astype(int)
    for ch, key in ((SHOPEE, "shopee"), (TIKTOK, "tiktok"), (TOKOPEDIA, "tokopedia")):
        rows[key] = df[df["channel"] == ch].groupby(by)[oid].nunique().reindex(rows.index).fillna(0).astype(int)
    # pelanggan yang beli ≥2× di periode & wilayah ini
    per = df[df["ckey"] != ""].groupby(by + (["_ck"] if "_ck" in df else ["ckey"]))[oid].nunique()
    rep = per[per >= 2].groupby(level=list(range(len(by)))).size() if len(per) else pd.Series(dtype=int)
    rows["repeat_customers"] = rep.reindex(rows.index).fillna(0).astype(int)
    rows = rows.sort_values(["orders", "bruto"], ascending=[False, False])
    out = []
    for idx, r in rows.iterrows():
        idx = idx if isinstance(idx, tuple) else (idx,)
        d = dict(zip(by, idx))
        o, b = int(r["orders"]), float(r["bruto"])
        d.update(orders=o, orders_pct=round(100 * o / total_orders, 1) if total_orders else 0.0,
                 bruto=b, bruto_pct=round(100 * b / total_bruto, 1) if total_bruto else 0.0,
                 qty=float(r["qty"]), customers=int(r["customers"]), aov=round(b / o) if o else 0.0,
                 shopee=int(r["shopee"]), tiktok=int(r["tiktok"]), tokopedia=int(r["tokopedia"]),
                 repeat_customers=int(r["repeat_customers"]),
                 repeat_pct=round(100 * float(r["repeat_customers"]) / float(r["customers"]), 1) if r["customers"] else 0.0)
        out.append(d)
    return out


GEO_TOP_DISTRICT = 100      # kecamatan teratas di tab (Excel memuat semua)


def geo_customers(O, platform="all", m_from=None, m_to=None, top_city=60, top_district=GEO_TOP_DISTRICT):
    """Demografi wilayah pembeli: sebaran order/bruto/pelanggan per pulau, kawasan, provinsi, kota; tren bulanan; produk favorit per provinsi.

    Basis = order TERJUAL (non-batal, non-retur, sudah bayar) dari file pesanan, dibatasi periode. Wilayah = alamat pengiriman
    (kolom Provinsi & Kota/Kabupaten di Order.all Shopee; Province & Regency and City di Semua Pesanan TikTok — export TikTok
    sebelum ±Nov 2025 tidak memuat kolom itu → order tanpa wilayah dilaporkan terpisah). Pelanggan = kunci pembeli per channel
    (tidak bisa dicocokkan lintas platform); provinsi/kota diambil dari order, jadi pelanggan yang pindah alamat dihitung di
    tiap wilayah yang pernah ia pakai.
    """
    O = _cols(O, ["platform", "channel", "order_id", "is_unpaid", "is_batal", "is_retur", "province", "city", "district", "buyer_key",
                  "created", "month", "bruto", "qty", "product"])
    O = _channel_filter(O, platform)
    empty = dict(totals=None, regions=[], areas=[], provinces=[], cities=[], districts=[], months=[], monthly=[], monthly_provinces=[],
                 products=[], matrix=None, has_geo=False, no_geo=0, no_geo_bruto=0.0)
    if not len(O):
        return empty
    od = _geo_orders(O)
    if m_from:
        od = od[od["month"] >= m_from]
    if m_to:
        od = od[od["month"] <= m_to]
    if not len(od):
        return empty
    empty["has_geo"] = bool((od["province"] != "").any())
    nogeo = od[od["province"] == ""]
    empty["no_geo"] = int(len(nogeo))
    empty["no_geo_bruto"] = float(nogeo["bruto"].sum())
    od = od[od["province"] != ""].copy()
    if not len(od):
        return empty
    od = _merge_bare_cities(od)
    od["ckey"] = (od["channel"] + "|" + od["buyer_key"]).where(od["buyer_key"] != "", "")
    od["_oid"] = pd.factorize(od["order_id"])[0]
    _c = pd.factorize(od["ckey"])[0].astype(float)
    od["_ck"] = np.where(od["ckey"].to_numpy() == "", np.nan, _c)
    od["region"] = od["province"].map(REGION_OF).fillna(REGION_OTHER)
    pc = list(zip(od["province"], od["city"]))
    amap = {k: _area_of(*k) for k in set(pc)}
    od["area"] = [amap[k] for k in pc]
    orders = int(od["order_id"].nunique())
    bruto = float(od["bruto"].sum())
    customers = int(od.loc[od["ckey"] != "", "ckey"].nunique())
    all_orders = orders + empty["no_geo"]
    totals = dict(orders=orders, bruto=bruto, qty=float(od["qty"].sum()), customers=customers, aov=round(bruto / orders) if orders else 0.0,
                  provinces=int(od["province"].nunique()), cities=int(od.loc[od["city"] != "", "city"].nunique()),
                  coverage_pct=round(100 * orders / all_orders, 1) if all_orders else 0.0)

    regions = _geo_group(od, ["region"], orders, bruto)
    order_r = {r: i for i, (r, _) in enumerate(REGIONS)}
    regions.sort(key=lambda r: order_r.get(r["region"], 99))
    areas = _geo_group(od, ["area"], orders, bruto)
    areas.sort(key=lambda r: AREA_LABELS.index(r["area"]) if r["area"] in AREA_LABELS else 99)
    provinces = _geo_group(od, ["province"], orders, bruto)
    for p in provinces:
        p["region"] = REGION_OF.get(p["province"], REGION_OTHER)
    with_city = od[od["city"] != ""]
    cities = _geo_group(with_city, ["province", "city"], orders, bruto)
    totals["cities_total"] = len(cities)
    cities = cities[:top_city] if top_city else cities
    # kecamatan: hanya order yang alamatnya memuat kecamatan (Shopee; TikTok menyamarkannya) → % dihitung terhadap order berkecamatan
    with_dist = od[od["district"] != ""]
    d_orders, d_bruto = int(with_dist["order_id"].nunique()), float(with_dist["bruto"].sum())
    districts = _geo_group(with_dist, ["province", "city", "district"], d_orders, d_bruto)
    totals.update(districts_total=len(districts), district_orders=d_orders, district_bruto=d_bruto,
                  district_coverage_pct=round(100 * d_orders / orders, 1) if orders else 0.0,
                  district_shopee_pct=round(100 * int(with_dist[with_dist["channel"] == SHOPEE]["order_id"].nunique())
                                            / max(1, int(od[od["channel"] == SHOPEE]["order_id"].nunique())), 1))
    districts = districts[:top_district] if top_district else districts

    # per bulan: order & bruto per provinsi teratas (+ Lainnya) → grafik komposisi
    months = sorted(m for m in od["month"].dropna().unique() if m and m != "NaT")
    top_prov = [p["province"] for p in provinces[:GEO_TOP_PROV_CHART]]
    od["prov_chart"] = od["province"].where(od["province"].isin(top_prov), "Lainnya")
    monthly = []
    od_by_month = {k: g for k, g in od.groupby("month", sort=False)}
    for m in months:
        x = od_by_month.get(m, od.iloc[:0])
        bo = x.groupby("prov_chart")["order_id"].nunique()
        bb = x.groupby("prov_chart")["bruto"].sum()
        monthly.append(dict(month=m, orders=int(x["order_id"].nunique()), bruto=float(x["bruto"].sum()),
                            customers=int(x.loc[x["ckey"] != "", "ckey"].nunique()), provinces=int(x["province"].nunique()),
                            by_orders={k: int(v) for k, v in bo.items()}, by_bruto={k: float(v) for k, v in bb.items()}))
    monthly_provinces = top_prov + (["Lainnya"] if (od["prov_chart"] == "Lainnya").any() else [])

    # produk favorit per provinsi: dari BARIS item (satu order bisa berisi beberapa produk), provinsi diambil dari order-nya;
    # nama produk dikelompokkan dari judul listing seperti tab Pelanggan berulang
    sold = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])][["channel", "order_id", "product", "bruto"]]
    L = sold.merge(od[["channel", "order_id", "province", "prov_chart"]], on=["channel", "order_id"], how="inner")
    L["pname"] = product_names(L["product"])
    products = []
    L_by_prov = {k: g for k, g in L.groupby("province", sort=False)}
    n_by_prov = od.groupby("province")["order_id"].nunique()
    for prov in [p["province"] for p in provinces[:GEO_TOP_PROV_PRODUCT]]:
        x = L_by_prov.get(prov, L.iloc[:0])
        n = int(n_by_prov.get(prov, 0))
        g = x.groupby("pname").agg(orders=("order_id", "nunique"), bruto=("bruto", "sum")).sort_values(["orders", "bruto"], ascending=[False, False])
        for name, r in g.head(GEO_TOP_PRODUCT).iterrows():
            products.append(dict(province=prov, product=name, orders=int(r["orders"]), bruto=float(r["bruto"]),
                                 pct=round(100 * float(r["orders"]) / n, 1) if n else 0.0))

    # matriks produk × provinsi: % order produk itu yang jatuh di tiap provinsi, dibanding sebaran semua order (baseline)
    matrix = None
    if len(top_prov):
        gp = L.groupby("pname")["order_id"].nunique().sort_values(ascending=False).head(GEO_MATRIX_PRODUCTS)
        base = {p: round(100 * int(n_by_prov.get(p, 0)) / orders, 1) for p in top_prov}
        base["Lainnya"] = round(100 - sum(base.values()), 1) if "Lainnya" in monthly_provinces else None
        rows = []
        Lt = L[L["pname"].isin(set(gp.index))]
        kk = Lt.groupby(["pname", "prov_chart"])["order_id"].nunique()
        for name, n in gp.items():
            share = {}
            for p in monthly_provinces:
                k = int(kk.get((name, p), 0))
                share[p] = round(100 * k / n, 1) if n else 0.0
            rows.append(dict(product=name, orders=int(n), share=share))
        matrix = dict(provinces=monthly_provinces, baseline={p: base.get(p) for p in monthly_provinces}, rows=rows)

    empty.update(totals=totals, regions=regions, areas=areas, provinces=provinces, cities=cities, districts=districts, months=months,
                 monthly=monthly, monthly_provinces=monthly_provinces, products=products, matrix=matrix)
    return empty


def export_geo_xlsx(toko, O, platform="all", m_from=None, m_to=None):
    """Excel demografi wilayah: pulau, kawasan, SEMUA provinsi & kota, per bulan, produk favorit per provinsi, matriks produk × provinsi."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    G = geo_customers(O, platform, m_from, m_to, top_city=0, top_district=0)
    wb = Workbook()
    bold = Font(bold=True)

    def sheet(title, header, rows, first=False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title[:31]
        ws.append(header)
        for c in ws[1]:
            c.font = bold
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        return ws

    K = ["orders", "orders_pct", "bruto", "bruto_pct", "qty", "customers", "aov", "shopee", "tiktok", "tokopedia", "repeat_customers", "repeat_pct"]
    H = ["Order", "% order", "Bruto", "% bruto", "Qty", "Pelanggan", "Rata-rata/order", "Order Shopee", "Order TikTok", "Order Tokopedia",
         "Pelanggan beli ≥2×", "% beli ≥2×"]
    T = G["totals"] or {}
    sheet("Ringkasan", ["Keterangan", "Nilai"],
          [["Order terjual dengan wilayah", T.get("orders")], ["Bruto", T.get("bruto")], ["Pelanggan", T.get("customers")],
           ["Provinsi", T.get("provinces")], ["Kota/kabupaten", T.get("cities")], ["Kecamatan", T.get("districts_total")],
           ["% order yang punya wilayah", T.get("coverage_pct")],
           ["Order yang punya kecamatan (Shopee saja; TikTok menyamarkan)", T.get("district_orders")], ["% order yang punya kecamatan", T.get("district_coverage_pct")],
           ["Order tanpa wilayah (export lama)", G["no_geo"]], ["Bruto tanpa wilayah", G["no_geo_bruto"]]], first=True)
    sheet("Pulau", ["Pulau"] + H, [[r["region"]] + [r.get(k) for k in K] for r in G["regions"]])
    sheet("Kawasan", ["Kawasan"] + H, [[r["area"]] + [r.get(k) for k in K] for r in G["areas"]])
    sheet("Provinsi", ["Provinsi", "Pulau"] + H, [[r["province"], r["region"]] + [r.get(k) for k in K] for r in G["provinces"]])
    sheet("Kota", ["Kota/Kabupaten", "Provinsi"] + H, [[r["city"], r["province"]] + [r.get(k) for k in K] for r in G["cities"]])
    sheet("Kecamatan", ["Kecamatan", "Kota/Kabupaten", "Provinsi"] + H, [[r["district"], r["city"], r["province"]] + [r.get(k) for k in K] for r in G["districts"]])
    MP = G["monthly_provinces"]
    sheet("Per bulan (order)", ["Bulan", "Order", "Bruto", "Pelanggan", "Provinsi aktif"] + MP,
          [[m["month"], m["orders"], m["bruto"], m["customers"], m["provinces"]] + [m["by_orders"].get(p, 0) for p in MP] for m in G["monthly"]])
    sheet("Per bulan (bruto)", ["Bulan"] + MP, [[m["month"]] + [m["by_bruto"].get(p, 0.0) for p in MP] for m in G["monthly"]])
    sheet("Produk per provinsi", ["Provinsi", "Produk", "Order", "% order provinsi", "Bruto"],
          [[p["province"], p["product"], p["orders"], p["pct"], p["bruto"]] for p in G["products"]])
    M = G["matrix"]
    if M:
        sheet("Produk x Provinsi (%)", ["Produk", "Order"] + M["provinces"],
              [["(semua order)", T.get("orders")] + [M["baseline"].get(p) for p in M["provinces"]]]
              + [[r["product"], r["orders"]] + [r["share"].get(p) for p in M["provinces"]] for r in M["rows"]])
    return wb


# ---------------------------------------------------------------- strategi harga

PRICE_STEP = 1000           # pembulatan harga satuan untuk "titik harga" (riwayat harga yang pernah dipakai)
PRICE_POINTS = 6            # titik harga per baris (urut qty)
PRICE_MIN_SETTLED = 0.3     # biaya marketplace per produk dipakai bila ≥ 30% bruto-nya sudah ada di laporan penghasilan


def _ads_pct_by_channel(Oall, ads, months):
    """% iklan dari bruto per channel (Shopee / TikTok / Tokopedia) di bulan-bulan periode.
    Atribusi 'shopee' → Shopee, 'tiktok' → TikTok + Tokopedia, 'all' → dibagi menurut bruto tiap channel di bulan itu."""
    out = {SHOPEE: None, TIKTOK: None, TOKOPEDIA: None}
    if not ads or not (ads.get("months") or {}) or not len(Oall):
        return out, {}
    b = Oall.groupby(["month", "channel"])["bruto"].sum()
    pool = {SHOPEE: 0.0, "tt": 0.0}
    brut = {SHOPEE: 0.0, "tt": 0.0}
    attr = ads.get("attribution") or {}
    for m in months:
        row = (ads.get("months") or {}).get(m) or {}
        bs = float(b.get((m, SHOPEE), 0.0))
        bt = float(b.get((m, TIKTOK), 0.0)) + float(b.get((m, TOKOPEDIA), 0.0))
        brut[SHOPEE] += bs
        brut["tt"] += bt
        for c in ads.get("channels", []):
            v = float(row.get(c, 0) or 0)
            a = attr.get(c, "all")
            if a == "shopee":
                pool[SHOPEE] += v
            elif a == "tiktok":
                pool["tt"] += v
            elif bs + bt > 0:
                pool[SHOPEE] += v * bs / (bs + bt)
                pool["tt"] += v * bt / (bs + bt)
    if brut[SHOPEE] > 0:
        out[SHOPEE] = round(100.0 * pool[SHOPEE] / brut[SHOPEE], 2)
    if brut["tt"] > 0:
        out[TIKTOK] = out[TOKOPEDIA] = round(100.0 * pool["tt"] / brut["tt"], 2)
    return out, {SHOPEE: pool[SHOPEE], "TikTok + Tokopedia": pool["tt"]}


def pricing(O, I, ads=None, platform="all", m_from=None, m_to=None):
    """Bahan strategi harga per (channel, listing, item HPP) di periode: harga jual & harga coret rata-rata per unit,
    HPP per unit, biaya marketplace % (1 − neto/harga produk order-nya, dibagi ke baris menurut bruto), % iklan per channel,
    titik harga yang pernah dipakai, dan riwayat per bulan. Hitungan laba/harga target dilakukan di browser supaya
    target margin & asumsi iklan bisa diubah tanpa menghitung ulang."""
    O = _cols(O, ["platform", "channel", "order_id", "created", "month", "is_unpaid", "is_batal", "is_retur", "product",
                  "qty", "bruto", "harga_awal", "hpp_item", "hpp_unit"])
    I = _cols(I, ["platform", "channel", "order_id", "is_retur", "neto", "harga_produk"])
    empty = dict(rows=[], channels={}, months=[], totals=None)
    if not len(O):
        return empty
    O = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"]) & (O["qty"] > 0)]
    # rasio neto/harga produk per order (order yang sudah cair & tidak dikembalikan penuh)
    ratio = pd.Series(dtype=float)
    if len(I):
        I_ok = I[~I["is_retur"]] if "is_retur" in I else I
        g = I_ok.groupby("order_id").agg(n=("neto", "sum"), h=("harga_produk", "sum"))
        g = g[g["h"] > 0]
        ratio = (g["n"] / g["h"]).clip(-1.0, 1.5)
    # cadangan: biaya marketplace % per channel dari seluruh data (periode yang belum punya laporan penghasilan)
    rt_all = O["order_id"].map(ratio)
    ok_all = rt_all.notna()
    mp_all = {}
    for ch, x in O[ok_all].assign(mp=O["bruto"] * (1 - rt_all)).groupby("channel"):
        if x["bruto"].sum() > 0:
            mp_all[ch] = round(100.0 * float(x["mp"].sum()) / float(x["bruto"].sum()), 2)
    O = _filter_months(O, "month", m_from, m_to)
    months = sorted(O["month"].dropna().unique())
    ads_pct, ads_pool = _ads_pct_by_channel(O, ads, months)
    O = _channel_filter(O, platform)
    if not len(O):
        return empty
    O = O.copy()
    for c in ("hpp_item", "product"):
        if c not in O:
            O[c] = ""
    if "hpp_unit" not in O:
        O["hpp_unit"] = 0.0
    if "harga_awal" not in O:
        O["harga_awal"] = 0.0
    O["hpp_item"] = O["hpp_item"].fillna("").astype(str)
    O["hpp_unit"] = O["hpp_unit"].fillna(0.0)

    O["rt"] = O["order_id"].map(ratio)
    st = O["rt"].notna()
    O["sb"] = O["bruto"].where(st, 0.0)                    # bruto yang sudah ada di laporan penghasilan
    O["mp"] = (O["bruto"] * (1 - O["rt"])).where(st, 0.0)  # biaya marketplace (potongan + ongkir/voucher penjual), Rp
    O["hq"] = O["qty"].where(O["hpp_unit"] > 0, 0.0)
    O["ht"] = O["qty"] * O["hpp_unit"]
    O["ha"] = O["harga_awal"].where(O["harga_awal"] > 0, 0.0)
    O["hb"] = O["bruto"].where(O["harga_awal"] > 0, 0.0)  # bruto pasangan harga coret (untuk % diskon)
    O["unit"] = O["bruto"] / O["qty"]

    ch_stats = {}
    for ch, x in O.groupby("channel"):
        sb = float(x["sb"].sum())
        ch_stats[ch] = dict(bruto=float(x["bruto"].sum()), settled_bruto=sb,
                            mp_pct=round(100.0 * float(x["mp"].sum()) / sb, 2) if sb > 0 else mp_all.get(ch),
                            mp_src="periode" if sb > 0 else ("semua data" if ch in mp_all else None),
                            ads_pct=ads_pct.get(ch))

    keys = ["channel", "product", "hpp_item"]
    agg = O.groupby(keys, sort=False).agg(qty=("qty", "sum"), bruto=("bruto", "sum"), order=("order_id", "nunique"),
                                         sb=("sb", "sum"), mp=("mp", "sum"), hq=("hq", "sum"), ht=("ht", "sum"),
                                         ha=("ha", "sum"), hb=("hb", "sum"), pmed=("unit", "median"), first=("created", "min"), last=("created", "max")).reset_index()
    # rentang harga tanpa baris gratis/bonus (harga satuan 0) dan pencilan: persentil 5–95
    q = O[O["unit"] > 0].groupby(keys, sort=False)["unit"].quantile([0.05, 0.95]).unstack()
    q.columns = ["pmin", "pmax"]
    agg = agg.merge(q.reset_index(), on=keys, how="left")
    # titik harga: harga satuan dibulatkan → qty & order per titik
    O["pp"] = (O["unit"] / PRICE_STEP).round() * PRICE_STEP
    pts = O.groupby(keys + ["pp"], sort=False).agg(q=("qty", "sum"), o=("order_id", "nunique"),
                                                   a=("created", "min"), z=("created", "max")).reset_index()
    pts = pts.sort_values("q", ascending=False)
    pts_by = {}
    for r in pts.itertuples(index=False):
        k = (r.channel, r.product, r.hpp_item)
        lst = pts_by.setdefault(k, [])
        if len(lst) < PRICE_POINTS:
            lst.append([float(r.pp), float(r.q), int(r.o), r.a.strftime("%Y-%m-%d") if pd.notna(r.a) else "",
                        r.z.strftime("%Y-%m-%d") if pd.notna(r.z) else ""])
    # riwayat per bulan: qty, harga rata-rata
    hist = O.groupby(keys + ["month"], sort=False).agg(q=("qty", "sum"), b=("bruto", "sum")).reset_index().sort_values("month")
    hist_by = {}
    for r in hist.itertuples(index=False):
        hist_by.setdefault((r.channel, r.product, r.hpp_item), []).append([r.month, float(r.q), round(float(r.b) / float(r.q)) if r.q else None])

    names = product_names(agg["product"])
    tot_bruto = float(agg["bruto"].sum())
    rows = []
    for i, r in enumerate(agg.itertuples(index=False)):
        k = (r.channel, r.product, r.hpp_item)
        cs = ch_stats.get(r.channel, {})
        own = r.sb / r.bruto if r.bruto else 0.0
        if r.sb > 0 and own >= PRICE_MIN_SETTLED:
            mp_pct, mp_src = round(100.0 * r.mp / r.sb, 2), "produk"
        else:
            mp_pct, mp_src = cs.get("mp_pct"), "platform"
        rows.append(dict(
            channel=r.channel, product=r.product, name=names.iloc[i], hpp_item=r.hpp_item,
            qty=float(r.qty), order=int(r.order), bruto=float(r.bruto), share_pct=round(100.0 * r.bruto / tot_bruto, 2) if tot_bruto else 0.0,
            harga=round(r.bruto / r.qty) if r.qty else 0,
            harga_coret=round(r.bruto / r.qty * r.ha / r.hb) if (r.qty and r.hb > 0) else None,   # harga jual ÷ (1 − diskon)
            diskon_pct=round(100.0 * (1 - r.hb / r.ha), 1) if r.ha > 0 else None,
            hpp_unit=round(r.ht / r.hq) if r.hq > 0 else None, hpp_cover_pct=round(100.0 * r.hq / r.qty, 1) if r.qty else 0.0,
            mp_pct=mp_pct, mp_src=mp_src, settled_pct=round(100.0 * own, 1),
            ads_pct=ads_pct.get(r.channel),
            pmin=float(r.pmin) if pd.notna(r.pmin) else None, pmed=float(r.pmed), pmax=float(r.pmax) if pd.notna(r.pmax) else None,
            first=r.first.strftime("%Y-%m-%d") if pd.notna(r.first) else "", last=r.last.strftime("%Y-%m-%d") if pd.notna(r.last) else "",
            points=pts_by.get(k, []), hist=hist_by.get(k, []),
        ))
    rows.sort(key=lambda x: -x["bruto"])
    # selisih harga antar channel untuk item HPP yang sama (berbobot qty)
    by_item = {}
    for x in rows:
        if x["hpp_item"]:
            d = by_item.setdefault(x["hpp_item"], {})
            q, b = d.get(x["channel"], (0.0, 0.0))
            d[x["channel"]] = (q + x["qty"], b + x["bruto"])
    for x in rows:
        d = by_item.get(x["hpp_item"]) or {}
        x["cross"] = {c: round(b / q) for c, (q, b) in d.items() if q > 0 and c != x["channel"]}

    totals = dict(rows=len(rows), qty=float(O["qty"].sum()), bruto=tot_bruto, settled_bruto=float(O["sb"].sum()),
                  hpp_cover_pct=round(100.0 * float(O["hq"].sum()) / float(O["qty"].sum()), 1) if float(O["qty"].sum()) else 0.0)
    return dict(rows=rows, channels=ch_stats, ads_pool=ads_pool, months=months, totals=totals)


# ---------------------------------------------------------------- performa produk (klasifikasi ABC)
# aturan Farras 2026-12-18 (Vault: mg-sales-akrual-klasifikasi-produk)
PERF_A, PERF_B = 80.0, 95.0          # batas kumulatif % omzet kelas A dan A+B
PERF_DROP = -30.0                    # tren omzet di bawah ini = peringatan turun
PERF_RATE_X = 2.0                    # % batal / % retur > 2× rata-rata brand = peringatan
PERF_MIN_ORDERS = 5                  # peringatan batal/retur hanya untuk item dengan order masuk sebanyak ini
PERF_LABELS = ("Bintang", "Penyumbang omzet", "Potensial", "Evaluasi",
               "Laku & naik", "Laku tapi turun", "Kecil tapi naik", "Kecil & turun", "Mati")
# label cadangan (aturan Farras 2026-12-18) untuk item tanpa HPP: laku (A/B) × tren (naik = tren ≥ 0 atau item baru)
PERF_FALLBACK = ("Laku & naik", "Laku tapi turun", "Kecil tapi naik", "Kecil & turun")


def perf_periods(O, d_from=None, d_to=None):
    """Periode sekarang (bawaan: 3 bulan terakhir sampai tanggal order terakhir) dan periode sebelumnya tepat sebelumnya:
    jumlah bulan sama bila periode berupa bulan penuh, selain itu jumlah hari sama. Mengembalikan 4 Timestamp (tanggal, inklusif)."""
    last = pd.Timestamp(O["created"].max()).normalize() if len(O) and O["created"].notna().any() else pd.Timestamp.today().normalize()
    hi = pd.Timestamp(d_to).normalize() if d_to else last
    lo = pd.Timestamp(d_from).normalize() if d_from else (hi + pd.Timedelta(days=1) - pd.DateOffset(months=3))
    if lo > hi:
        lo, hi = hi, lo
    p_hi = lo - pd.Timedelta(days=1)
    if lo.day == 1 and (hi + pd.Timedelta(days=1)).day == 1:
        # bulan penuh → pembanding = jumlah bulan yang sama tepat sebelumnya
        n = (hi.year - lo.year) * 12 + hi.month - lo.month + 1
        p_lo = lo - pd.DateOffset(months=n)
    else:
        p_lo = p_hi - pd.Timedelta(days=(hi - lo).days)
    return lo, hi, p_lo, p_hi


def _perf_agg(O, lo, hi):
    """Agregat per item (item HPP; listing yang belum dipetakan = per judul listing) di rentang tanggal [lo, hi]."""
    x = O[(O["created"] >= lo) & (O["created"] < hi + pd.Timedelta(days=1))]
    if not len(x):
        return pd.DataFrame(columns=["key", "masuk", "batal", "retur", "order", "qty", "bruto", "hpp", "qty_hpp"]).set_index("key")
    sold = x[(~x["is_batal"]) & (~x["is_retur"])]
    g = x.groupby("key")
    df = pd.DataFrame({
        "masuk": g["order_id"].nunique(),
        "batal": x[x["is_batal"]].groupby("key")["order_id"].nunique(),
        "retur": x[x["is_retur"]].groupby("key")["order_id"].nunique(),
        "order": sold.groupby("key")["order_id"].nunique(),
        "qty": sold.groupby("key")["qty"].sum(),
        "bruto": sold.groupby("key")["bruto"].sum(),
        "hpp": (sold["qty"] * sold["hpp_unit"]).groupby(sold["key"]).sum(),
        "qty_hpp": sold["qty"].where(sold["hpp_unit"] > 0, 0.0).groupby(sold["key"]).sum(),
    }).fillna(0)
    return df


def product_performance(O, I=None, platform="all", d_from=None, d_to=None, prev=None):
    """Klasifikasi performa produk per item HPP: kelas ABC dari omzet kumulatif (A = 80% omzet teratas, B = 15% berikutnya,
    C = sisanya), label kuadran (laku = A/B, margin tinggi = GPM ≥ median GPM item terpetakan), Mati = periode ini tidak
    terjual padahal periode sebelumnya terjual; item tanpa HPP diberi label cadangan laku (A/B) × tren (PERF_FALLBACK); tanda peringatan (omzet turun > 30%, % batal/retur > 2× rata-rata brand).
    O TIDAK difilter tanggal: periode sebelumnya diambil dari data yang sama."""
    O = _cols(O, ["platform", "channel", "order_id", "created", "is_unpaid", "is_batal", "is_retur", "product", "qty", "bruto",
                  "hpp_item", "hpp_unit"])
    lo, hi, p_lo, p_hi = perf_periods(O, d_from, d_to)
    if prev:
        p_lo, p_hi = pd.Timestamp(prev[0]).normalize(), pd.Timestamp(prev[1]).normalize()
    period = dict(d_from=lo.strftime("%Y-%m-%d"), d_to=hi.strftime("%Y-%m-%d"),
                  prev_from=p_lo.strftime("%Y-%m-%d"), prev_to=p_hi.strftime("%Y-%m-%d"), days=(hi - lo).days + 1)
    empty = dict(period=period, rows=[], totals=None, labels=list(PERF_LABELS))
    O = _channel_filter(O, platform)
    if not len(O):
        return empty
    O = O[~O["is_unpaid"]].copy()
    for c in ("hpp_item", "product"):
        O[c] = O[c].fillna("").astype(str) if c in O else ""
    O["hpp_unit"] = O["hpp_unit"].fillna(0.0) if "hpp_unit" in O else 0.0
    O["mapped"] = O["hpp_item"].str.strip() != ""
    O["key"] = O["hpp_item"].where(O["mapped"], "listing:" + O["product"])

    cur = _perf_agg(O, lo, hi)
    prev = _perf_agg(O, p_lo, p_hi)
    keys = cur.index[cur["bruto"] > 0].union(prev.index[prev["bruto"] > 0])
    if not len(keys):
        return empty
    df = cur.reindex(keys).fillna(0)
    df["prev_bruto"] = prev["bruto"].reindex(keys).fillna(0)
    df["prev_qty"] = prev["qty"].reindex(keys).fillna(0)

    # per channel (periode sekarang, terjual)
    xc = O[(O["created"] >= lo) & (O["created"] < hi + pd.Timedelta(days=1)) & (~O["is_batal"]) & (~O["is_retur"])]
    by_ch = xc.groupby(["key", "channel"])["bruto"].sum()
    listings = xc.groupby("key")["product"].nunique()

    tot_bruto = float(df["bruto"].sum())
    tot_masuk = float(df["masuk"].sum())
    brand_batal = 100.0 * float(df["batal"].sum()) / tot_masuk if tot_masuk else 0.0
    nb = float((df["masuk"] - df["batal"]).sum())
    brand_retur = 100.0 * float(df["retur"].sum()) / nb if nb else 0.0

    mapped_keys = {k for k in keys if not str(k).startswith("listing:")}
    df["gp"] = df["bruto"] - df["hpp"]
    df["gpm"] = (100.0 * df["gp"] / df["bruto"].replace(0, np.nan))
    # HPP hanya dianggap lengkap bila semua qty terjual punya HPP; median GPM dari item terpetakan yang terjual
    gm = df.loc[[k for k in df.index if k in mapped_keys and df.at[k, "bruto"] > 0], "gpm"].dropna()
    median_gpm = float(gm.median()) if len(gm) else None

    # kelas ABC dari kumulatif omzet periode sekarang (kumulatif SEBELUM item → item teratas selalu A)
    sold = df[df["bruto"] > 0].sort_values("bruto", ascending=False)
    cls = {}
    run = 0.0
    for k, b in sold["bruto"].items():
        share_before = 100.0 * run / tot_bruto if tot_bruto else 100.0
        cls[k] = "A" if share_before < PERF_A else ("B" if share_before < PERF_B else "C")
        run += float(b)

    rows = []
    for k, r in df.iterrows():
        mapped = k in mapped_keys
        bruto, pb = float(r["bruto"]), float(r["prev_bruto"])
        trend = round(100.0 * (bruto - pb) / pb, 1) if pb > 0 else None
        masuk = float(r["masuk"])
        batal_pct = round(100.0 * float(r["batal"]) / masuk, 1) if masuk else 0.0
        nbk = masuk - float(r["batal"])
        retur_pct = round(100.0 * float(r["retur"]) / nbk, 1) if nbk else 0.0
        gpm = None if pd.isna(r["gpm"]) or not mapped else round(float(r["gpm"]), 1)
        c = cls.get(k)
        if bruto <= 0:
            label = "Mati"
        elif not mapped:
            up = trend is None or trend >= 0
            laku = c in ("A", "B")
            label = ("Laku & naik" if up else "Laku tapi turun") if laku else ("Kecil tapi naik" if up else "Kecil & turun")
        else:
            high = median_gpm is not None and gpm is not None and gpm >= median_gpm
            laku = c in ("A", "B")
            label = ("Bintang" if high else "Penyumbang omzet") if laku else ("Potensial" if high else "Evaluasi")
        flags = []
        if trend is not None and trend < PERF_DROP:
            flags.append("omzet turun %s%%" % fmt_id(abs(trend)))
        if masuk >= PERF_MIN_ORDERS and brand_batal > 0 and batal_pct > PERF_RATE_X * brand_batal:
            flags.append("batal tinggi")
        if nbk >= PERF_MIN_ORDERS and brand_retur > 0 and retur_pct > PERF_RATE_X * brand_retur:
            flags.append("retur tinggi")
        rows.append(dict(
            item=str(k)[len("listing:"):] if not mapped else str(k), mapped=mapped, cls=c, label=label, flags=flags,
            bruto=bruto, share_pct=round(100.0 * bruto / tot_bruto, 2) if tot_bruto else 0.0,
            qty=float(r["qty"]), order=float(r["order"]), avg=round(bruto / float(r["qty"])) if r["qty"] else 0,
            hpp=float(r["hpp"]) if mapped else None, gross_profit=float(r["gp"]) if mapped else None, gpm_pct=gpm,
            hpp_cover_pct=round(100.0 * float(r["qty_hpp"]) / float(r["qty"]), 1) if r["qty"] else None,
            order_masuk=masuk, batal_pct=batal_pct, retur_pct=retur_pct,
            prev_bruto=pb, prev_qty=float(r["prev_qty"]), trend_pct=trend,
            listings=int(listings.get(k, 0)),
            channels={ch: float(v) for ch, v in by_ch[k].items()} if k in by_ch.index.get_level_values(0) else {},
        ))
    order = {"A": 0, "B": 1, "C": 2, None: 3}
    rows.sort(key=lambda x: (order[x["cls"]], -x["bruto"], -x["prev_bruto"]))

    counts = {l: dict(n=0, bruto=0.0, gross_profit=0.0) for l in PERF_LABELS}
    for x in rows:
        c = counts[x["label"]]
        c["n"] += 1; c["bruto"] += x["bruto"]; c["gross_profit"] += x["gross_profit"] or 0.0
    for c in counts.values():
        c["share_pct"] = round(100.0 * c["bruto"] / tot_bruto, 1) if tot_bruto else 0.0
    abc = {k: dict(n=sum(1 for x in rows if x["cls"] == k), bruto=sum(x["bruto"] for x in rows if x["cls"] == k)) for k in "ABC"}
    tot_prev = float(df["prev_bruto"].sum())
    mb = sum(x["bruto"] for x in rows if x["mapped"])
    mgp = sum(x["gross_profit"] or 0.0 for x in rows if x["mapped"])
    totals = dict(items=sum(1 for x in rows if x["bruto"] > 0), bruto=tot_bruto, prev_bruto=tot_prev,
                  trend_pct=round(100.0 * (tot_bruto - tot_prev) / tot_prev, 1) if tot_prev else None,
                  gpm_pct=round(100.0 * mgp / mb, 1) if mb else None, median_gpm=round(median_gpm, 1) if median_gpm is not None else None,
                  batal_pct=round(brand_batal, 1), retur_pct=round(brand_retur, 1),
                  unmapped_bruto=tot_bruto - mb, unmapped_pct=round(100.0 * (tot_bruto - mb) / tot_bruto, 1) if tot_bruto else 0.0,
                  flagged=sum(1 for x in rows if x["flags"]))
    rules = dict(a=PERF_A, b=PERF_B, drop=PERF_DROP, rate_x=PERF_RATE_X, min_orders=PERF_MIN_ORDERS)
    return dict(period=period, rows=rows, totals=totals, labels=list(PERF_LABELS), counts=counts, abc=abc, rules=rules)


def product_performance_monthly(O, I=None, platform="all", d_from=None, d_to=None):
    """Label per bulan: tiap bulan kalender diklasifikasi sendiri (aturan sama dengan product_performance) dibanding
    bulan sebelumnya. Bulan berjalan (data belum sampai akhir bulan) dibanding tanggal yang sama di bulan sebelumnya.
    Bawaan (aturan Farras 2026-12-18): Januari tahun berjalan (tahun tanggal order terakhir) sampai tanggal order terakhir;
    d_from/d_to membatasi bulan yang ditampilkan."""
    O = _cols(O, ["platform", "channel", "order_id", "created", "is_unpaid", "is_batal", "is_retur", "product", "qty", "bruto",
                  "hpp_item", "hpp_unit"])
    last = pd.Timestamp(O["created"].max()).normalize() if len(O) and O["created"].notna().any() else pd.Timestamp.today().normalize()
    hi = min(pd.Timestamp(d_to).normalize(), last) if d_to else last
    first = pd.Timestamp(d_from).normalize().replace(day=1) if d_from else hi.replace(month=1, day=1)
    out_months, per = [], {}
    m = first
    while m <= hi:
        m_end = m + pd.offsets.MonthEnd(0)
        end = min(m_end, hi)
        partial = end < m_end
        p_lo = m - pd.DateOffset(months=1)
        p_hi = min(p_lo + pd.offsets.MonthEnd(0), p_lo + pd.Timedelta(days=(end - m).days))
        P = product_performance(O, I, platform, m.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), prev=(p_lo, p_hi))
        key = m.strftime("%Y-%m")
        out_months.append(dict(month=key, d_to=end.strftime("%Y-%m-%d"), partial=partial,
                               prev_from=p_lo.strftime("%Y-%m-%d"), prev_to=p_hi.strftime("%Y-%m-%d"),
                               bruto=(P["totals"] or {}).get("bruto", 0.0), trend_pct=(P["totals"] or {}).get("trend_pct"),
                               median_gpm=(P["totals"] or {}).get("median_gpm"),
                               counts={l: c["n"] for l, c in (P.get("counts") or {}).items()}))
        per[key] = P["rows"]
        m = m + pd.DateOffset(months=1)
    items = {}
    for key, rows in per.items():
        for r in rows:
            it = items.setdefault((r["item"], r["mapped"]), dict(item=r["item"], mapped=r["mapped"], cells={}, total=0.0))
            it["cells"][key] = dict(cls=r["cls"], label=r["label"], bruto=r["bruto"], trend_pct=r["trend_pct"],
                                    gpm_pct=r["gpm_pct"], qty=r["qty"], flags=r["flags"])
            it["total"] += r["bruto"]
    keys = [x["month"] for x in out_months]
    lastk = keys[-1] if keys else None
    rows = sorted(items.values(), key=lambda x: (-(x["cells"].get(lastk, {}).get("bruto") or 0), -x["total"]))
    # item yang hanya muncul sebagai Mati di bulan pertama (terjual sebelum rentang) tidak menambah informasi
    rows = [r for r in rows if r["total"] > 0 or any(c["label"] == "Mati" for k, c in r["cells"].items() if k != keys[0])]
    return dict(months=out_months, rows=rows, labels=list(PERF_LABELS))


def fmt_id(x):
    """Angka gaya Indonesia untuk teks (koma desimal, titik ribuan)."""
    s = f"{x:,.1f}" if x != int(x) else f"{int(x):,}"
    return s.replace(",", "§").replace(".", ",").replace("§", ".")


def export_performance_xlsx(toko, O, platform="all", d_from=None, d_to=None, I=None, ads=None):
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    P = product_performance(O, None, platform, d_from, d_to)
    pr = P["period"]
    wb = openpyxl.Workbook()
    ws = wb.active; ws.title = "Performa produk"
    plat_label = {"all": "Gabungan", "shopee": "Shopee", "tiktok": "TikTok Shop", "tokopedia": "Tokopedia", "tiktok_all": "TikTok + Tokopedia"}.get(platform, platform)
    ws["A1"] = f"PERFORMA PRODUK (KLASIFIKASI ABC) — {toko.upper()}"; ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = (f"Platform: {plat_label} · Periode: {pr['d_from']} s.d. {pr['d_to']} · pembanding: {pr['prev_from']} s.d. {pr['prev_to']} · "
                f"A = 80% omzet teratas, B = 15% berikutnya, C = sisanya · item tanpa HPP: label laku (A/B) × tren · margin tinggi = GPM ≥ median brand ({fmt_id((P['totals'] or {}).get('median_gpm') or 0)}%)")
    ws.append([])
    hdr = ["Item HPP / listing", "Kelas", "Label", "Peringatan", "Omzet", "% omzet", "Qty", "Order", "Rata-rata/pcs", "HPP", "Laba kotor", "GPM %",
           "Order masuk", "% batal", "% retur", "Omzet periode sebelumnya", "Tren omzet %", "Jumlah listing"]
    ws.append(hdr)
    for c in ws[4]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="EFE9FF")
    for x in P["rows"]:
        ws.append([x["item"] + ("" if x["mapped"] else " (belum dipetakan)"), x["cls"] or "–", x["label"], ", ".join(x["flags"]),
                   x["bruto"], x["share_pct"] / 100.0, x["qty"], x["order"], x["avg"], x["hpp"], x["gross_profit"],
                   (x["gpm_pct"] / 100.0) if x["gpm_pct"] is not None else None, x["order_masuk"], x["batal_pct"] / 100.0, x["retur_pct"] / 100.0,
                   x["prev_bruto"], (x["trend_pct"] / 100.0) if x["trend_pct"] is not None else None, x["listings"]])
    n = ws.max_row
    ws.column_dimensions["A"].width = 55; ws.column_dimensions["C"].width = 18; ws.column_dimensions["D"].width = 30
    for col, w in zip("BEFGHIJKLMNOPQR", [7, 15, 9, 9, 9, 13, 14, 14, 9, 12, 9, 9, 18, 12, 10]):
        ws.column_dimensions[col].width = w
    for r in range(5, n + 1):
        for col in "EGHIJKMP":
            ws[f"{col}{r}"].number_format = "#,##0"
        for col in "FLNOQ":
            ws[f"{col}{r}"].number_format = "0.0%"
    ws.freeze_panes = "B5"; ws.auto_filter.ref = f"A4:R{n}"
    M = product_performance_monthly(O, None, platform, d_from, d_to)
    if M["months"]:
        wm = wb.create_sheet("Label per bulan")
        mk = [x["month"] for x in M["months"]]
        wm.append(["Item HPP / listing"] + [f"{k}{' (berjalan)' if x['partial'] else ''}" for k, x in zip(mk, M["months"])]
                  + [f"Omzet {k}" for k in mk])
        for c in wm[1]:
            c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="EFE9FF")
        for r in M["rows"]:
            cells = [r["cells"].get(k) for k in mk]
            wm.append([r["item"] + ("" if r["mapped"] else " (belum dipetakan)")]
                      + [(f"{c['cls'] or '–'} · {c['label']}" if c else "") for c in cells]
                      + [(c["bruto"] if c else None) for c in cells])
        wm.column_dimensions["A"].width = 50
        for i in range(len(mk)):
            wm.column_dimensions[openpyxl.utils.get_column_letter(2 + i)].width = 22
            col = openpyxl.utils.get_column_letter(2 + len(mk) + i)
            wm.column_dimensions[col].width = 14
            for rr in range(2, wm.max_row + 1):
                wm[f"{col}{rr}"].number_format = "#,##0"
        wm.freeze_panes = "B2"
    D = product_month_detail(O, I, ads, platform, None, True, d_from, d_to)
    if D["items"]:
        export_detail_sheet(wb, D, {(r["item"], r["mapped"]): r["cells"] for r in M["rows"]} if M["months"] else None)
    s = wb.create_sheet("Ringkasan label")
    s.append(["Label", "Jumlah item", "Omzet", "% omzet", "Laba kotor"])
    for c in s[1]:
        c.font = Font(bold=True); c.fill = PatternFill("solid", fgColor="EFE9FF")
    for l in P["labels"]:
        c = P.get("counts", {}).get(l, dict(n=0, bruto=0, share_pct=0, gross_profit=0))
        s.append([l, c["n"], c["bruto"], c["share_pct"] / 100.0, None if l in PERF_FALLBACK else c["gross_profit"]])
    for r in range(2, s.max_row + 1):
        s[f"C{r}"].number_format = "#,##0"; s[f"E{r}"].number_format = "#,##0"; s[f"D{r}"].number_format = "0.0%"
    s.column_dimensions["A"].width = 20
    for col in "BCDE":
        s.column_dimensions[col].width = 15
    return wb


# ---------------------------------------------------------------- dasar per bulan (angka di balik label)
# metode mengikuti Evaluasi-Harga-vs-Penjualan-Eltahj (Farras 2026-12): harga normal = titik harga tertinggi yang
# menyumbang ≥ 10% unit produk di bulan itu; promo = terjual < 93% harga normal; barang gratis tidak masuk normal/promo.
PERF_NORMAL_MIN_SHARE = 0.10
PERF_PROMO_BELOW = 0.93
PERF_FAST, PERF_SLOW = 100, 10      # unit/bulan: FAST MOVING ≥ 100, SLOW 10–99, VERY SLOW < 10


def _detail_months(O, d_from=None, d_to=None):
    last = pd.Timestamp(O["created"].max()).normalize() if len(O) and O["created"].notna().any() else pd.Timestamp.today().normalize()
    hi = min(pd.Timestamp(d_to).normalize(), last) if d_to else last
    first = pd.Timestamp(d_from).normalize().replace(day=1) if d_from else hi.replace(month=1, day=1)
    ms, m = [], first
    while m <= hi:
        ms.append(m.strftime("%Y-%m"))
        m = m + pd.DateOffset(months=1)
    partial = hi < hi + pd.offsets.MonthEnd(0)
    return ms, hi, partial


def moving_class(units_per_month):
    if units_per_month is None:
        return None
    return "FAST MOVING" if units_per_month >= PERF_FAST else ("SLOW MOVING" if units_per_month >= PERF_SLOW else "VERY SLOW MOVING")


def product_month_detail(O, I=None, ads=None, platform="all", item=None, mapped=True, d_from=None, d_to=None):
    """Angka dasar per bulan untuk satu item (item HPP, atau judul listing bila mapped=False): harga normal & promo
    rata-rata per unit, unit di harga normal/promo, bruto, potongan marketplace (1 − neto/harga produk dari laporan
    penghasilan; order belum cair memakai rata-rata channel bulan itu, lalu rata-rata channel semua data), HPP,
    laba kotor, iklan (ACR channel bulan itu × bruto produk), laba setelah iklan. item=None → semua item (untuk Excel)."""
    O = _cols(O, ["platform", "channel", "order_id", "created", "month", "is_unpaid", "is_batal", "is_retur", "product", "qty",
                  "bruto", "hpp_item", "hpp_unit"])
    I = _cols(I, ["order_id", "is_retur", "neto", "harga_produk"]) if I is not None else pd.DataFrame()
    months, hi, partial = _detail_months(O, d_from, d_to)
    empty = dict(months=months, partial=partial, items=[])
    if not len(O) or not months:
        return empty
    O = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"]) & (O["qty"] > 0)].copy()
    O["month"] = O["created"].dt.strftime("%Y-%m")
    O = O[O["month"].isin(months) & (O["created"] < hi + pd.Timedelta(days=1))]
    if not len(O):
        return empty
    for c in ("hpp_item", "product"):
        O[c] = O[c].fillna("").astype(str)
    O["hpp_unit"] = O["hpp_unit"].fillna(0.0)
    # ACR per (bulan, channel) dari semua channel (sebelum filter platform)
    acr = {}
    for m in months:
        pc, _ = _ads_pct_by_channel(O, ads, [m])
        for ch, v in pc.items():
            acr[(m, ch)] = (v or 0.0) / 100.0
    # rasio neto/harga produk per order
    ratio = pd.Series(dtype=float)
    if len(I):
        I_ok = I[~I["is_retur"]] if "is_retur" in I else I
        g = I_ok.groupby("order_id").agg(n=("neto", "sum"), h=("harga_produk", "sum"))
        g = g[g["h"] > 0]
        ratio = (g["n"] / g["h"]).clip(-1.0, 1.5)
    O["rt"] = O["order_id"].map(ratio)
    st = O[O["rt"].notna()]
    def _rate(df):
        b = df["bruto"].sum()
        return float((df["bruto"] * (1 - df["rt"])).sum() / b) if b > 0 else None
    rate_cm = {k: _rate(x) for k, x in st.groupby(["channel", "month"])}
    rate_c = {k: _rate(x) for k, x in st.groupby("channel")}
    O["mp_rate"] = [1 - r if pd.notna(r) else (rate_cm.get((c, m)) if rate_cm.get((c, m)) is not None else (rate_c.get(c) or 0.0))
                    for r, c, m in zip(O["rt"], O["channel"], O["month"])]
    O["iklan"] = O["bruto"] * [acr.get((m, c), 0.0) for m, c in zip(O["month"], O["channel"])]
    O["mp"] = O["bruto"] * O["mp_rate"]
    O = _channel_filter(O, platform)
    O["mapped"] = O["hpp_item"].str.strip() != ""
    O["key"] = O["hpp_item"].where(O["mapped"], O["product"])
    if item is not None:
        O = O[(O["key"] == item) & (O["mapped"] == bool(mapped))]
    O["u"] = (O["bruto"] / O["qty"]).round(0)

    full = months[:-1] if partial else months
    last3 = full[-3:]
    items = []
    for (key, is_mapped), x in O.groupby(["key", "mapped"], sort=False):
        per = {}
        for m, y in x.groupby("month"):
            paid = y[y["u"] > 0]
            pts = paid.groupby("u")["qty"].sum()
            tot_paid = float(pts.sum())
            normal_pt = float(pts[pts >= PERF_NORMAL_MIN_SHARE * tot_paid].index.max()) if tot_paid > 0 else 0.0
            is_promo = paid["u"] < PERF_PROMO_BELOW * normal_pt
            nr, pr = paid[~is_promo], paid[is_promo]
            qn, qp = float(nr["qty"].sum()), float(pr["qty"].sum())
            qty = float(y["qty"].sum())
            bruto = float(y["bruto"].sum())
            hpp = float((y["qty"] * y["hpp_unit"]).sum()) if is_mapped else None
            mp = float(y["mp"].sum())
            iklan = float(y["iklan"].sum())
            lk = bruto - mp - hpp if hpp is not None else None
            lsi = lk - iklan if lk is not None else None
            per[m] = dict(harga_normal=round(float(nr["bruto"].sum()) / qn) if qn else None,
                          harga_promo=round(float(pr["bruto"].sum()) / qp) if qp else None,
                          unit_normal=qn, unit_promo=qp, unit_gratis=qty - qn - qp, unit=qty,
                          bruto=bruto, mp=mp, mp_pct=round(100.0 * mp / bruto, 1) if bruto else None,
                          hpp=hpp, laba_kotor=lk, iklan=iklan, acr_pct=round(100.0 * iklan / bruto, 1) if bruto else None,
                          laba_iklan=lsi, laba_iklan_unit=round(lsi / qty) if lsi is not None and qty else None,
                          margin_iklan_pct=round(100.0 * lsi / bruto, 1) if lsi is not None and bruto else None,
                          settled_pct=round(100.0 * float(y.loc[y["rt"].notna(), "bruto"].sum()) / bruto, 1) if bruto else None)
        u3 = [per.get(m, {}).get("unit", 0.0) for m in last3]
        avg3 = round(sum(u3) / len(u3), 1) if u3 else None
        hu = float(x.loc[x["hpp_unit"] > 0, "hpp_unit"].median()) if is_mapped and (x["hpp_unit"] > 0).any() else None
        items.append(dict(item=key, mapped=bool(is_mapped), hpp_unit=round(hu) if hu else None,
                          unit_avg3=avg3, moving=moving_class(avg3), last3=last3,
                          total_unit=float(x["qty"].sum()), total_bruto=float(x["bruto"].sum()), months=per))
    items.sort(key=lambda d: -d["total_bruto"])
    return dict(months=months, partial=partial, items=items,
                rules=dict(normal_min_share=PERF_NORMAL_MIN_SHARE, promo_below=PERF_PROMO_BELOW, fast=PERF_FAST, slow=PERF_SLOW))


DETAIL_ROWS = [
    ("HARGA JUAL", None, None),
    ("Harga normal (rata-rata per unit)", "harga_normal", "Rp"),
    ("Harga promo (rata-rata per unit)", "harga_promo", "Rp"),
    ("UNIT TERJUAL", None, None),
    ("Terjual di harga normal", "unit_normal", "unit"),
    ("Terjual di harga promo", "unit_promo", "unit"),
    ("Total unit", "unit", "unit"),
    ("HITUNGAN LABA (Rupiah)", None, None),
    ("Penjualan (bruto)", "bruto", "Rp"),
    ("dikurangi potongan marketplace", "mp", "Rp-"),
    ("dikurangi modal barang (HPP)", "hpp", "Rp-"),
    ("= Laba kotor (sebelum iklan)", "laba_kotor", "Rp"),
    ("dikurangi iklan (ACR channel × bruto)", "iklan", "Rp-"),
    ("= LABA SETELAH IKLAN", "laba_iklan", "Rp"),
    ("Laba setelah iklan per unit", "laba_iklan_unit", "Rp"),
    ("Margin setelah iklan", "margin_iklan_pct", "%"),
]


def export_detail_sheet(wb, D, labels=None):
    """Sheet 'Dasar per produk': satu blok per item (bulan sebagai kolom), format seperti evaluasi harga vs penjualan."""
    from openpyxl.styles import Font, PatternFill, Alignment
    ws = wb.create_sheet("Dasar per produk")
    ms = D["months"]
    mlab = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]
    ws["A1"] = ("Tiap produk: harga jual, unit terjual, lalu hitungan laba dari atas ke bawah (penjualan − potongan marketplace − "
                "modal barang − iklan = laba setelah iklan). Harga normal = titik harga tertinggi yang menyumbang ≥ 10% unit bulan itu; "
                "promo = di bawah 93% harga normal. Iklan = ACR channel bulan itu × bruto produk. FAST MOVING ≥ 100 unit/bulan, "
                "SLOW 10–99, VERY SLOW < 10 (rata-rata 3 bulan penuh terakhir). Sel kosong = tidak ada penjualan.")
    ws["A1"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=2 + len(ms))
    ws.row_dimensions[1].height = 60
    head = PatternFill("solid", fgColor="5E1AF1"); sec = PatternFill("solid", fgColor="EFEFF1"); bold = PatternFill("solid", fgColor="EFE9FF")
    r = 3
    for it in D["items"]:
        mv = f"  ({fmt_id(it['unit_avg3'] or 0)} unit/bln · {it['moving']})" if it["moving"] else ""
        ws.cell(r, 1, it["item"] + ("" if it["mapped"] else " (belum dipetakan)") + mv)
        ws.cell(r, 2, f"HPP {fmt_id(it['hpp_unit'])}" if it["hpp_unit"] else "HPP –")
        for j, m in enumerate(ms):
            ws.cell(r, 3 + j, mlab[int(m[5:]) - 1] + " " + m[2:4])
        for c in ws[r][:2 + len(ms)]:
            c.fill = head; c.font = Font(bold=True, color="FFFFFF")
        r += 1
        if labels is not None:
            cells = labels.get((it["item"], it["mapped"]), {})
            ws.cell(r, 1, "Label performa (kelas · label)").font = Font(bold=True)
            for j, m in enumerate(ms):
                c = cells.get(m)
                if c:
                    ws.cell(r, 3 + j, f"{c['cls'] or '–'} · {c['label']}")
            r += 1
        for name, k, unit in DETAIL_ROWS:
            ws.cell(r, 1, name)
            if k is None:
                for c in ws[r][:2 + len(ms)]:
                    c.fill = sec; c.font = Font(bold=True)
                r += 1
                continue
            ws.cell(r, 2, {"Rp-": "Rp"}.get(unit, unit))
            for j, m in enumerate(ms):
                v = (it["months"].get(m) or {}).get(k)
                if v is None:
                    continue
                if unit == "Rp-":
                    v = -v
                cell = ws.cell(r, 3 + j, v / 100.0 if unit == "%" else v)
                cell.number_format = "0.0%" if unit == "%" else "#,##0"
            if name.startswith("=") or name == "Total unit":
                for c in ws[r][:2 + len(ms)]:
                    c.font = Font(bold=True); c.fill = bold
            r += 1
        r += 1
    ws.column_dimensions["A"].width = 52; ws.column_dimensions["B"].width = 12
    for j in range(len(ms)):
        ws.column_dimensions[openpyxl_col(3 + j)].width = 13
    ws.freeze_panes = "C3"
    return ws


def openpyxl_col(i):
    from openpyxl.utils import get_column_letter
    return get_column_letter(i)


# ---------------------------------------------------------------- performa toko: Penjualan = Traffic × CR × AOV
# keputusan Farras 2026-12-18 (Vault: mg-sales-akrual-analisa-performa-toko): pembanding = rata-rata 3 bulan sebelumnya
STORE_BENCH_MONTHS = 3
STORE_FLAG = 0.10          # perubahan relatif ≥ 10% vs pembanding = ditandai
STORE_FLAG_AOV = 0.05      # komponen AOV lebih sensitif


def traffic_monthly(T):
    """Traffic Shopee per (kode produk, bulan): file yang periodenya di dalam satu bulan; bila beberapa file menutup
    bulan yang sama, dipakai periode terpanjang lalu file terbaru. File lintas bulan tidak dipakai."""
    if T is None or not len(T):
        return pd.DataFrame()
    T = T.copy()
    T["month"] = T["period_from"].dt.strftime("%Y-%m")
    T = T[T["period_to"].dt.strftime("%Y-%m") == T["month"]]
    T["days"] = (T["period_to"] - T["period_from"]).dt.days + 1
    T["full"] = T["days"] >= T["period_to"].dt.days_in_month
    T = T.sort_values(["days", "file_mtime"]).drop_duplicates(["kode_produk", "month"], keep="last")
    return T.reset_index(drop=True)


def _lmdi(s1, s0, parts1, parts0):
    """Dekomposisi log (LMDI): Δ penjualan dibagi ke faktor perkalian; jumlah efek = Δ total persis."""
    if not s1 or not s0 or s1 <= 0 or s0 <= 0:
        return {k: None for k in parts1}
    L = (s1 - s0) / (np.log(s1) - np.log(s0)) if abs(s1 - s0) > 1e-9 else s1
    return {k: (float(L * np.log(parts1[k] / parts0[k])) if parts1[k] and parts0[k] and parts1[k] > 0 and parts0[k] > 0 else None)
            for k in parts1}


def _ratio(a, b):
    return float(a) / float(b) if a is not None and b else None


def _chg(v1, v0):
    return round(100.0 * (v1 - v0) / v0, 1) if v1 is not None and v0 not in (None, 0) else None


ADS_PLATFORM = {"Meta Ads": "shopee", "Meta CPAS": "shopee", "Shopee Ads": "shopee", "TikTok Ads": "tiktok"}
ADS_ORDER = ["Shopee Ads", "Meta CPAS", "Meta Ads", "TikTok Ads"]


def ads_label(name, channel=None):
    """Nama kanal iklan seragam: Akar (akun iklan + jaringan) dan tab Iklan (nama kolom) → Meta Ads / Meta CPAS / Shopee Ads / TikTok Ads."""
    n, ch = (name or "").lower(), (channel or "").lower()
    if "cpas" in n:
        return "Meta CPAS"
    if ch in ("facebook", "meta") or "meta" in n or "facebook" in n:
        return "Meta Ads"
    if ch == "tiktok" or "tiktok" in n:
        return "TikTok Ads"
    if ch == "shopee" or "shopee" in n:
        return "Shopee Ads"
    return (name or channel or "Lainnya").replace("Iklan ", "")


ADS_SUM = ("spend", "impressions", "clicks", "orders", "revenue")


def store_ads_month(Oall, ads, AD, platform, m, end):
    """Iklan satu platform satu bulan (sampai `end`) per kanal. Sumber: Akar harian bila ada untuk bulan itu
    (biaya, tayangan, klik, pesanan & omzet iklan), selain itu tab Iklan (biaya saja; kanal 'all' dibagi menurut
    penjualan). Meta Reguler & CPAS dihitung untuk Shopee (sama dengan Rasio Shopee di laporan Akar)."""
    out = {}
    if AD is not None and len(AD):
        a = AD[(AD["tanggal"] >= m + "-01") & (AD["tanggal"] <= end.strftime("%Y-%m-%d"))]
        if len(a):
            for _, r in a.iterrows():
                lab = ads_label(r.get("akun"), r.get("channel"))
                if ADS_PLATFORM.get(lab, "all") != platform:
                    continue
                d = out.setdefault(lab, dict(src="Akar", **{k: 0.0 for k in ADS_SUM}))
                for k in ADS_SUM:
                    v = r.get(k)
                    if v is not None and not (isinstance(v, float) and np.isnan(v)):
                        d[k] += float(v)
            return out
    if not ads or not (ads.get("months") or {}).get(m):
        return out
    row, attr = ads["months"][m], ads.get("attribution") or {}
    b = Oall[Oall["month"] == m].groupby("channel")["bruto"].sum()
    bs, btt, btp = float(b.get(SHOPEE, 0)), float(b.get(TIKTOK, 0)), float(b.get(TOKOPEDIA, 0))
    tot = bs + btt + btp
    for c in ads.get("channels", []):
        v = float(row.get(c, 0) or 0)
        if not v:
            continue
        a = attr.get(c, "all")
        if platform == "shopee":
            f = 1.0 if a == "shopee" else (bs / tot if a == "all" and tot else 0.0)
        else:
            tt = btt + btp
            f = (btt / tt if tt else 0.0) if a == "tiktok" else (btt / tot if a == "all" and tot else 0.0)
        if f:
            lab = ads_label(c)
            d = out.setdefault(lab, dict(src="tab Iklan", spend=0.0, impressions=None, clicks=None, orders=None, revenue=None))
            d["spend"] += v * f
    return out


def store_performance(O, I, T, ads=None, toko=None, platform="shopee", month=None, AD=None, AT=None, today=None):
    """Performa toko per bulan (bulan berjalan = MTD): Penjualan (app, terjual) = Pengunjung × CR (pesanan ÷ pengunjung)
    × AOV (penjualan ÷ pesanan). Pengunjung Shopee dari file Performa Produk, TikTok dari Akar (Analitik Toko harian,
    `AT`); bulan tanpa data pengunjung dibedah jadi Pesanan × AOV. Pembanding = rata-rata 3 bulan sebelumnya, untuk
    MTD disetarakan ke jumlah hari yang sama. Plus rincian iklan per kanal (Akar harian `AD` atau tab Iklan)."""
    O = _cols(O, ["platform", "channel", "order_id", "created", "is_unpaid", "is_batal", "is_retur", "product", "qty", "bruto",
                  "hpp_item", "hpp_unit", "buyer_key"])
    out = dict(platform=platform, months=[], month=None, has_traffic=False, skipped_months=[], last_order=None)
    if not len(O):
        return out
    Oall = O[(~O["is_unpaid"]) & (~O["is_batal"]) & (~O["is_retur"])].assign(month=lambda d: d["created"].dt.strftime("%Y-%m"))
    O = _channel_filter(O, platform)
    O = O[~O["is_unpaid"]].copy()
    if not len(O):
        return out
    O["month"] = O["created"].dt.strftime("%Y-%m")
    for c in ("hpp_item", "product"):
        O[c] = O[c].fillna("").astype(str)
    O["key"] = O["hpp_item"].where(O["hpp_item"].str.strip() != "", O["product"])
    last_order = O["created"].max().normalize()
    out["last_order"] = str(last_order)[:10]

    # traffic per produk × bulan (Shopee, file) dan traffic toko per hari (TikTok, Akar)
    TM = traffic_monthly(T) if platform == "shopee" else pd.DataFrame()
    if len(TM):
        title2key = O.drop_duplicates("product").set_index("product")["key"].to_dict()
        if toko is not None:
            try:
                master, mapping = hppmod.load(toko)
                miss = [p for p in TM["product"].unique() if p not in title2key]
                if miss and master.get("items"):
                    res = hppmod.resolve_pairs({(p, "") for p in miss}, master["items"], mapping, master.get("col", "hpp"))
                    for p in miss:
                        if res[(p, "")]["item"]:
                            title2key[p] = res[(p, "")]["item"]
            except Exception:
                pass
        TM["key"] = [title2key.get(p, p) for p in TM["product"]]
        cover = TM.groupby("month")["period_to"].max()
        # file traffic dipakai hanya bila data pesanan menutup periodenya (toleransi 1 hari)
        skipped = [m for m in cover.index if last_order < cover[m] - pd.Timedelta(days=1)]
        TM = TM[~TM["month"].isin(skipped)]
        out["skipped_months"] = skipped
    TT = pd.DataFrame()
    if platform == "tiktok" and AT is not None and len(AT) and "pengunjung" in AT:
        TT = AT[(AT["channel"].str.lower() == "tiktok") & AT["pengunjung"].notna()].copy()
        TT["month"] = TT["tanggal"].str[:7]
    tr_months = set(TM["month"]) if len(TM) else set(TT["month"]) if len(TT) else set()
    out["has_traffic"] = bool(tr_months)
    order_months = sorted(O["month"].unique())
    start = min(tr_months) if tr_months else order_months[max(0, len(order_months) - 12)]
    months = [m for m in order_months if m >= start]
    if not months:
        return out

    def month_end(m):
        me = pd.Timestamp(m + "-01") + pd.offsets.MonthEnd(0)
        if len(TM) and m in set(TM["month"]):
            return min(me, TM.loc[TM["month"] == m, "period_to"].max().normalize())
        if len(TT) and m in set(TT["month"]):
            return min(me, last_order, pd.Timestamp(TT.loc[TT["month"] == m, "tanggal"].max()))
        return min(me, last_order)

    ends = {m: month_end(m) for m in months}
    O = O[[ends.get(m) is not None and c < ends[m] + pd.Timedelta(days=1) for m, c in zip(O["month"], O["created"])]]
    month = month if month in months else months[-1]
    sold = O[(~O["is_batal"]) & (~O["is_retur"])]

    D = product_month_detail(O.assign(is_unpaid=False), I, ads, "all", None, True, months[0] + "-01",
                             max(ends.values()).strftime("%Y-%m-%d"))
    promo = {}
    for it in D["items"]:
        for m, d in it["months"].items():
            p = promo.setdefault(m, [0.0, 0.0])
            p[0] += d["unit_promo"]; p[1] += d["unit"]
    ads_m = {m: store_ads_month(Oall, ads, AD, platform, m, ends[m]) for m in months}

    def month_row(m):
        s = sold[sold["month"] == m]
        a = O[O["month"] == m]
        e = ends[m]
        r = dict(month=m, end=e.strftime("%Y-%m-%d"), days=int(e.day), dim=int(e.days_in_month), full=int(e.day) == int(e.days_in_month),
                 penjualan=float(s["bruto"].sum()), pesanan=float(s["order_id"].nunique()), unit=float(s["qty"].sum()),
                 pesanan_masuk=float(a["order_id"].nunique()), batal=float(a.loc[a["is_batal"], "order_id"].nunique()),
                 retur=float(a.loc[a["is_retur"], "order_id"].nunique()),
                 pembeli=float(s["buyer_key"].replace("", np.nan).nunique()) if "buyer_key" in s else None,
                 unit_promo=(promo.get(m) or [0, 0])[0], unit_all=(promo.get(m) or [0, 0])[1])
        tr = dict(dilihat=None, diklik=None, pengunjung=None, klik_cari=None, keranjang=None, pembeli_shopee=None, tanpa_beli=None,
                  kunjungan_halaman=None, produk=0)
        if len(TM) and m in set(TM["month"]):
            t = TM[TM["month"] == m]
            tr.update(dilihat=float(t["dilihat"].sum()), diklik=float(t["diklik"].sum()), pengunjung=float(t["pengunjung"].sum()),
                      klik_cari=float(t["klik_cari"].sum()), keranjang=float(t["keranjang_pengunjung"].sum()),
                      pembeli_shopee=float(t["pembeli_dibuat"].sum()), tanpa_beli=float(t["tanpa_beli"].sum()), produk=int(len(t)))
        elif len(TT) and m in set(TT["month"]):
            t = TT[(TT["month"] == m) & (TT["tanggal"] <= e.strftime("%Y-%m-%d"))]
            tr.update(pengunjung=float(pd.to_numeric(t["pengunjung"], errors="coerce").sum()),
                      kunjungan_halaman=float(pd.to_numeric(t.get("kunjungan_halaman"), errors="coerce").sum()) if "kunjungan_halaman" in t else None)
        r.update(tr)
        am = ads_m[m]
        r["iklan"] = sum(d["spend"] for d in am.values()) if am else None
        r["ads"] = am
        return r

    rows = {m: month_row(m) for m in months}

    def ratios(r):
        v = r["pengunjung"]
        return dict(
            penjualan=r["penjualan"], pengunjung=v,
            cr=_ratio(r["pesanan"], v), aov=_ratio(r["penjualan"], r["pesanan"]),
            dilihat=r["dilihat"], ctr=_ratio(r["diklik"], r["dilihat"]), diklik=r["diklik"],
            pct_cari=_ratio(r["klik_cari"], r["diklik"]), iklan=r["iklan"], iklan_per_pengunjung=_ratio(r["iklan"], v),
            acr=_ratio(r["iklan"], r["penjualan"]), iklan_per_pesanan=_ratio(r["iklan"], r["pesanan"]),
            atc=_ratio(r["keranjang"], v), checkout=_ratio(r["pembeli_shopee"], r["keranjang"]),
            batal=_ratio(r["batal"], r["pesanan_masuk"]), retur=_ratio(r["retur"], r["pesanan_masuk"] - r["batal"]),
            harga_unit=_ratio(r["penjualan"], r["unit"]), unit_pesanan=_ratio(r["unit"], r["pesanan"]),
            promo=_ratio(r["unit_promo"], r["unit_all"]), pesanan=r["pesanan"], unit=r["unit"],
            days=r.get("days"), full=r.get("full"))

    SKIP = ("month", "end", "days", "dim", "full", "ads", "produk")

    def bench_of(ms, target):
        """Rata-rata bulan pembanding; untuk bulan target yang belum penuh, tiap bulan disetarakan ke jumlah hari target."""
        if not ms:
            return None, None
        n = len(ms)
        f = {m: (1.0 if target["full"] else target["days"] / rows[m]["days"]) for m in ms}
        num = [k for k in rows[ms[0]] if k not in SKIP]
        agg = {}
        for k in num:
            vals = [rows[m][k] for m in ms]
            agg[k] = None if all(x is None for x in vals) else sum(f[m] * (rows[m][k] or 0) for m in ms)
        b = ratios(dict(agg, days=target["days"], full=target["full"]))
        for k in ("penjualan", "pengunjung", "dilihat", "diklik", "pesanan", "unit", "iklan"):
            b[k] = agg[k] / n if agg.get(k) is not None else None
        ab = {}
        for m in ms:
            for lab, d in rows[m]["ads"].items():
                x = ab.setdefault(lab, dict({k: None for k in ADS_SUM}, spend_rev=None, spend_clk=None))
                for k in ADS_SUM:
                    if d.get(k) is not None:
                        x[k] = (x[k] or 0) + f[m] * d[k] / n
                if d.get("revenue") is not None:      # ROAS pembanding hanya dari bulan yang punya omzet iklan
                    x["spend_rev"] = (x["spend_rev"] or 0) + f[m] * d["spend"] / n
                if d.get("clicks"):
                    x["spend_clk"] = (x["spend_clk"] or 0) + f[m] * d["spend"] / n
        return b, ab

    def ads_view(cur_ads, b_ads, penjualan):
        labs = sorted(set(cur_ads) | set(b_ads or {}), key=lambda l: (ADS_ORDER.index(l) if l in ADS_ORDER else 99, l))
        res = []
        for lab in labs:
            c, b = dict(cur_ads.get(lab) or {}), dict((b_ads or {}).get(lab) or {})
            for x in (c, b):          # omzet 0 dengan biaya > 0 & pesanan 0 = penjualan tidak dilacak jaringan itu (Meta reguler), bukan nol
                if x.get("spend") and not x.get("revenue") and not x.get("orders") and x.get("revenue") is not None:
                    x["revenue"] = x["orders"] = None
                    x["untracked"] = True
            res.append(dict(kanal=lab, src=c.get("src"), spend=c.get("spend"), b_spend=b.get("spend"), chg=_chg(c.get("spend"), b.get("spend")),
                            pct_penjualan=_ratio(c.get("spend"), penjualan), untracked=bool(c.get("untracked")),
                            impressions=c.get("impressions"), clicks=c.get("clicks"), ctr=_ratio(c.get("clicks"), c.get("impressions")),
                            cpc=_ratio(c.get("spend"), c.get("clicks")), orders=c.get("orders"), revenue=c.get("revenue"),
                            roas=_ratio(c.get("revenue"), c.get("spend")), b_roas=_ratio(b.get("revenue"), b.get("spend_rev")),
                            b_ctr=_ratio(b.get("clicks"), b.get("impressions")), b_cpc=_ratio(b.get("spend_clk"), b.get("clicks"))))
        return res

    def bench_months_for(m):
        i = months.index(m)
        prev = months[:i]
        if rows[m]["pengunjung"] is not None:
            prev = [x for x in prev if rows[x]["pengunjung"] is not None]
        return prev[-STORE_BENCH_MONTHS:]

    trend = []
    for m in months:
        cur_m = ratios(rows[m])
        trend.append(dict(month=m, bench_months=bench_months_for(m), end=rows[m]["end"],
                          ads={lab: d["spend"] for lab, d in rows[m]["ads"].items()}, **cur_m))
    cur = ratios(rows[month])
    bm = bench_months_for(month)
    bench, b_ads = bench_of(bm, rows[month])
    has_tr = cur["pengunjung"] is not None
    if bench and has_tr:
        e3 = _lmdi(cur["penjualan"], bench["penjualan"], {k: cur[k] for k in ("pengunjung", "cr", "aov")},
                   {k: bench.get(k) for k in ("pengunjung", "cr", "aov")})
        eff = dict(pengunjung=e3["pengunjung"], cr=e3["cr"], aov=e3["aov"], pesanan=None)
    elif bench:
        e2 = _lmdi(cur["penjualan"], bench["penjualan"], {"pesanan": cur["pesanan"], "aov": cur["aov"]},
                   {"pesanan": bench["pesanan"], "aov": bench["aov"]})
        eff = dict(pengunjung=None, cr=None, aov=e2["aov"], pesanan=e2["pesanan"])
    else:
        eff = dict(pengunjung=None, cr=None, aov=None, pesanan=None)

    # per produk (item HPP); pembanding disetarakan hari seperti toko
    fw = {m: (1.0 if rows[month]["full"] else rows[month]["days"] / rows[m]["days"]) for m in bm}
    nb = max(1, len(bm))

    def tagg(ms, weight):
        if not len(TM):
            return pd.DataFrame(columns=["pengunjung", "dilihat", "diklik", "keranjang"])
        t = TM[TM["month"].isin(ms)].copy()
        w = t["month"].map(weight).fillna(1.0)
        for c in ("pengunjung", "dilihat", "diklik", "keranjang_pengunjung"):
            t[c] = t[c] * w
        return t.groupby("key").agg(pengunjung=("pengunjung", "sum"), dilihat=("dilihat", "sum"), diklik=("diklik", "sum"),
                                    keranjang=("keranjang_pengunjung", "sum"))

    def sagg(ms, weight):
        s = sold[sold["month"].isin(ms)]
        g = s.groupby(["key", "month"]).agg(penjualan=("bruto", "sum"), pesanan=("order_id", "nunique"), unit=("qty", "sum")).reset_index()
        w = g["month"].map(weight).fillna(1.0)
        for c in ("penjualan", "pesanan", "unit"):
            g[c] = g[c] * w
        return g.groupby("key")[["penjualan", "pesanan", "unit"]].sum()

    if not has_tr:          # bulan tanpa data pengunjung: per produk dibedah Pesanan × AOV, kolom traffic kosong
        TM = TM.iloc[0:0] if len(TM) else TM
    t1, tb = tagg([month], {month: 1.0}), tagg(bm, fw)
    s1, sb = sagg([month], {month: 1.0}), sagg(bm, fw)
    prods = []
    for k in sorted(set(t1.index) | set(tb.index) | set(s1.index)):
        def g(df, c, div=1.0):
            return float(df[c].get(k, 0)) / div if c in df else 0.0
        a = dict(pengunjung=g(t1, "pengunjung"), dilihat=g(t1, "dilihat"), diklik=g(t1, "diklik"), keranjang=g(t1, "keranjang"),
                 penjualan=g(s1, "penjualan"), pesanan=g(s1, "pesanan"), unit=g(s1, "unit"))
        b = dict(pengunjung=g(tb, "pengunjung", nb), dilihat=g(tb, "dilihat", nb), diklik=g(tb, "diklik", nb), keranjang=g(tb, "keranjang", nb),
                 penjualan=g(sb, "penjualan", nb), pesanan=g(sb, "pesanan", nb), unit=g(sb, "unit", nb))
        if not (a["pengunjung"] or 0) and not a["penjualan"] and not b["penjualan"]:
            continue
        pa = dict(pengunjung=a["pengunjung"], cr=_ratio(a["pesanan"], a["pengunjung"]), aov=_ratio(a["penjualan"], a["pesanan"]))
        pb = dict(pengunjung=b["pengunjung"], cr=_ratio(b["pesanan"], b["pengunjung"]), aov=_ratio(b["penjualan"], b["pesanan"]))
        if not has_tr:
            for x in ("pengunjung", "dilihat", "diklik", "keranjang"):
                a[x] = b[x] = None
            pa["pengunjung"] = pb["pengunjung"] = pa["cr"] = pb["cr"] = None
        if bm and has_tr:
            e = _lmdi(a["penjualan"], b["penjualan"], pa, pb)
        elif bm:
            e2 = _lmdi(a["penjualan"], b["penjualan"], {"pesanan": a["pesanan"], "aov": pa["aov"]}, {"pesanan": b["pesanan"], "aov": pb["aov"]})
            e = dict(pengunjung=None, cr=None, aov=e2["aov"], pesanan=e2["pesanan"])
        else:
            e = {k: None for k in ("pengunjung", "cr", "aov")}
        prods.append(dict(item=k, **a, cr=pa["cr"], aov=pa["aov"], b_unit=b["unit"], ctr=_ratio(a["diklik"], a["dilihat"]),
                          atc=_ratio(a["keranjang"], a["pengunjung"]),
                          b_pengunjung=b["pengunjung"], b_cr=pb["cr"], b_aov=pb["aov"], b_penjualan=b["penjualan"], b_pesanan=b["pesanan"],
                          b_ctr=_ratio(b["diklik"], b["dilihat"]), b_atc=_ratio(b["keranjang"], b["pengunjung"]),
                          d_penjualan=a["penjualan"] - b["penjualan"],
                          e_traffic=e.get("pengunjung"), e_cr=e.get("cr"), e_aov=e.get("aov"), e_pesanan=e.get("pesanan")))
    prods.sort(key=lambda p: -p["penjualan"])

    ads_rows = ads_view(rows[month]["ads"], b_ads, cur["penjualan"])
    recs = (store_recommendations(cur, bench, eff, prods) + ads_recommendations(cur, bench, ads_rows)) if bench else []
    recs.sort(key=lambda r: (r["level"] != "bad", -abs(r["rp"] or 0)))
    r0 = rows[month]
    summary = store_summary(platform, month, r0, cur, bench, eff, recs, ads_rows, prods, has_tr)
    out.update(months=months, month=month, full=r0["full"], days=r0["days"], dim=r0["dim"], end=r0["end"], has_traffic_month=has_tr,
               bench_months=bm, cur=cur, bench=bench,
               effects=dict(traffic=eff["pengunjung"], cr=eff["cr"], aov=eff["aov"], pesanan=eff["pesanan"]),
               delta=(cur["penjualan"] - bench["penjualan"]) if bench else None, raw={k: v for k, v in r0.items() if k != "ads"},
               projection=(dict(penjualan=cur["penjualan"] / r0["days"] * r0["dim"], iklan=(cur["iklan"] or 0) / r0["days"] * r0["dim"] if cur["iklan"] else None)
                           if not r0["full"] else None),
               ads=dict(rows=ads_rows, total=cur["iklan"], b_total=bench.get("iklan") if bench else None,
                        src=sorted({d["src"] for d in r0["ads"].values()}),
                        trend=[dict(month=t["month"], **t["ads"]) for t in trend]),
               trend=trend, products=prods, recommendations=recs, summary=summary,
               rules=dict(bench_months=STORE_BENCH_MONTHS, flag=STORE_FLAG, flag_aov=STORE_FLAG_AOV))
    return out


def store_summary(platform, month, r0, cur, bench, eff, recs, ads_rows, prods, has_tr):
    """Kesimpulan satu layar: apa yang terjadi, penyebab terbesar (variabel Pengunjung / Konversi / AOV), dan daftar
    tindakan urut dampak. Tanpa data pengunjung, Pengunjung × Konversi digabung (= pesanan)."""
    if not bench or not bench.get("penjualan"):
        return None
    plat = {"shopee": "Shopee", "tiktok": "TikTok"}.get(platform, platform)
    per = monthLabel_id(month) + ("" if r0["full"] else f" (1–{r0['days']}, MTD)")
    d = cur["penjualan"] - bench["penjualan"]
    pct = 100 * d / bench["penjualan"]
    arah = "naik" if d >= 0 else "turun"
    head = (f"Penjualan {plat} {per} {arah} {fmt_id(round(abs(pct), 1))}% ({'+' if d >= 0 else '−'}Rp{fmt_id(round(abs(d)))}) "
            f"dibanding rata-rata 3 bulan{'' if r0['full'] else ' (disetarakan ' + str(r0['days']) + ' hari)'}.")
    if not r0["full"]:
        head += f" Kalau lajunya sama, sebulan penuh ≈ Rp{fmt_id(round(cur['penjualan'] / r0['days'] * r0['dim']))}."
    parts = ([("Pengunjung", "traffic", eff.get("pengunjung")), ("Konversi", "cr", eff.get("cr"))] if has_tr
             else [("Pengunjung × Konversi", "traffic", eff.get("pesanan"))]) + [("AOV", "aov", eff.get("aov"))]
    parts = [p for p in parts if p[2] is not None]
    cause, actions = [], []
    if parts:
        worst = min(parts, key=lambda p: p[2]) if d < 0 else max(parts, key=lambda p: p[2])
        sisa = [f"{n} {'+' if v >= 0 else '−'}Rp{fmt_id(round(abs(v)))}" for n, k, v in parts if n != worst[0]]
        cause.append(f"Penyebab terbesar: {worst[0]} ({'+' if worst[2] >= 0 else '−'}Rp{fmt_id(round(abs(worst[2])))}). "
                     f"Lainnya: {', '.join(sisa)}." if sisa else f"Penyebab: {worst[0]}.")
        # kaitan dengan iklan: kanal yang biayanya turun saat volume turun
        for r in recs:
            if r["var"] == "iklan" and r["level"] == "bad" and "bersamaan" in r["title"]:
                cause.append(r["title"] + ".")
                break
    if not has_tr:
        cause.append("Pengunjung dan konversi belum bisa dipisah karena data pengunjung bulan ini belum ada.")
    bad = [r for r in recs if r["level"] == "bad"]
    ads_cut = [r for r in bad if r["var"] == "iklan" and "bersamaan" in r["title"]]
    if ads_cut:     # iklan yang dipotong menjelaskan pengunjung turun: tindakan iklan dulu, saran pengunjung umum dilewati
        bad = ads_cut + [r for r in bad if r not in ads_cut and not (r["var"] == "traffic" and not r["products"] and "Impresi dan CTR" in r["why"])]
    ads_by = {r["kanal"]: r for r in ads_rows}
    for r in bad:
        if r["var"] == "iklan" and "bersamaan" in r["title"]:
            k = next((x for x in ads_by if x in r["title"]), None)
            a = ads_by.get(k) or {}
            per_hari = (a.get("b_spend") or 0) / max(1, r0["days"])
            roas = f" (ROAS sekarang {fmt_id(round(a['roas'], 2))} vs {fmt_id(round(a['b_roas'], 2))})" if a.get("roas") and a.get("b_roas") else ""
            actions.append(dict(var="iklan", text=f"Kembalikan anggaran {k} ke ±Rp{fmt_id(round(per_hari, -3))}/hari seperti rata-rata 3 bulan, selama ROAS di atas target{roas}.",
                                rp=None))
        elif r["var"] == "iklan":
            actions.append(dict(var="iklan", text=r["title"] + ": " + (r["todo"][0] if r["todo"] else ""), rp=None))
        else:
            prod = ", ".join(p["item"] for p in r["products"][:3])
            actions.append(dict(var=r["var"], text=r["title"] + ". " + ("; ".join(r["todo"][:2]) + "." if r["todo"] else "")
                                + (f" Mulai dari: {prod}." if prod else ""), rp=r["rp"]))
    # variabel yang menyumbang ≥ 25% penurunan tapi belum punya tindakan (di bawah ambang tanda)
    covered = {a["var"] for a in actions}
    def chg_bits(spec):
        out = []
        for k, n, kind in spec:
            if kind == "pp":
                if cur.get(k) is not None and bench.get(k) is not None:
                    out.append(f"{n} {fmt_id(round(100 * cur[k], 1))}% vs {fmt_id(round(100 * bench[k], 1))}%")
            else:
                c = _chg(cur.get(k), bench.get(k))
                if c is not None:
                    out.append(f"{n} {'+' if c >= 0 else '−'}{fmt_id(abs(c))}%")
        return out

    def drag_of(field):
        return sorted([p for p in prods if (p.get(field) or 0) < 0], key=lambda p: p[field])[:3]

    GEN = {"traffic": ("pengunjung", "Pengunjung", [("dilihat", "impresi", "chg"), ("ctr", "CTR", "chg"), ("iklan", "biaya iklan", "chg")], "e_traffic",
                       "Naikkan tampil produk: anggaran iklan ke produk penyeret, ikut kampanye/flash sale, perbaiki judul & foto utama."),
           "cr": ("cr", "Konversi", [("atc", "masuk keranjang", "pp"), ("checkout", "keranjang → beli", "pp"), ("batal", "batal", "pp")], "e_cr",
                  "Cek harga dibanding pesaing, stok varian/ukuran, ulasan terbaru, dan voucher di halaman produk penyeret.")}
    if d < 0:
        for var, (ek, nama, spec, pf, todo) in GEN.items():
            v = eff.get(ek if var != "traffic" else "pengunjung")
            if v is None or v >= 0 or -v < 0.25 * -d or var in covered:
                continue
            drag = drag_of(pf)
            c = _chg(cur.get(ek), bench.get(ek))
            actions.append(dict(var=var, rp=v, text=f"{nama} turun {fmt_id(abs(c or 0))}% ({', '.join(chg_bits(spec))}). {todo}"
                                + (" Mulai dari: " + ", ".join(p["item"] for p in drag) + "." if drag else "")))
    if d < 0 and eff.get("aov") is not None and eff["aov"] < 0 and -eff["aov"] >= 0.25 * -d and "aov" not in covered:
        drag = sorted([p for p in prods if (p.get("e_aov") or 0) < 0], key=lambda p: p["e_aov"])[:3]
        bits = []
        for k, n in (("harga_unit", "harga per unit"), ("unit_pesanan", "unit per pesanan")):
            c = _chg(cur.get(k), bench.get(k))
            if c is not None:
                bits.append(f"{n} {'+' if c >= 0 else '−'}{fmt_id(abs(c))}%")
        if cur.get("promo") is not None and bench.get("promo") is not None:
            bits.append(f"unit di harga promo {fmt_id(round(100 * cur['promo'], 1))}% vs {fmt_id(round(100 * bench['promo'], 1))}%")
        actions.append(dict(var="aov", rp=eff["aov"],
                            text=f"AOV turun {fmt_id(abs(_chg(cur['aov'], bench['aov']) or 0))}% ({', '.join(bits)}). "
                                 "Kurangi diskon/voucher yang tidak perlu dan dorong paket/bundling atau minimal belanja."
                                 + (" Mulai dari: " + ", ".join(p["item"] for p in drag) + "." if drag else "")))
    if not has_tr:
        drag = sorted([p for p in prods if (p.get("e_pesanan") or 0) < 0], key=lambda p: p["e_pesanan"])[:3]
        if drag:
            actions.append(dict(var="traffic", rp=eff.get("pesanan"),
                                text="Pesanan turun paling banyak di " + ", ".join(f"{p['item']} (−Rp{fmt_id(round(-p['e_pesanan']))})" for p in drag)
                                + ": cek iklan, stok, dan harga produk-produk ini."))
        if platform == "shopee":
            actions.append(dict(var="data", rp=None, text=f"Upload file Performa Produk Shopee {monthLabel_id(month)} (1 s/d kemarin) di tab Data & file, "
                                                          "supaya ketahuan turunnya karena pengunjung atau konversi."))
    actions.sort(key=lambda a: (a["var"] == "data", a["var"] != "iklan" or not ads_cut, -abs(a["rp"] or 0)))
    good = [r["title"] for r in recs if r["level"] == "good"]
    return dict(headline=head, cause=cause, actions=actions[:6], good=good[:3], direction=arah)


_BULAN_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def monthLabel_id(m):
    return f"{_BULAN_ID[int(m[5:7]) - 1]} {m[:4]}"


def ads_recommendations(cur, bench, ads_rows):
    """Temuan iklan: rasio biaya iklan, ROAS/CTR/CPC per kanal (bila datanya dari Akar), dan kanal yang dikurangi
    saat pengunjung/pesanan turun."""
    recs = []
    acr, b_acr = cur.get("acr"), bench.get("acr")
    if acr is not None and b_acr and (acr - b_acr) / b_acr >= STORE_FLAG:
        recs.append(dict(var="iklan", level="bad", rp=None, products=[],
                         title=f"Biaya iklan makin mahal dibanding penjualan: {fmt_id(round(100 * acr, 1))}% vs {fmt_id(round(100 * b_acr, 1))}%",
                         why="Rasio biaya iklan ÷ penjualan (ACR) naik ≥ 10% dari rata-rata 3 bulan.",
                         todo=["Cek kanal dengan ROAS turun di tabel Iklan per kanal", "Pindahkan anggaran ke kanal/kampanye dengan ROAS tertinggi"]))
    vol = cur.get("pengunjung") if cur.get("pengunjung") is not None else cur.get("pesanan")
    b_vol = bench.get("pengunjung") if cur.get("pengunjung") is not None else bench.get("pesanan")
    v_chg = (vol - b_vol) / b_vol if vol is not None and b_vol else None
    for r in ads_rows:
        k = r["kanal"]
        if r["roas"] is not None and r["b_roas"] and r["b_roas"] >= 0.5 and (r["roas"] - r["b_roas"]) / r["b_roas"] <= -STORE_FLAG:
            recs.append(dict(var="iklan", level="bad", rp=None, products=[],
                             title=f"ROAS {k} turun ke {fmt_id(round(r['roas'], 2))} (rata-rata 3 bulan {fmt_id(round(r['b_roas'], 2))})",
                             why=f"Omzet iklan per Rp1 biaya {k} turun ≥ 10%.",
                             todo=["Matikan/turunkan kampanye dengan ROAS di bawah target", "Ganti materi iklan yang CTR-nya turun",
                                   "Cek harga & stok produk yang diiklankan"]))
        if r["chg"] is not None and r["chg"] <= -100 * STORE_FLAG and v_chg is not None and v_chg <= -STORE_FLAG:
            recs.append(dict(var="iklan", level="bad", rp=None, products=[],
                             title=f"Biaya {k} turun {fmt_id(round(-r['chg'], 1))}% bersamaan dengan {'pengunjung' if cur.get('pengunjung') is not None else 'pesanan'} turun {fmt_id(round(-100 * v_chg, 1))}%",
                             why=f"{k} Rp{fmt_id(round(r['spend'] or 0))} vs rata-rata Rp{fmt_id(round(r['b_spend'] or 0))} (setara hari).",
                             todo=[f"Cek apakah anggaran {k} sengaja dikurangi atau iklan berhenti (saldo, penolakan, batas harian)",
                                   "Bila ROAS kanal ini masih di atas target, kembalikan anggarannya"]))
    return recs


def _rp(x):
    return "Rp " + fmt_id(round(abs(x)))


def store_recommendations(cur, bench, eff, prods):
    """Temuan + saran per variabel. Urut dampak Rp terbesar dulu; tiap temuan menyebut produk yang paling menyeret."""
    recs = []

    def chg(k):
        return (cur[k] - bench[k]) / bench[k] if cur.get(k) is not None and bench.get(k) else None

    def worst(field, n=3):
        xs = [p for p in prods if p.get(field) is not None and p[field] < 0]
        xs.sort(key=lambda p: p[field])
        return [dict(item=p["item"], rp=p[field]) for p in xs[:n]]

    def add(var, level, title, why, todo, rp=None, products=None):
        recs.append(dict(var=var, level=level, title=title, why=why, todo=todo, rp=rp, products=products or []))

    e_t, e_c, e_a = eff.get("pengunjung"), eff.get("cr"), eff.get("aov")
    # TRAFFIC
    c_v, c_imp, c_ctr = chg("pengunjung"), chg("dilihat"), chg("ctr")
    if c_v is not None and c_v <= -STORE_FLAG:
        if c_imp is not None and c_imp <= -STORE_FLAG:
            add("traffic", "bad", f"Pengunjung turun {fmt_id(round(-100 * c_v, 1))}% karena produk lebih jarang tampil (impresi −{fmt_id(round(-100 * c_imp, 1))}%)",
                "Pengunjung = produk dilihat × persentase klik. Yang turun bagian 'dilihat' (impresi).",
                ["Cek anggaran & ROAS iklan Shopee: iklan dibatasi/berhenti?", "Ikut kampanye, flash sale, atau program gratis ongkir",
                 "Perbaiki judul & kata kunci produk yang impresinya turun paling banyak"], e_t, worst("e_traffic"))
        if c_ctr is not None and c_ctr <= -STORE_FLAG:
            add("traffic", "bad", f"Persentase klik (CTR) turun {fmt_id(round(-100 * c_ctr, 1))}%: produk tampil tapi kurang menarik diklik",
                f"CTR {fmt_id(round(100 * cur['ctr'], 2))}% vs {fmt_id(round(100 * bench['ctr'], 2))}% rata-rata 3 bulan.",
                ["Ganti/uji foto utama (cover)", "Tampilkan harga coret, label voucher, atau gratis ongkir di kartu produk",
                 "Cek rating & jumlah terjual yang tampil di kartu produk"], e_t, worst("e_traffic"))
        if not (c_imp is not None and c_imp <= -STORE_FLAG) and not (c_ctr is not None and c_ctr <= -STORE_FLAG):
            add("traffic", "bad", f"Pengunjung turun {fmt_id(round(-100 * c_v, 1))}%",
                "Impresi dan CTR toko tidak turun ≥ 10%, jadi penurunan terkonsentrasi di beberapa produk.",
                ["Lihat produk penyeret di bawah: impresi/CTR per produknya"], e_t, worst("e_traffic"))
    elif c_v is not None and c_v >= STORE_FLAG:
        add("traffic", "good", f"Pengunjung naik {fmt_id(round(100 * c_v, 1))}%", "Pertahankan sumber traffic yang sedang jalan.", [], e_t)
    # CR
    c_cr, c_atc, c_co = chg("cr"), chg("atc"), chg("checkout")
    if c_cr is not None and c_cr <= -STORE_FLAG:
        if c_atc is not None and c_atc <= -STORE_FLAG:
            add("cr", "bad", f"Konversi turun: pengunjung yang memasukkan ke keranjang turun {fmt_id(round(-100 * c_atc, 1))}%",
                f"% masuk keranjang {fmt_id(round(100 * cur['atc'], 1))}% vs {fmt_id(round(100 * bench['atc'], 1))}%. Masalah di halaman produk.",
                ["Bandingkan harga dengan pesaing (tab Strategi harga)", "Perbaiki foto/video detail, tabel ukuran, deskripsi",
                 "Cek varian/ukuran yang stoknya kosong", "Minta ulasan berfoto dari pembeli"], e_c, worst("e_cr"))
        if c_co is not None and c_co <= -STORE_FLAG:
            add("cr", "bad", f"Banyak keranjang tidak jadi pesanan: keranjang → beli turun {fmt_id(round(-100 * c_co, 1))}%",
                "Pengunjung sudah tertarik, tapi berhenti di checkout.",
                ["Cek ongkir & voucher toko/gratis ongkir yang berakhir", "Pasang voucher minimum belanja atau voucher ikuti toko",
                 "Kirim pengingat keranjang lewat chat broadcast"], e_c, worst("e_cr"))
        if not (c_atc is not None and c_atc <= -STORE_FLAG) and not (c_co is not None and c_co <= -STORE_FLAG):
            add("cr", "bad", f"Konversi turun {fmt_id(round(-100 * c_cr, 1))}%",
                "Tahap keranjang dan checkout toko tidak turun ≥ 10% (atau datanya tidak ada); lihat batal/retur dan produk penyeret.",
                ["Bandingkan harga produk penyeret dengan pesaing (tab Strategi harga)", "Cek stok varian/ukuran yang kosong",
                 "Cek ulasan & rating terbaru produk penyeret"], e_c, worst("e_cr"))
    elif c_cr is not None and c_cr >= STORE_FLAG:
        add("cr", "good", f"Konversi naik {fmt_id(round(100 * c_cr, 1))}%", "Halaman produk & penawaran sedang efektif.", [], e_c)
    if cur.get("batal") is not None and bench.get("batal") is not None and cur["batal"] - bench["batal"] >= 0.02:
        add("cr", "bad", f"Pesanan batal naik ke {fmt_id(round(100 * cur['batal'], 1))}% (rata-rata {fmt_id(round(100 * bench['batal'], 1))}%)",
            "Pesanan yang batal tidak masuk penjualan.", ["Cek alasan batal di tab Status · Batal · Bayar", "Cek stok & waktu proses kirim"])
    # AOV
    c_aov, c_hu, c_up = chg("aov"), chg("harga_unit"), chg("unit_pesanan")
    if c_aov is not None and c_aov <= -STORE_FLAG_AOV:
        if c_up is not None and c_up <= -STORE_FLAG_AOV:
            add("aov", "bad", f"Pembeli membeli lebih sedikit barang per pesanan ({fmt_id(round(cur['unit_pesanan'], 2))} vs {fmt_id(round(bench['unit_pesanan'], 2))} unit)",
                "AOV = harga per unit × unit per pesanan. Yang turun unit per pesanan.",
                ["Buat paket bundling / beli 2 lebih hemat", "Pasang voucher dengan minimum belanja di atas AOV sekarang",
                 "Tampilkan produk pelengkap (kombo) di halaman produk"], e_a, worst("e_aov"))
        if c_hu is not None and c_hu <= -STORE_FLAG_AOV:
            dp = (cur.get("promo") or 0) - (bench.get("promo") or 0)
            if dp >= 0.05:
                add("aov", "bad", f"Harga rata-rata per unit turun {fmt_id(round(-100 * c_hu, 1))}%: porsi terjual di harga promo naik ke {fmt_id(round(100 * cur['promo'], 1))}%",
                    f"Porsi unit promo {fmt_id(round(100 * (bench.get('promo') or 0), 1))}% → {fmt_id(round(100 * cur['promo'], 1))}%.",
                    ["Cek laba setelah iklan per produk di tab Performa produk (klik nama produk)", "Kurangi kedalaman diskon di produk yang tetap laku di harga normal"], e_a, worst("e_aov"))
            else:
                add("aov", "bad", f"Harga rata-rata per unit turun {fmt_id(round(-100 * c_hu, 1))}%: penjualan bergeser ke produk lebih murah",
                    "Porsi promo tidak naik banyak, jadi penyebabnya campuran produk.",
                    ["Dorong produk ber-harga tinggi lewat iklan & etalase utama"], e_a, worst("e_aov"))
    elif c_aov is not None and c_aov >= STORE_FLAG_AOV:
        add("aov", "good", f"AOV naik {fmt_id(round(100 * c_aov, 1))}%", "Nilai per pesanan membaik.", [], e_a)
    recs.sort(key=lambda r: (r["level"] != "bad", -(abs(r["rp"]) if r["rp"] is not None else 0)))
    return recs
