"""Sumber data Akar (akarpartner.com Open API) untuk bulan yang tidak tertutup file export.

Akar tidak memberi baris order lengkap (nomor order, pembeli, alamat), jadi datanya TIDAK dimasukkan sebagai order.
Yang disimpan per akun marketplace × bulan:
  - ringkasan Laporan Marketplace (`laporan_marketplace`): penjualan tidak batal, order, batal, retur, potongan per jenis
  - per SKU (`margin_per_sku_marketplace`): qty & nilai, dipisah batal / tidak batal
Aturan pakai per toko × platform × bulan: file pesanan menutup seluruh bulan → file; selain itu → Akar seluruhnya.
HPP selalu dari master HPP toko di apps (keputusan Farras 2026-12-16), bukan HPP Akar.
"""
import calendar
import datetime as dt
import json
import time
import urllib.error
import urllib.request

import pandas as pd

import db
import hpp as hppmod
import ads as adsmod
from parsers import SHOPEE, TIKTOK

BASE = "https://www.akarpartner.com/api/asisten/aksi/"
PLATFORMS = {"shopee": SHOPEE, "tiktok": TIKTOK}

# nama potongan di Laporan Marketplace Akar → baris potongan apps (sisanya → biaya_lainnya)
ATTR_MAP = {
    SHOPEE: {"Biaya Administrasi": "biaya_admin", "Biaya Proses Pesanan": "biaya_proses", "Biaya Layanan": "biaya_layanan",
             "Biaya Komisi AMS": "komisi_ams", "Pajak Dipotong (Withholding)": "pph22", "Voucher Penjual": "voucher_penjual",
             "Ongkos Kirim Dibayar Pembeli": "ongkir_net", "Ongkos Kirim Ditanggung Penjual": "ongkir_net",
             "Ongkos Kirim Pengembalian": "ongkir_net"},
    TIKTOK: {"Platform commission fee": "komisi_platform", "Dynamic commission": "komisi_dinamis",
             "Order processing fee": "biaya_proses", "Affiliate Commission": "afiliasi",
             "Affiliate Partner shop ads commission": "afiliasi", "Shipping cost": "ongkir_net",
             "Pajak Dipotong (Withholding)": "pph22"},
}
FEE_KEYS = {SHOPEE: {"biaya_admin", "biaya_proses", "biaya_xtra", "biaya_layanan", "komisi_ams", "promosi_lain", "biaya_lainnya", "pph22"},
            TIKTOK: {"komisi_platform", "komisi_dinamis", "biaya_proses", "afiliasi", "ongkir_net", "pph22", "biaya_lainnya"}}

NOTE_TIKTOK = ("TikTok dari Akar: nilai penjualan dari Laporan Marketplace Akar (tanpa order batal). Qty, HPP, dan jumlah order TikTok "
               "adalah ESTIMASI: Akar menghitung order yang dibatalkan setelah dibayar sebagai terjual, jadi nilai per SKU disamakan dulu "
               "dengan total Laporan Marketplace, lalu qty tiap SKU = nilai SKU ÷ harga per unit SKU itu di file bulan terakhir (SKU tanpa riwayat harga memakai faktor koreksi rata-rata). Diuji pada Okt 2026 "
               "Caisar: qty 1.335 vs file 1.333, HPP +1,0%. Tokopedia tergabung di TikTok.")


class AkarError(Exception):
    pass


def call(api_key, op, params, tries=3):
    body = json.dumps(params).encode()
    last = None
    for i in range(tries):
        req = urllib.request.Request(BASE + op, data=body, method="POST",
                                     headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json",
                                              "User-Agent": "sales-akrual/1.0"})   # UA bawaan Python diblokir (403)
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read())
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read())
            except Exception:
                d = None
            if d is None or e.code in (429, 500, 502, 503, 504):
                last = AkarError(f"HTTP {e.code}")
                time.sleep(2 * (i + 1))
                continue
        except (urllib.error.URLError, TimeoutError) as e:
            last = AkarError(str(e))
            time.sleep(2 * (i + 1))
            continue
        if not d.get("ok"):
            raise AkarError(f"{d.get('code') or 'GAGAL'}: {d.get('pesan') or ''}".strip())
        return d.get("hasil")
    raise last or AkarError("gagal menghubungi Akar")


def _platform(kode):
    k = (kode or "").lower()
    if k.startswith("shopee"):
        return SHOPEE
    if k.startswith("tiktok"):
        return TIKTOK
    return None


