# Sales Akrual

Analisa penjualan **riil** Shopee · TikTok Shop · Tokopedia dari file export seller center — angka diakui di **bulan order dibuat** (akrual), sudah dipotong pesanan batal, refund, dan biaya marketplace yang dipasangkan ke order-nya. Bedanya dengan dashboard seller center: dashboard belum mengurangi pembatalan & potongan.

## Jalankan

```bash
cd "~/Documents/Github Repo Farras/sales-akrual" && python3 app.py
```

lalu buka http://127.0.0.1:8766 (`pip3 install --user -r requirements.txt`). Ini **mode lokal**: tanpa login, ada fitur scan folder Downloads, database = SQLite di `data/sales.db` (dibuat otomatis). Pindah dari versi lama yang masih berbasis file: `python3 migrate.py` sekali (membaca semua file di `data/<toko>/` ke database).

## Database

Semua hasil parsing disimpan per baris di database (`db.py`, SQLAlchemy): **Postgres** di VPS, **SQLite** di Mac. File export mentah tetap diarsipkan di `data/<toko>/` (dibutuhkan untuk parse ulang bila parser berubah: `python3 migrate.py`). Hitung membaca dari database (±2 detik), bukan parse file lagi.

| Tabel | Isi |
|---|---|
| `toko` | nama toko, `version` (naik tiap data berubah; kunci cache), setelan HPP & catatan iklan |
| `upload` | satu baris per file export: jenis, periode isi, ringkasan resmi platform (JSON, buat audit), siapa & kapan upload |
| `order_line` | baris pesanan kanonis (semua export, belum dedup; dedup per `line_key` ambil file terbaru dilakukan saat Hitung) |
| `income_line` | baris laporan penghasilan per order (potongan, refund, neto) |
| `adjustment_line` | penyesuaian non-order TikTok |
| `unsettled_line` | estimasi resmi TikTok untuk order belum cair |
| `hpp_item`, `hpp_map` | master HPP (dari sheet + manual) dan pemetaan listing → item |
| `ads_channel`, `ads_month` | channel iklan + atribusi, biaya per bulan |
| `app_user` | akun login (hash PBKDF2, role) |

Kolom tabel baris = kolom DataFrame kanonis dari `parsers.py`, jadi `analysis.py`/`audit.py` tidak tahu-menahu soal database. Developer bisa query langsung (Metabase, SQL) — angka laporan = `order_line` yang sudah dedup + aturan di `analysis.py` (batal, retur penuh, belum bayar), jangan langsung SUM `bruto` mentah.

## Online untuk tim (mode server, di VPS)

Mode server = ada **login multi-user** (tabel `app_user`, password di-hash), fitur scan folder Mac dimatikan (tim pakai upload), app dengar di `0.0.0.0` di belakang Caddy (HTTPS otomatis). Semua pengguna bisa buat toko, upload, hitung, unduh laporan/audit; **hapus toko & kelola pengguna hanya admin**.

Env yang dibaca `app.py`: `SA_MODE` (`local`/`server`), `SA_DATA_DIR`, `SA_HOST`, `SA_PORT`, `SA_SECRET` (rahasia cookie; kosong = dibuat otomatis di `data/.secret`), `SA_ADMIN_USER` + `SA_ADMIN_PASS` (admin pertama, dipakai hanya kalau belum ada pengguna), `SA_GOOGLE_CLIENT_ID` + `SA_GOOGLE_CLIENT_SECRET` + `SA_BASE_URL` (masuk dengan Google, lihat bawah).

**Undangan anggota.** Admin mengundang lewat email di tab *Anggota*. Yang diundang menerima email berisi tautan `/undangan?t=<token>` (bertanda tangan HMAC, berlaku 14 hari) → klik **Terima & masuk dengan Google**. Undangan tidak lagi otomatis diterima saat login: email yang diundang tapi belum menerima diarahkan ke halaman `/undangan` dulu. Akun yang **sudah ada** di workspace lain juga bisa menerima — workspace pengundang **ditambahkan** ke akunnya (tabel `ws_member`, role per workspace); workspace lamanya tetap. Workspace aktif dipilih dari menu di header (`/api/workspace/switch`), bisa keluar dari workspace yang masih punya admin lain (`/api/workspace/keluar`). Halaman undangan menampilkan pemilik workspace supaya dua workspace bernama sama tidak tertukar.

