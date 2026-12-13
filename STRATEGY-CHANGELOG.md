# Longtail Scout — Strategy changelog

Aturan: perubahan parameter apa pun = strategy version baru + config hash baru.
Histori lama TIDAK PERNAH ditulis ulang — ledger versi lama diarsipkan utuh
di `scout/state/archive-<version>/`.

## v1.0.0 — 11 Des 2026 01:35 WIB (frozen oleh tim build)
- min_score 70, entry $100, maks 10 posisi, maks 2 baru/siklus, TP 1.25x,
  SL 0.90x, max hold 48 jam, cooldown 24 jam, slippage 0.5%, fee 0.3%,
  min likuiditas $50.000.
- Hasil: 1 siklus live (cycle 202612101835), 185 kandidat, skor maks 59.02,
  0 trade (semua < 70), cash $10.000, 185 event SKIP.
- Arsip: `scout/state/archive-v1.0.0/` (ledger.db, ledger.json,
  ledger-export.json, decisions.jsonl).

## v1.1.0 — 11 Des 2026 01:43 WIB (diputuskan Muse atas delegasi el)
- min_score 70 -> 50. Alasan: 70 diambil dari contoh hipotetis Mbud
  (token kuat = 76.94) sebelum ada data live. Siklus live pertama:
  skor maks 59.02, token bersih teratas 52.76 (FARTCOIN) — threshold 70
  praktis = tidak pernah trade, ledger kosong sampai submit.
  50 tetap ketat (hanya ~1% teratas lolos; semua risk flag tetap
  memblokir), tapi agen bisa bertindak dan ledger terisi sebelum
  submit 15 Des. Risiko per trade tetap $100 virtual, TP/SL + maks
  10 posisi membatasi downside.
- Verifikasi run pertama v1.1.0 (cycle 202612101842): 184 kandidat,
  FARTCOIN dibuka (skor 53.11, tanpa flag, entry $0.05758, qty 1722.75,
  TP $0.07198, SL $0.05183, max hold 12 Des 18:42 UTC), cash $9.900,
  equity $9.999,20, unrealized -$0,80, 184 event.
- config_hash: e4964912e8db0110cb5a0d457fbc388c156d140be121a85a9b07ea4a88079f8e