def discover(api_key, old=None):
    """Akun marketplace di tenant kunci itu → [{id, nama, platform, aktif}] (pilihan aktif lama dipertahankan)."""
    h = call(api_key, "daftar_akun_marketplace", {})
    rows = h if isinstance(h, list) else (h or {}).get("items") or (h or {}).get("accounts") or []
    prev = {a["id"]: a.get("aktif", True) for a in (old or [])}
    out = []
    for r in rows:
        if r.get("is_archived"):
            continue
        p = _platform(r.get("platform_kode"))
        nama = r.get("toko") or r.get("label") or str(r["id"])
        if not r.get("is_current", True):
            nama += " (sambungan lama)"
        out.append(dict(id=int(r["id"]), nama=nama, platform=p or (r.get("platform_nama") or r.get("platform_kode") or "?"),
                        didukung=p is not None, aktif=prev.get(int(r["id"]), p is not None) and p is not None))
    return out


def _month_bounds(month):
    y, m = int(month[:4]), int(month[5:7])
    a = dt.date(y, m, 1)
    b = dt.date(y, m, calendar.monthrange(y, m)[1])
    return a, min(b, dt.date.today())


def _sku_pages(api_key, acc, a, b, status):
    out, off = [], 0
    while True:
        h = call(api_key, "margin_per_sku_marketplace", dict(date_from=a.isoformat(), date_to=b.isoformat(), toko_mp_ids=[acc],
                                                            status=status, batas=500, offset=off))
        items = (h or {}).get("items") or []
        out += items
        if not (h or {}).get("has_more") or not items:
            return out
        off += len(items)


def fetch_month(api_key, acc, platform, month):
    """→ (ringkasan dict atau None, [baris SKU], catatan)."""
    y, m = int(month[:4]), int(month[5:7])
    h = call(api_key, "laporan_marketplace", dict(toko_mp_ids=[acc], tahun=y, bulan=m))
    a = ((h or {}).get("by_account") or {}).get(str(acc)) or {}
    per = f"{y % 100:02d}{m:02d}"
    led = (a.get("ledger_per_period") or {}).get(per) or {}
    mrow = None
    if a.get("gross_sales") or a.get("order_count") or a.get("cancelled_count"):
        mrow = dict(platform=platform, gross=float(a.get("gross_sales") or 0), orders=int(a.get("order_count") or 0),
                    cancelled_count=int(a.get("cancelled_count") or 0), cancelled_sales=float(a.get("cancelled_sales") or 0),
                    retur=float(a.get("retur_total") or 0), dana=float(led.get("dana") or 0), biaya=float(led.get("biaya") or 0),
                    biaya_by_attr=json.dumps(led.get("biaya_by_attr") or {}, ensure_ascii=False))
    note = ""
    skus = []
    if mrow:
        d0, d1 = _month_bounds(month)
        try:
            allr = _sku_pages(api_key, acc, d0, d1, "all")
            canc = _sku_pages(api_key, acc, d0, d1, "cancelled")
            ret = _sku_pages(api_key, acc, d0, d1, "returned")
        except AkarError as e:
            allr, canc, ret, note = [], [], [], f"rincian SKU tidak tersedia ({e})"
        rt = {}
        for r in ret:          # retur keluar dari qty terjual (sama dengan aturan file)
            k = str(r.get("sku") or "")
            x = rt.setdefault(k, [0.0, 0.0, 0])
            x[0] += float(r.get("total_qty") or 0); x[1] += float(r.get("gross_sales") or 0); x[2] += int(r.get("order_count") or 0)
        c = {}
        for r in canc:
            k = str(r.get("sku") or "")
            x = c.setdefault(k, [0.0, 0.0, 0])
            x[0] += float(r.get("total_qty") or 0); x[1] += float(r.get("gross_sales") or 0); x[2] += int(r.get("order_count") or 0)
        seen = {}
        for r in allr:
            k = str(r.get("sku") or "")
            x = seen.setdefault(k, dict(sku=k, nama=r.get("nama") or "", qa=0.0, ga=0.0, oa=0))
            x["qa"] += float(r.get("total_qty") or 0); x["ga"] += float(r.get("gross_sales") or 0); x["oa"] += int(r.get("order_count") or 0)
        for k, x in seen.items():
            qb, gb, ob = c.get(k, (0.0, 0.0, 0))
            qr, gr, orr = rt.get(k, (0.0, 0.0, 0))
            skus.append(dict(platform=platform, sku=k, nama=x["nama"], qty=max(x["qa"] - qb - qr, 0.0), gross=max(x["ga"] - gb - gr, 0.0),
                             orders=max(x["oa"] - ob - orr, 0), qty_batal=qb, gross_batal=gb, orders_batal=ob))
    return mrow, skus, note