**Pengiriman email** (`mailer.py`) tanpa akun pihak ketiga: server mengantar sendiri ke MX penerima (port 25) dengan tanda tangan DKIM. Kunci dibuat otomatis di `data/.dkim/<selector>.key` saat app pertama jalan; `docker compose exec app python3 app.py mail-dns` menampilkan record TXT DKIM yang harus ada di DNS domain pengirim (`SA_MAIL_FROM`), SPF domain harus memuat `ip4:<IP server>`, dan `SA_MAIL_HELO` harus = nama PTR IP server (Gmail menolak tanpa FCrDNS). Default untuk apps.mierakigai.com sudah diisi di `docker-compose.yml`. Uji: `docker compose exec app python3 app.py mail-test alamat@gmail.com`. Alternatif relay SMTP: isi `SA_SMTP_USER` + `SA_SMTP_PASS` (App Password Gmail). Kalau keduanya kosong, admin tetap mendapat tautan undangan untuk dibagikan manual.

### Mode SaaS: workspace per pelanggan & masuk dengan Google

- **Workspace** = satu pelanggan/perusahaan. Toko, file, HPP, iklan terikat ke workspace; pengguna hanya melihat workspace-nya sendiri. Nama toko boleh sama di workspace berbeda. Data lama otomatis masuk workspace #1 (nama dari `SA_WS_NAME`, default "Mierakigai") saat database naik versi — tidak perlu migrasi manual.
**Pelanggan berulang** (tab *Pelanggan berulang*, `/api/repeat`, Excel `/api/repeat.xlsx`): analisa transaksi berulang per platform dari order **terjual** (non-batal, non-retur, sudah bayar). Identitas pembeli disimpan di `order_line.buyer` / `buyer_key` (parser ≥ 11): Shopee = `Username (Pembeli)` utuh; TikTok/Tokopedia menyamarkan username & telepon, jadi kuncinya gabungan pola username + penerima + telepon tersamar (bisa sedikit meleset). Akun agregat marketplace (`sipbuyerid`, Shopee SIP) dan order tanpa identitas dilaporkan terpisah, tidak dianggap satu pelanggan. Pelanggan tidak bisa dicocokkan lintas platform → semua angka per channel, "Gabungan" = penjumlahan. Urutan order per pelanggan dihitung dari **semua** data toko lalu dibatasi ke periode: *pelanggan baru* = order pertamanya di periode, *lama* = pernah order sebelum periode, *order ulang* = order ke-2 dst (order terpisah di hari yang sama tetap dihitung). Isi: ringkasan per platform, pelanggan baru vs lama per bulan, distribusi jumlah order, jarak antar order ulang (+ median order ke-1→ke-2), retensi kohort per bulan order pertama, daftar semua pelanggan berulang yang aktif di periode (urut order terbanyak, tabel berhalaman). **Kebiasaan order ulang** (bagian di tab yang sama, `habits` di `/api/repeat`): tiap order ke-2 dst dibandingkan dengan **semua** item yang pernah dibeli pelanggan itu sebelumnya (riwayat dari seluruh data, laporan dibatasi periode) → *produk baru* (ada item yang produknya belum pernah ia beli) > *warna/varian baru, produk sama* > *item sama persis*; order campuran masuk kategori paling "baru". Ditampilkan per platform, per urutan order (ke-2, ke-3, ke-4–5, ke-6+), produk yang paling sering dibeli ulang (sama persis vs varian baru), produk baru yang dibeli pelanggan lama, pasangan "pernah beli X → lalu beli Y", plus kolom kebiasaan per pelanggan di daftar teratas & Excel (4 sheet tambahan). Produk dikenali dari judul listing lewat `analysis.product_names`: judul dipecah pada ` - `/` – `/` | `, prefix brand (segmen pertama ≤ 3 kata yang dipakai ≥ 15% judul, mis. "Eltahj", "KARMEN") dibuang, nama produk = segmen berikutnya — jadi listing yang judulnya diganti/diuji A-B tetap satu produk. Varian = teks variasi marketplace apa adanya (warna/ukuran); Tokopedia tidak punya kolom variasi. **Produk baru dirilis** (`habits.launches`, `analysis.product_launches`, sheet Excel *Produk baru rilis*): produk dianggap baru di bulan M bila ada penjualan di M, tidak ada penjualan di M-1..M-3, data channel itu sudah mencakup M-1, dan ≥ 3 order di bulan M (konstanta `LAUNCH_*`). Pembelinya dihitung dari pelanggan teridentifikasi di bulan rilis + 2 bulan berikutnya (dibatasi periode), satu pelanggan sekali: *orang baru* = pembelian itu adalah order pertamanya di toko, selain itu *pelanggan lama*. Ditampilkan per platform dan per produk (bulan rilis, pembeli, % orang baru vs lama, order, bruto); hanya rilis yang bulannya masuk periode terpilih. File pesanan yang diunggah sebelum parser 11 otomatis diparse ulang dari arsip saat tab ini pertama dibuka (pengunggah/waktu unggah asli dipertahankan); manual untuk semua workspace: `python3 app.py reingest [toko]`.

**Data table di semua tabel daftar** (`dt()` di `static/index.html`, tanpa library): klik judul kolom untuk mengurutkan (angka format Indonesia, %, Rp, dan tanda `–` dikenali; klik lagi membalik, klik ketiga kembali ke urutan asli), kotak *saring tabel*, dan halaman 25/50/100/semua (muncul bila > 25 baris). Dipanggil ulang setelah tiap render; state (urutan, halaman, kata saring) disimpan per id tabel. Baris total (`tr.tot`) tetap di posisinya; tabel Produk hanya diurutkan (baris varian ikut induknya, pencarian tetap lewat `prodFilter`). Tidak dipasang pada tabel laporan per bulan, iklan, kohort, dan tabel dua baris judul.

**Wilayah pembeli** (tab *Wilayah pembeli*, `/api/geo`, Excel `/api/geo.xlsx`, `analysis.geo_customers`): demografi wilayah dari **alamat pengiriman** order terjual (basis sama dengan Pelanggan berulang). Parser ≥ 13 menyimpan `order_line.province` / `city` yang sudah dinormalkan (`parsers.norm_province` / `norm_city`): Shopee menulis `Provinsi` + `Kota/Kabupaten` huruf besar, TikTok menulis `Province` + `Regency and City` campur Indonesia/Inggris dan berubah antar export ("West Java", "Jakarta Raya", "Bekasi City", "South Tangerang", "Kota Administrasi Jakarta Timur") → semua jadi satu ejaan ("Jawa Barat", "DKI Jakarta", "Kota Bekasi", "Tangerang Selatan"); 38 provinsi + alias ada di `parsers.PROVINCES` / `_PROV_ALIAS`. Export TikTok sebelum ±Nov 2025 tidak punya kolom alamat → order itu dilaporkan sebagai *tanpa wilayah* dan tidak masuk analisa. **Kecamatan** (`order_line.district`, parser ≥ 14) dibaca dari kolom `Alamat Pengiriman` Shopee (`parsers.shopee_district`: segmen `…, <KOTA>, <KECAMATAN>, <PROVINSI>, ID, <kodepos>`, hanya bila segmen kota & provinsi cocok dengan kolomnya; export lama yang alamatnya disamarkan → kosong); TikTok/Tokopedia menyamarkan `Districts` → kosong, jadi tabel kecamatan hanya mencerminkan order Shopee dan %-nya dihitung dari order yang punya kecamatan. Kota tanpa jenis dari TikTok lama ("Bogor") digabung ke `Kota …`/`Kab. …` bila di provinsi itu hanya ada satu, selain itu ditandai `(?)`. Isi: sebaran per pulau (`analysis.REGIONS`) dan kawasan (Jabodetabek = DKI + Bogor/Depok/Tangerang/Tangsel/Bekasi kota & kabupaten, `JABODETABEK`; Jawa lainnya; luar Jawa), semua provinsi, 60 kota teratas, dan 100 kecamatan teratas (klik nama kota menyaring kecamatannya; order, % order, bruto, % bruto, qty, pelanggan, rata-rata/order, order per platform, pelanggan beli ≥2× *di periode*), grafik 10 provinsi teratas per platform, komposisi provinsi per bulan (8 teratas + Lainnya, % order atau % bruto), 5 produk favorit per provinsi (10 provinsi teratas, dihitung per baris item dengan nama produk `product_names`), dan matriks produk × provinsi (% order produk per provinsi vs sebaran semua order, dengan indeks). Excel memuat semua provinsi & kota. File pesanan yang diunggah sebelum parser 14 otomatis diparse ulang dari arsip saat tab ini / Pelanggan berulang pertama dibuka (aturan di `db.REPARSE_RULES`); manual: `python3 app.py reingest [toko]`.