def default_months(n=3):
    t = dt.date.today().replace(day=1)
    out = []
    for _ in range(n):
        out.append(t.strftime("%Y-%m"))
        t = (t - dt.timedelta(days=1)).replace(day=1)
    return sorted(out)


def month_list(m_from, m_to):
    a = dt.date(int(m_from[:4]), int(m_from[5:7]), 1)
    b = dt.date(int(m_to[:4]), int(m_to[5:7]), 1)
    out = []
    while a <= b:
        out.append(a.strftime("%Y-%m"))
        a = (a + dt.timedelta(days=32)).replace(day=1)
    return out


# ---------------------------------------------------------------- data harian: iklan per akun & performa toko (traffic TikTok)

ADS_FIELDS = ("spend", "impressions", "clicks", "orders", "revenue")
TOKO_FIELDS = ("gmv", "pesanan", "pembeli", "dibatalkan", "refund", "item_terjual", "pengunjung", "kunjungan_halaman", "konversi",
               "gmv_live", "gmv_video", "gmv_kartu_produk", "gmv_iklan", "biaya_iklan", "klik_iklan", "tayangan_iklan")


def _items(h):
    return (h or {}).get("items") or [] if isinstance(h, dict) else (h or [])


def _month_dates(m, until=None):
    a, b = _month_bounds(m)
    out = []
    while a <= min(b, until or dt.date.today()):
        out.append(a.isoformat())
        a += dt.timedelta(days=1)
    return out


def fetch_ads_daily(api_key, bisnis, months):
    """Iklan harian (Shopee Ads, TikTok Ads, Meta Reguler, Meta CPAS, …) milik satu bisnis Akar → (tanggal, baris)."""
    want = [d for m in months for d in _month_dates(m)]
    if not want:
        return [], []
    b = bisnis.strip().lower()
    h = call(api_key, "iklan_harian_semua_toko", {"cari": bisnis, "batas": 500})
    rows = [r for r in _items(h) if (r.get("bisnis") or "").strip().lower() == b and r.get("ads_date") in set(want)]
    got = {r["ads_date"] for r in rows}
    oldest = min((r.get("ads_date") for r in _items(h) if r.get("ads_date")), default=None)
    if isinstance(h, dict) and h.get("has_more") and oldest:
        for d in want:                       # tanggal lebih tua dari jendela 500 baris: tarik per tanggal
            if d < oldest and d not in got:
                rows += [r for r in _items(call(api_key, "iklan_harian_semua_toko", {"cari": d, "batas": 200}))
                         if (r.get("bisnis") or "").strip().lower() == b and r.get("ads_date") == d]
    out = [dict(akun=r.get("toko") or "", channel=r.get("channel") or "", tanggal=r["ads_date"],
                data={k: r.get(k) for k in ADS_FIELDS}) for r in rows]
    return want, out


def fetch_toko_daily(api_key, bisnis, months):
    """Performa toko harian per kanal (analitik_tiktok jalur toko): TikTok membawa pengunjung & konversi."""
    b = bisnis.strip().lower()
    want, out = [], []
    for m in months:
        want += _month_dates(m)
        h = call(api_key, "analitik_tiktok", {"jalur": "toko", "bulan": m, "cari": bisnis, "batas": 200})
        for r in _items(h):
            if b not in (r.get("toko") or "").strip().lower() or not r.get("tanggal"):
                continue
            out.append(dict(akun=r.get("toko") or "", channel=(r.get("kanal") or "").lower(), tanggal=r["tanggal"],
                            data={k: r.get(k) for k in TOKO_FIELDS}))
    return want, out


def check_ads_key(api_key, bisnis):
    """Kunci iklan harus bisa membaca iklan harian bisnis itu. → jumlah baris terbaru yang terbaca."""
    h = call(api_key, "iklan_harian_semua_toko", {"cari": bisnis, "batas": 50})
    return sum(1 for r in _items(h) if (r.get("bisnis") or "").strip().lower() == bisnis.strip().lower())