**Strategi harga** (tab *Strategi harga*, `/api/pricing`, `analysis.pricing`): satu baris per listing × item HPP × channel dari order terjual di periode — qty, bruto, harga jual rata-rata per unit (bruto/qty), harga coret & % diskon (dari `harga_awal`), HPP per unit, **biaya marketplace %** = 1 − neto/harga produk order-nya (laporan penghasilan, tanpa order refund penuh; dibagi ke baris menurut bruto; bila < 30% bruto produk sudah cair → rata-rata channel, ditandai `*`), dan **% iklan per channel** dari tab Iklan (atribusi `shopee` → Shopee, `tiktok` → TikTok+Tokopedia, `all` → dibagi menurut bruto bulan itu). Juga rentang harga (persentil 5–95), titik harga yang pernah dipakai (dibulatkan 1.000, qty/order/tanggal), riwayat qty & harga per bulan, dan harga item HPP yang sama di channel lain. Rumus laba dihitung di browser supaya asumsi bisa diubah langsung: target laba setelah iklan (% harga), iklan (aktual / angka sendiri / tanpa), pembulatan harga saran, qty minimal. Laba/unit = harga × (1 − marketplace − iklan) − HPP; **harga BEP** = HPP ÷ (1 − marketplace − iklan); **harga target** = HPP ÷ (1 − marketplace − iklan − target); diskon maks = 1 − harga target ÷ harga coret. Status: rugi / di bawah target / sesuai target / ruang promo (margin ≥ target + 10 poin) / tanpa HPP, plus saran teks. Klik baris → simulasi harga baru (laba per unit & total, qty yang dibutuhkan agar laba total sama), tabel titik harga dengan laba per titik, grafik qty + harga per bulan dengan garis BEP & target. Catatan: % iklan adalah rata-rata platform, bukan per produk. **Pisah per channel**: baris tombol di atas tab memilih Shopee / TikTok / Tokopedia / Semua marketplace / channel offline (pilihan diingat per browser). **Channel offline** (consignment & event, `/api/pricing/cfg` GET/POST, kolom `toko.pricing_cfg` JSON, diekspor ke arsip `pricing.json` dan dibaca `migrate.py`) tidak punya data penjualan: dihitung dari master HPP + aturan per channel — **fee bertingkat menurut harga jual per unit** (tingkat pertama yang batasnya ≥ harga; mis. Consignment Yogya Eltahj: ≤ 100.000 → 23%, di atas → 30%), biaya lain % harga, biaya per unit (Rp), biaya tetap per event/periode ÷ estimasi qty, dan harga pembanding (harga rata-rata channel marketplace atau kolom Harga Jual master). Harga per item bisa diisi manual & disimpan (atau diisi otomatis dengan harga target). Harga BEP/target memilih tingkatan fee termurah yang memenuhi target; **zona fee naik** = rentang harga di atas batas tingkatan yang uang bersihnya lebih kecil daripada menjual tepat di batas (Yogya: 100.001–109.999, karena 100.000 × 77% = 110.000 × 70%) — ditandai per item. Menyimpan pengaturan tidak menaikkan versi toko (cache laporan tidak dihitung ulang).