def sync_daily(toko, months=None):
    """Tarik iklan harian & performa toko harian dari Akar (default bulan ini + bulan lalu). Gagal satu jenis tidak
    menghentikan jenis lain. → log [dict(jenis, ok, baris|pesan)]."""
    link = db.akar_link_get(toko)
    if not link or not link["api_key"]:
        raise AkarError("toko ini belum punya kunci Akar")
    months = months or default_months(2)
    bisnis = link.get("bisnis") or toko
    key = link.get("api_key_iklan") or link["api_key"]
    log = []
    for kind, fn in (("iklan", fetch_ads_daily), ("toko", fetch_toko_daily)):
        try:
            dates, rows = fn(key, bisnis, months)
            db.akar_daily_store(toko, kind, dates, rows)
            log.append(dict(jenis=kind, ok=True, baris=len(rows), bisnis=bisnis))
        except Exception as e:          # gagal satu jenis (izin, bentuk jawaban) tidak menggagalkan sinkron bulanan
            log.append(dict(jenis=kind, ok=False, pesan=str(e) or type(e).__name__, bisnis=bisnis))
    return log


def sync(toko, months=None):
    """Tarik ulang data Akar untuk bulan-bulan itu (default 3 bulan terakhir). → dict hasil per akun × bulan."""
    link = db.akar_link_get(toko)
    if not link or not link["api_key"]:
        raise AkarError("toko ini belum punya kunci Akar")
    months_in = months
    months = months or default_months()
    log = []
    try:
        for acc in link["accounts"]:
            if not acc.get("aktif") or not acc.get("didukung", True):
                continue
            for m in months:
                mrow, skus, note = fetch_month(link["api_key"], acc["id"], acc["platform"], m)
                db.akar_store(toko, acc["id"], m, mrow, skus)
                log.append(dict(akun=acc["nama"], platform=acc["platform"], bulan=m, ada=bool(mrow),
                                penjualan=(mrow or {}).get("gross", 0), sku=len(skus), catatan=note))
    except AkarError as e:
        db.akar_link_save(toko, last_error=str(e))
        raise
    db.akar_link_save(toko, last_sync=dt.datetime.now(), last_error="")
    for d in sync_daily(toko, months if months_in else default_months(4)):
        log.append(dict(akun=f"Harian · {d['jenis']}", platform="Akar", bulan=",".join(months), ada=d["ok"],
                        penjualan=0, sku=d.get("baris", 0), catatan=d.get("pesan") or f"{d.get('baris', 0)} baris ({d['bisnis']})"))
    return log


# ---------------------------------------------------------------- penggabungan ke laporan

def _ranges(files, kind):
    out = []
    for f in files or []:
        if f.get("kind") == kind and f.get("orders_from") and f.get("orders_to"):
            try:
                out.append((dt.date.fromisoformat(f["orders_from"][:10]), dt.date.fromisoformat(f["orders_to"][:10])))
            except ValueError:
                pass
    return sorted(out)


def file_full(files, platform, month):
    """File pesanan platform itu menutup seluruh bulan (toleransi 1 hari di ujung; bulan berjalan: sampai kemarin)."""
    kind = "shopee_orders" if platform == SHOPEE else "tiktok_orders"
    a, b = _month_bounds(month)
    if b >= dt.date.today():
        b = dt.date.today() - dt.timedelta(days=1)
    need_a, need_b = a + dt.timedelta(days=1), b - dt.timedelta(days=1)
    cur = None
    for lo, hi in _ranges(files, kind):
        if hi < a or lo > b:
            continue
        if cur is None:
            if lo > need_a:
                return False
            cur = hi
        elif lo <= cur + dt.timedelta(days=1):
            cur = max(cur, hi)
        else:
            return False
        if cur >= need_b:
            return True
    return cur is not None and cur >= need_b


def plan(toko, files):
    """→ (M, S, set (platform, bulan) yang dipakai dari Akar)."""
    M, S = db.akar_load(toko)
    use = set()
    if len(M):
        for (p, m) in set(zip(M["platform"], M["month"])):
            if not file_full(files, p, m):
                use.add((p, m))
    return M, S, use


def drop_planned(O, I, use):
    """Buang baris file (order & penghasilan) untuk platform × bulan yang diambil dari Akar."""
    if not use:
        return O, I
    if len(O):
        key = list(zip(O["platform"], O["month"]))
        keep = [k not in use for k in key]
        om = O.drop_duplicates("order_id").set_index("order_id")["month"]
        O = O[keep].reset_index(drop=True)
    else:
        om = pd.Series(dtype=object)
    if len(I):
        mon = I["order_id"].map(om)
        mon = mon.fillna(I["created"].dt.strftime("%Y-%m"))
        keep = [k not in use for k in zip(I["platform"], mon)]
        I = I[keep].reset_index(drop=True)
    return O, I


def _plat_filter(platform):
    return {"all": {SHOPEE, TIKTOK}, "shopee": {SHOPEE}, "tiktok": {TIKTOK}, "tiktok_all": {TIKTOK}}.get(platform or "all", set())


def _month_ok(m, m_from, m_to, d_from, d_to):
    if (m_from and m < m_from) or (m_to and m > m_to):
        return False
    if d_from or d_to:       # rentang tanggal: bulan Akar hanya ikut kalau seluruh bulannya masuk rentang
        a, b = _month_bounds(m)
        b = dt.date(a.year, a.month, calendar.monthrange(a.year, a.month)[1])
        if d_from and dt.date.fromisoformat(d_from) > a:
            return False
        if d_to and dt.date.fromisoformat(d_to) < b:
            return False
    return True


def sku_frame(toko, O, S, M=None):
    """Baris SKU Akar + nama listing/varian dari file lama (supaya cocok dengan tab Produk & pemetaan HPP) + hpp_unit."""
    if not len(S):
        return S
    S = S.copy()
    S["product"], S["variation"] = S["nama"], ""
    if len(O) and "sku" in O:
        ref = O[O["sku"].fillna("") != ""].sort_values("created").drop_duplicates(["platform", "sku"], keep="last")
        ref = ref.set_index(["platform", "sku"])[["product", "variation"]]
        for i, (p, k) in enumerate(zip(S["platform"], S["sku"])):
            if (p, k) in ref.index:
                S.iat[i, S.columns.get_loc("product")] = ref.loc[(p, k), "product"]
                S.iat[i, S.columns.get_loc("variation")] = ref.loc[(p, k), "variation"]
    S["qty_raw"], S["faktor"] = S["qty"], 1.0
    tt = S["platform"] == TIKTOK
    if tt.any():
        _estimate_tiktok(S, O, M)
    H = hppmod.apply(S[["product", "sku"]].assign(sku=S["sku"].astype(str)), toko)
    S["hpp_unit"] = H["hpp_unit"].values if "hpp_unit" in H else 0.0
    S["hpp_item"] = H["hpp_item"].values if "hpp_item" in H else None
    return S


def _estimate_tiktok(S, O, M=None):
    """Qty TikTok dari Akar ikut menghitung order batal-setelah-bayar (nilainya tidak ikut). Qty diestimasi = nilai SKU ÷ harga
    per unit SKU itu di bulan file terakhir sebelum bulan tsb; SKU tanpa harga → qty Akar × faktor rata-rata bulan itu."""
    T = O[(O["platform"] == TIKTOK) & (~O["is_batal"]) & (~O["is_retur"]) & (O["qty"] > 0)] if len(O) else O
    for m in sorted(set(S.loc[S["platform"] == TIKTOK, "month"])):
        idx = S.index[(S["platform"] == TIKTOK) & (S["month"] == m)]
        # nilai SKU Akar kadang ikut memuat order batal-setelah-bayar → samakan totalnya dengan bruto Laporan Marketplace bulan itu
        if M is not None and len(M):
            mm = M[(M["platform"] == TIKTOK) & (M["month"] == m)]
            target = float(mm["gross"].sum() + mm["retur"].sum())
            tot = float(S.loc[idx, "gross"].sum())
            if tot > 0 and target > 0:
                S.loc[idx, "gross"] = S.loc[idx, "gross"] * (target / tot)
        price = {}
        if len(T):
            h = T[T["month"] < m].groupby(["sku", "month"]).agg(q=("qty", "sum"), b=("bruto", "sum")).reset_index()
            h = h[h["q"] > 0].sort_values("month").drop_duplicates("sku", keep="last")
            price = dict(zip(h["sku"].astype(str), h["b"] / h["q"]))
        est = {i: S.at[i, "gross"] / price[str(S.at[i, "sku"])] for i in idx if price.get(str(S.at[i, "sku"]))}
        raw = sum(S.at[i, "qty"] for i in est)
        fac = (sum(est.values()) / raw) if raw else 1.0
        for i in idx:
            q = est.get(i, S.at[i, "qty"] * fac)
            S.at[i, "qty"] = round(q, 1)
            S.at[i, "orders"] = round(S.at[i, "orders"] * fac)
            S.at[i, "faktor"] = fac