**Tiket & masukan.** Tab *Tiket & masukan* (sidebar, grup Pengaturan): pengguna mengirim laporan masalah / pertanyaan / saran dengan lampiran gambar atau PDF (screenshot bisa langsung di-paste ke kolom isi; maks. 5 file × 8 MB per pesan, jenis file dicek dari isinya). Tiket hanya terlihat oleh anggota workspace pembuatnya; superadmin melihat semua tiket dan balasannya tampil sebagai *Tim Sales Akrual* (status → *dijawab*; balasan pengguna → *terbuka*; pengguna bisa menandai *selesai*). Lampiran disimpan di `<SA_DATA_DIR>/_tiket/<id>/` (ikut backup arsip). Email pemberitahuan: tiket/balasan baru → `SA_TICKET_NOTIFY` (default `SA_MAIL_REPLY_TO`), balasan tim → email pembuat tiket. Tautan `/?tiket=<id>` membuka tiket langsung. CLI di server: `python3 app.py tiket` (daftar), `tiket <id>` (isi + path lampiran), `tiket-balas <id> <teks>`, `tiket-status <id> open|answered|closed`. Tambah `--json` untuk keluaran mesin. **Bot otomatis** `deploy/tiket-bot.sh` (cron tiap 5 menit): tiket *open* yang pesan terakhirnya dari pengguna dijawab oleh Claude Code headless (`claude -p`, model `SA_BOT_MODEL`, default sonnet) yang membaca isi tiket, lampiran, dan kode (hanya baca), lalu diposting sebagai *Tim Sales Akrual (asisten otomatis)* → status *dijawab*; penanda `data/_tiket/<id>/.bot-last-msg` mencegah jawaban ganda. `--dry-run` mencetak tanpa memposting, `--id N` memaksa satu tiket, `SA_BOT_OFF=1` mematikan. Log: `/var/log/sales-akrual-tiket-bot.log`.