_ZERO = ("pesanan_masuk", "pesanan_batal", "nilai_batal", "nilai_masuk", "pesanan_terjual", "qty_terjual", "bruto", "belum_bayar",
         "harga_awal", "retur_order", "retur_nilai", "hpp", "qty_hpp", "refund", "refund_retur", "total_potongan", "neto",
         "bruto_income", "bruto_refund", "order_settled", "order_refund", "belum_settle_order", "belum_settle_bruto",
         "est_neto", "est_resmi_order")


def _finish_row(r, ads, platform, d_from, d_to):
    r["neto_proyeksi"] = r["neto"] + r["est_neto"]
    r["gross_profit"] = r["bruto"] - r["hpp"]
    r["gpm_pct"] = round(100.0 * r["gross_profit"] / r["bruto"], 1) if r["bruto"] else 0.0
    r["laba_mp"] = r["neto_proyeksi"] - r["hpp"]
    r["laba_mp_pct"] = round(100.0 * r["laba_mp"] / r["bruto"], 1) if r["bruto"] else 0.0
    r["hpp_cover_pct"] = round(100.0 * r["qty_hpp"] / r["qty_terjual"], 1) if r["qty_terjual"] else 0.0
    if "iklan" not in r:
        if ads:
            r["iklan"], r["iklan_detail"] = adsmod.spend_for(ads, r["month"], platform)
        else:
            r["iklan"], r["iklan_detail"] = 0.0, {}
    r["acr_pct"] = round(100.0 * r["iklan"] / r["bruto"], 1) if r["bruto"] else 0.0
    r["laba_iklan"] = r["laba_mp"] - r["iklan"]
    r["laba_iklan_pct"] = round(100.0 * r["laba_iklan"] / r["bruto"], 1) if r["bruto"] else 0.0
    r["batal_pct"] = round(100.0 * r["pesanan_batal"] / r["pesanan_masuk"], 1) if r["pesanan_masuk"] else 0.0
    r["settle_pct"] = round(100.0 * (1 - r["belum_settle_bruto"] / r["bruto"]), 1) if r["bruto"] else 0.0
    r["potongan_pct"] = round(100.0 * -r["total_potongan"] / r["bruto_income"], 1) if r["bruto_income"] else 0.0
    r["neto_pct"] = round(100.0 * r["neto"] / r["bruto_income"], 1) if r["bruto_income"] else 0.0


def _totals(rows, old):
    totals = {}
    keys = list(dict.fromkeys(k for r in rows for k in r))
    for k in keys:
        if k in ("month", "sumber", "akar_note", "est_basis", "iklan_detail") or k.endswith("_pct"):
            continue
        if all(isinstance(r.get(k, 0), (int, float)) for r in rows):
            totals[k] = sum(r.get(k, 0) for r in rows)
    totals["iklan_detail"] = {}
    for r in rows:
        for c, v in (r.get("iklan_detail") or {}).items():
            totals["iklan_detail"][c] = totals["iklan_detail"].get(c, 0.0) + v
    pct = lambda a, b: round(100.0 * a / b, 1) if b else 0
    totals["batal_pct"] = pct(totals["pesanan_batal"], totals["pesanan_masuk"])
    totals["potongan_pct"] = pct(-totals["total_potongan"], totals["bruto_income"])
    totals["neto_pct"] = pct(totals["neto"], totals["bruto_income"])
    totals["settle_pct"] = round(100.0 * (1 - totals["belum_settle_bruto"] / totals["bruto"]), 1) if totals["bruto"] else 0
    totals["gpm_pct"] = pct(totals["gross_profit"], totals["bruto"])
    totals["laba_mp_pct"] = pct(totals["laba_mp"], totals["bruto"])
    totals["hpp_cover_pct"] = pct(totals["qty_hpp"], totals["qty_terjual"])
    totals["acr_pct"] = pct(totals["iklan"], totals["bruto"])
    totals["laba_iklan_pct"] = pct(totals["laba_iklan"], totals["bruto"])
    for k in ("ratio_pm", "ratio_p"):
        if k in old:
            totals[k] = old[k]
    return totals