- **Masuk vs Daftar** terpisah. `/login` hanya untuk akun yang sudah ada (email Google yang belum terdaftar diarahkan ke `/daftar`). `/daftar` → *Daftar dengan Google* → form data diri (nama, WhatsApp, nama bisnis, kota, setuju ketentuan) → workspace baru (nama = nama bisnis), pendaftar jadi admin-nya, data diri tersimpan di tabel `customer`. Email yang **diundang** (tab Data & file → Anggota → *Undang lewat Google*) → langsung jadi anggota workspace pengundang tanpa form. Login username+password tetap ada (admin bisa membuat akun tanpa Google).
- **Superadmin** (akun `SA_SUPERADMIN`, default = `SA_ADMIN_USER`, di workspace #1) punya tab **Workspace**: daftar semua pendaftar (nama, email, WhatsApp, bisnis, kota, jumlah anggota/toko/file, upload terakhir), cari, unduh Excel, nonaktifkan/aktifkan (anggota workspace nonaktif tidak bisa masuk), hapus permanen.
- Setup Google: buat project di [Google Cloud Console](https://console.cloud.google.com/apis/credentials) → OAuth consent screen (External, publish) → Credentials → OAuth client ID (Web application) → Authorized redirect URI `https://<domain>/auth/google/callback`. Isi `SA_GOOGLE_CLIENT_ID`, `SA_GOOGLE_CLIENT_SECRET`, `SA_BASE_URL=https://<domain>` di `.env`, lalu `docker compose up -d`. Tanpa ketiganya tombol Google tidak tampil.
- Arsip file mentah: workspace #1 tetap di `data/<toko>/`; workspace lain di `data/_ws/<id>/<toko>/` (ikut di-backup `deploy/backup-arsip.sh`).
- Tes: `python3 tests/test_workspace.py` (SQLite sementara; sign-up Google disimulasikan tanpa akses internet).

### Deploy pertama kali (Ubuntu/Debian VPS, 2 GB RAM cukup)

```bash
# 1. di VPS: Docker
curl -fsSL https://get.docker.com | sh

# 2. ambil kode (repo private → login gh/SSH dulu, atau scp folder ini)
git clone git@github.com:farras-mierakigai/sales-akrual.git && cd sales-akrual

# 3. konfigurasi
cp .env.example .env && nano .env      # SA_DOMAIN (DNS A record → IP VPS), SA_DB_PASS, SA_ADMIN_USER, SA_ADMIN_PASS

# 4. jalankan (build ±2 menit): Postgres + app + Caddy
docker compose up -d --build
docker compose logs -f app             # tunggu "Uvicorn running"
```

Buka `https://<SA_DOMAIN>` → login admin → tab **Data & file → Pengguna** untuk membuat akun tim. Tanpa domain: `SA_DOMAIN=:80` lalu buka `http://<IP-VPS>` (tanpa HTTPS — password & data toko lewat jalur polos, hanya untuk uji coba).

### Arsip data = repo git sendiri

Folder `data/` adalah clone repo private **`farras-mierakigai/sales-akrual-data`** (file export per toko + `hpp.json`/`hpp_map.json`/`ads.json`, ditulis otomatis oleh app tiap HPP/iklan disimpan). Database dibangun ulang dari arsip ini dengan `migrate.py`, jadi repo itu = backup lengkap + riwayatnya.

```bash
# di VPS, sebelum docker compose up: ambil arsip (repo private → butuh token/deploy key GitHub)
git clone https://github.com/farras-mierakigai/sales-akrual-data.git data
docker compose exec app python3 migrate.py          # parse semua arsip ke Postgres (±5 menit untuk 150 file)

# backup otomatis: commit + push arsip tiap malam (upload tim lewat app masuk ke data/<toko>/)
deploy/backup-arsip.sh                              # manual
crontab -e  →  30 2 * * * /home/<user>/sales-akrual/deploy/backup-arsip.sh >> /home/<user>/backup-arsip.log 2>&1
```

### Backup database

Arsip file hanya bisa membangun ulang baris order/penghasilan; akun, workspace, data pelanggan, HPP manual, dan iklan **hanya ada di Postgres**. `deploy/backup-db.sh` membuat `pg_dump` terkompresi ke `/opt/backups/sales-<tanggal>.sql.gz` (ubah lewat `SA_BACKUP_DIR`) dan menyimpan 14 hari terakhir (`SA_BACKUP_KEEP_DAYS`). Jadwalkan tiap malam sebelum backup arsip:

```bash
crontab -e  →  15 2 * * * /opt/sales-akrual/deploy/backup-db.sh >> /var/log/sales-akrual-backup.log 2>&1
# pulihkan ke database kosong:
gunzip -c /opt/backups/sales-2026-10-23-0215.sql.gz | docker compose exec -T db psql -U sales -d sales
```

Di Mac, `data/` juga clone repo yang sama: `git -C data pull` sebelum kerja, `deploy/backup-arsip.sh` setelah nambah file. Alternatif tanpa git: `deploy/sync-data.sh user@ip-vps` (rsync Mac → VPS).

### Operasional

```bash
docker compose exec app python3 app.py users                 # daftar pengguna
docker compose exec app python3 app.py adduser rina          # tambah user (tanya password)
docker compose exec app python3 app.py adduser budi --admin  # tambah admin
docker compose exec app python3 app.py passwd farras         # reset password (lupa password admin)
git pull && docker compose up -d --build                     # update kode
docker compose exec app python3 migrate.py                   # parse ulang arsip kalau parsers.py berubah
docker compose exec -T db pg_dump -U sales sales | gzip > backup-$(date +%F).sql.gz   # backup database
tar czf arsip-$(date +%F).tgz data/                          # backup arsip file export
```

Developer: `ssh -L 5432:127.0.0.1:5432 user@ip-vps` lalu sambungkan ke `postgresql://sales:<SA_DB_PASS>@localhost:5432/sales`. Catatan: satu proses app (cache hasil baca di memori); kalau tim serentak klik Hitung di toko berbeda, antri sebentar — normal. Firewall VPS: buka hanya 22, 80, 443.

## Alur pakai

1. Tab **Data & file** → buat toko (mis. `Eltahj`). Satu toko = satu folder `data/<toko>/`. Export Shopee tidak mencantumkan nama toko, jadi pisahkan sendiri.
2. Masukkan file: drag-drop, atau **Scan folder** (default `~/Downloads`) → centang → salin ke toko. Kolom *petunjuk toko* = brand terbanyak di nama produk / username penjual.
3. Klik **Hitung**. Filter: platform (gabungan / Shopee / TikTok / Tokopedia), rentang bulan.
4. **⬇ Excel laporan** → file `Laporan Penjualan AKRUAL <toko>.xlsx` (sheet Gabungan / Shopee / TikTok / Tokopedia, format sama dengan laporan Jan–Jun 2026).

## File yang dikenali (deteksi dari isi, bukan nama)

| Platform | File | Dipakai untuk |
|---|---|---|
| Shopee | `Order.all.*.xlsx` (Pesanan → Export) | pesanan, status, batal, bruto (kolom *Subtotal Pesanan*; export lama ≤ Apr 2026 pakai *Total Harga Produk*) |
| Shopee | `Income.*.xlsx` (Keuangan → Saldo → Laporan Penghasilan) | potongan per order, refund, dana diterima; format baru (sheet *Penghasilan*) maupun lama (sheet *Income*, 1 baris per order) |
| TikTok/Tokopedia | `Semua pesanan-*.csv` atau `.xlsx` | pesanan, status, batal, bruto; kolom *Purchase Channel* memisahkan Tokopedia. CSV yang sebagian rusak (byte NUL) tetap dibaca baris utuhnya; yang rusak total ditandai **FILE RUSAK** |
| TikTok/Tokopedia | `income_*.xlsx` (Keuangan → Laporan) | potongan per order, refund, settlement; header Inggris 2025 (*TikTok Shop commission fee*, *Flat fee*, *Dynamic Commission*), Inggris 2026, maupun Indonesia |
| TikTok | `Onhold-unsettled-*.xlsx` (Keuangan → Belum dibayar) | opsional: estimasi resmi dana per order yang belum cair |

Periode file boleh tumpang-tindih: baris yang sama diambil dari file yang paling baru (status paling mutakhir). File diparse sekali saat upload dan hasilnya disimpan di database.

## Definisi angka

- **Nilai pesanan masuk** = semua order (termasuk batal) ≈ angka dashboard.
- **Peredaran bruto** = nilai produk setelah diskon penjual, order non-batal dan non-retur, per bulan order. **Retur penuh** = order yang di laporan penghasilan refund-nya ≥ 99% harga produk → dikeluarkan dari bruto walau status pesanan bukan batal (aturan Farras 2026-10-08); refund-nya tidak masuk baris refund (sudah keluar dari bruto). Shopee = `Subtotal Pesanan` (aturan tim, jangan kurangi *Diskon Dari Penjual* lagi). TikTok = `SKU Subtotal Before Discount − SKU Seller Discount` (= subtotal setelah diskon penjual di laporan penghasilan; diskon platform ditanggung TikTok, bukan pengurang). Status *Belum bayar* tidak dihitung.
- **Potongan marketplace** = kolom biaya di laporan penghasilan, dijumlah per order lalu diakui di bulan order (bukan bulan cair). Shopee: admin, proses pesanan, gratis ongkir XTRA, layanan, komisi AMS, promosi lain, lainnya, PPh 22 (+ baris ongkir net & voucher penjual sebagai penambah/pengurang dana). TikTok: komisi platform, komisi dinamis, pemrosesan, afiliasi, ongkir net, PPh 22, lainnya.
- **Neto / dana diterima** = *Total Penghasilan* (Shopee) / *Jumlah penyelesaian pembayaran* (TikTok) per order.
- **Settle %** = porsi bruto yang order-nya sudah muncul di laporan penghasilan. Di bawah 100% berarti potongan/refund/neto bulan itu masih parsial → upload laporan penghasilan periode berikutnya.
- **Taksiran dana akan cair** = untuk order terjual yang belum ada di laporan penghasilan: bruto × rasio neto/bruto-settle order yang sudah cair (per platform & bulan order; fallback rasio semua bulan bila < 30 order cair). TikTok memakai estimasi resmi per order dari file Onhold-unsettled bila ada. **Neto proyeksi** = neto + taksiran. Tabel "Order belum cair per status" memecahnya per status pesanan dan menandai status berisiko.
- **Penyesuaian non-order TikTok** (pembayaran GMV untuk iklan, penggantian logistik) ditampilkan terpisah per bulan cair, tidak masuk akrual penjualan.
- **Cek silang**: bruto per order dari file pesanan dibandingkan dengan *harga produk* di laporan penghasilan — harus cocok persis.

## HPP & laba (tab HPP & Laba)

- Master HPP per toko: impor dari link Google Sheet (export xlsx; link harus bisa dibuka siapa saja) atau upload xlsx/csv dengan kolom **Nama Produk** + **HPP** (opsional Pembulatan, Harga Jual). Disimpan di tabel `hpp_item`; pilih kolom HPP presisi atau Pembulatan.
- Pemetaan listing marketplace → item HPP: pertama lewat **kode SKU** listing = kolom *Kode* master (alias dipisah `/`, bundle `A+B` = jumlah komponen), lalu override manual per listing/SKU, lalu otomatis lewat nama model (token inti pertama, mis. Runa/Rumi/Nami); nama model yang unik di sheet dicocokkan longgar, yang dipakai beberapa item (mis. Aeri …) butuh kecocokan ≥ 75% token. Override manual disimpan di tabel `hpp_map`.
- Angka: **HPP produk terjual** = Σ qty × HPP (order non-batal non-retur, hanya qty yang punya HPP; cakupan ditampilkan), **Gross profit** = bruto − HPP, **GPM** = GP / bruto, **Laba setelah marketplace** = neto proyeksi − HPP (sebelum iklan & opex). Ada di tile, tab Per bulan, tab Produk (per listing), dan Excel.

## Audit (tab Audit)

1. **Kelengkapan per bulan** — hari tanpa order (export tidak menutup bulan), bulan yang hanya punya laporan penghasilan tanpa file pesanan, settle %.
2. **Rekonsiliasi vs total resmi** — per file laporan penghasilan: angka di sheet ringkasan resmi platform (Shopee *Summary*: harga asli produk, refund, biaya admin/proses/XTRA/AMS, PPh 22, total dilepas; TikTok *Laporan/Reports*: settlement, subtotal, refund, total biaya, komisi, dinamis, proses, ongkir, PPh) dibandingkan jumlah rincian per order yang dibaca app. Selisih kecil bisa berasal dari platform sendiri (order ada di ringkasan tapi tidak di rincian).
3. **Temuan per order** — ada di laporan penghasilan tapi tidak di file pesanan; terjual >30 hari belum settle; retur penuh (dana dikembalikan penuh, otomatis keluar dari bruto); neto negatif; potongan >50%/negatif; batal tapi ada dana; status berubah antar export; bruto ≠ harga produk; terjual Rp 0; tanggal kosong; order ID lintas platform.
4. **Jejak order** — cari satu order ID: semua baris sumber di tiap file + cara dihitungnya.

Semua bisa diunduh sebagai `Audit Data Penjualan <toko>.xlsx` (sheet per temuan).

## Struktur

- `parsers.py` — deteksi & parsing 4 format → DataFrame kanonis
- `analysis.py` — dedup, agregasi per bulan, breakdown produk/status/bayar, export Excel
- `hpp.py` — master HPP per toko, impor sheet, pencocokan listing → item, gross profit
- `audit.py` — kelengkapan, rekonsiliasi vs ringkasan resmi, temuan per order, jejak order, export audit
- `db.py` — skema & akses database (SQLAlchemy): ingest file → tabel, baca tabel → DataFrame kanonis, HPP, iklan, pengguna
- `migrate.py` — isi/parse ulang database dari arsip `data/<toko>/`
- `app.py` — FastAPI (upload, scan folder [lokal], summary, export, login & pengguna, CLI `adduser`/`passwd`/`users`)
- `auth.py` — akun & sesi mode server (PBKDF2 + cookie HMAC)
- `static/index.html` — UI (palet website Mierakigai); `static/login.html` — halaman masuk
- `Dockerfile`, `docker-compose.yml`, `deploy/Caddyfile`, `.env.example`, `deploy/sync-data.sh`, `deploy/backup-arsip.sh` — deploy ke VPS & backup arsip ke git
- `data/` — arsip data (repo git terpisah `sales-akrual-data`, di-ignore di repo ini)