def merge_monthly(res, M, S, use, platform="all", m_from=None, m_to=None, ads=None, d_from=None, d_to=None):
    """Tambahkan angka Akar ke tabel per bulan hasil analysis.monthly (yang sudah tanpa baris file bulan Akar)."""
    plats = _plat_filter(platform)
    pick = sorted((p, m) for (p, m) in use if p in plats and _month_ok(m, m_from, m_to, d_from, d_to))
    if not pick:
        return res
    rows = {r["month"]: r for r in res["rows"]}
    fee_keys = {k for k, _ in res.get("fee_lines") or []} | {k for k, _ in res.get("other_lines") or []}
    if not res.get("fee_lines"):
        import analysis
        for p in (SHOPEE, TIKTOK):
            if p in {x for x, _ in pick}:
                res["fee_lines"] = (res.get("fee_lines") or []) + [x for x in analysis.FEE_LINES[p] if x not in (res.get("fee_lines") or [])]
                res["other_lines"] = (res.get("other_lines") or []) + [x for x in analysis.OTHER_LINES[p] if x not in (res.get("other_lines") or [])]
        fee_keys = {k for k, _ in res["fee_lines"]} | {k for k, _ in res["other_lines"]}
    for p, m in pick:
        mm = M[(M["platform"] == p) & (M["month"] == m)]
        ss = S[(S["platform"] == p) & (S["month"] == m)] if len(S) else S
        r = rows.get(m)
        if r is None:
            r = dict(month=m, est_basis="")
            for k in _ZERO:
                r[k] = 0
            for k in fee_keys:
                r[k] = 0.0
            rows[m] = r
        gross = float(mm["gross"].sum()); retur = -float(mm["retur"].sum()); biaya = float(mm["biaya"].sum())
        fac = float(ss["faktor"].iloc[0]) if p == TIKTOK and len(ss) and "faktor" in ss else 1.0
        orders = int(round(float(mm["orders"].sum()) * fac))
        cancelled = int(mm["cancelled_count"].sum()) + int(mm["orders"].sum()) - orders
        bruto = gross - retur
        r["pesanan_masuk"] += int(mm["orders"].sum() + mm["cancelled_count"].sum())
        r["pesanan_batal"] += cancelled
        r["nilai_batal"] += float(mm["cancelled_sales"].sum())
        r["nilai_masuk"] += gross + float(mm["cancelled_sales"].sum())
        r["pesanan_terjual"] += orders
        r["retur_nilai"] += retur
        r["bruto"] += bruto
        r["harga_awal"] += gross
        if len(ss):
            r["qty_terjual"] += float(ss["qty"].sum())
            r["hpp"] += float((ss["qty"] * ss["hpp_unit"]).sum())
            r["qty_hpp"] += float(ss[ss["hpp_unit"] > 0]["qty"].sum())
        mapped = 0.0
        for a in mm["biaya_by_attr"]:
            try:
                attrs = json.loads(a or "{}")
            except ValueError:
                attrs = {}
            for name, v in attrs.items():
                k = ATTR_MAP.get(p, {}).get(name, "biaya_lainnya")
                r[k] = r.get(k, 0.0) + float(v or 0)
                if k in FEE_KEYS[p]:
                    mapped += float(v or 0)
        r["total_potongan"] += mapped
        r["bruto_income"] += bruto
        r["order_settled"] += orders
        r["est_neto"] += bruto + biaya
        basis = f"{p}: dari Akar (bruto + potongan bulan dana cair)"
        r["est_basis"] = "; ".join(x for x in (r.get("est_basis"), basis) if x)
        src = r.get("sumber_platform") or []
        r["sumber_platform"] = sorted(set(src) | {p})
        r["sumber"] = "akar"
        if p == TIKTOK:
            r["akar_note"] = NOTE_TIKTOK
    out = [rows[k] for k in sorted(rows)]
    for r in out:
        if r.get("sumber") == "akar":
            _finish_row(r, ads, platform, d_from, d_to)
    res["rows"] = out
    res["months"] = [r["month"] for r in out]
    res["totals"] = _totals(out, res.get("totals") or {}) if out else {}
    res["akar_months"] = [dict(platform=p, month=m) for p, m in pick]
    return res


def merge_products(bd, S, use, platform="all", m_from=None, m_to=None, d_from=None, d_to=None):
    """Tambahkan qty & nilai per SKU dari Akar ke tab Produk (per listing + varian)."""
    plats = _plat_filter(platform)
    pick = {(p, m) for (p, m) in use if p in plats and _month_ok(m, m_from, m_to, d_from, d_to)}
    if not pick or not len(S):
        return bd
    ss = S[[k in pick for k in zip(S["platform"], S["month"])]]
    if not len(ss):
        return bd
    ss = ss.assign(hppv=ss["qty"] * ss["hpp_unit"])
    prods = {p["product"]: p for p in bd.get("products") or []}
    variants = bd.get("variants") or {}
    for prod, g in ss.groupby("product"):
        p = prods.get(prod)
        if p is None:
            p = dict(product=prod, qty=0.0, bruto=0.0, hpp=0.0, hpp_item=None, order=0.0, order_masuk=0.0, nilai_batal=0.0)
            prods[prod] = p
        p["qty"] += float(g["qty"].sum()); p["bruto"] += float(g["gross"].sum()); p["hpp"] += float(g["hppv"].sum())
        p["order"] += float(g["orders"].sum()); p["order_masuk"] += float(g["orders"].sum() + g["orders_batal"].sum())
        p["nilai_batal"] += float(g["gross_batal"].sum())
        if not p.get("hpp_item"):
            items = [x for x in g["hpp_item"] if x]
            p["hpp_item"] = items[0] if items else None
        p["akar"] = True
        vs = {v["variation"]: v for v in variants.get(prod, [])}
        for var, gv in g.groupby(g["variation"].replace("", "(tanpa varian)")):
            v = vs.get(var)
            if v is None:
                v = dict(product=prod, variation=var, qty=0.0, bruto=0.0, order=0.0, hpp=0.0, order_masuk=0.0, nilai_batal=0.0)
                vs[var] = v
            v["qty"] += float(gv["qty"].sum()); v["bruto"] += float(gv["gross"].sum()); v["order"] += float(gv["orders"].sum())
            v["hpp"] += float(gv["hppv"].sum()); v["order_masuk"] += float(gv["orders"].sum() + gv["orders_batal"].sum())
            v["nilai_batal"] += float(gv["gross_batal"].sum())
        for v in vs.values():
            v["gross_profit"] = v["bruto"] - v["hpp"]
            v["gpm_pct"] = round(100 * v["gross_profit"] / v["bruto"], 1) if v["bruto"] else 0
            v["batal_pct"] = round(100 * (v["order_masuk"] - v["order"]) / v["order_masuk"], 1) if v["order_masuk"] else 0
            v["avg"] = round(v["bruto"] / v["qty"]) if v["qty"] else 0
        variants[prod] = sorted(vs.values(), key=lambda v: -v["bruto"])
    plist = []
    for p in prods.values():
        p["gross_profit"] = p["bruto"] - p["hpp"]
        p["gpm_pct"] = round(100 * p["gross_profit"] / p["bruto"], 1) if p["bruto"] else 0
        p["batal_pct"] = round(100 * (p["order_masuk"] - p["order"]) / p["order_masuk"], 1) if p["order_masuk"] else 0
        p["avg"] = round(p["bruto"] / p["qty"]) if p["qty"] else 0
        plist.append(p)
    plist.sort(key=lambda p: -p["bruto"])
    tot = dict(bd.get("products_total") or {})
    for k in ("order", "qty", "bruto", "hpp", "order_masuk", "nilai_batal", "qty_hpp"):
        tot[k] = float(tot.get(k, 0))
    tot["order"] += float(ss["orders"].sum()); tot["qty"] += float(ss["qty"].sum()); tot["bruto"] += float(ss["gross"].sum())
    tot["hpp"] += float(ss["hppv"].sum()); tot["order_masuk"] += float(ss["orders"].sum() + ss["orders_batal"].sum())
    tot["nilai_batal"] += float(ss["gross_batal"].sum()); tot["qty_hpp"] += float(ss[ss["hpp_unit"] > 0]["qty"].sum())
    tot["n"] = len(plist)
    tot["gross_profit"] = tot["bruto"] - tot["hpp"]
    tot["avg"] = round(tot["bruto"] / tot["qty"]) if tot["qty"] else 0
    tot["gpm_pct"] = round(100 * tot["gross_profit"] / tot["bruto"], 1) if tot["bruto"] else 0
    tot["batal_pct"] = round(100 * (tot["order_masuk"] - tot["order"]) / tot["order_masuk"], 1) if tot["order_masuk"] else 0
    bd["products"], bd["products_total"], bd["variants"] = plist, tot, variants
    bd["akar"] = True
    return bd
