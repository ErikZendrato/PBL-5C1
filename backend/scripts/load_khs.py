"""Memuat data KHS bersih ke Supabase (tanpa pandas/NumPy, hanya modul bawaan Python).

File CSV boleh berupa khs_bersih.csv maupun dataset_prediksi_IP_dan_IPK_v3.csv. Kolom nama
dipakai sebagai nama mahasiswa bila ada (kalau tidak ada, namanya "Mahasiswa <NIM>").
Kolom nilai_angka dan bobot diabaikan: bobot dihitung database dari tabel grade_scale.

Pemakaian (dari folder backend, venv aktif):
    python scripts/load_khs.py data/dataset_prediksi_IP_dan_IPK_v3.csv --dry-run      # hanya memeriksa file
    python scripts/load_khs.py data/dataset_prediksi_IP_dan_IPK_v3.csv                # memuat semuanya
    python scripts/load_khs.py data/dataset_prediksi_IP_dan_IPK_v3.csv --hanya-nama   # hanya memperbarui nama

Syarat: file SQL 003_khs.sql sudah dijalankan di Supabase.
Aman dijalankan ulang: data yang sudah ada tidak digandakan, nilai yang sudah final tidak diubah.

Yang dilakukan:
1. Program studi TRPL.
2. Semester kalender (2020-1 ... 2026-1) dari kolom kode_semester.
3. Mata kuliah terstandar (SKS utama, semester kurikulum).
4. Mahasiswa (NIM, nama bila ada di CSV, angkatan). Nama yang sudah ada tidak ditimpa
   oleh nama bawaan "Mahasiswa <NIM>" jika CSV tidak memuat kolom nama.
5. KRS dengan SKS per baris, dan nilai (langsung final).
6. IP dan IPK dihitung oleh database, semester demi semester.
"""
import csv
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

PROGRAM = {"code": "TRPL", "name": "Teknologi Rekayasa Perangkat Lunak"}
REQUIRED = ["nim", "angkatan", "kode_semester", "kode_mk", "nama_mk", "semester_mk", "sks", "nilai_huruf"]


def read_clean(path: str):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
        if missing:
            sys.exit(f"Kolom tidak ditemukan di CSV: {missing}")
        rows = []
        for i, r in enumerate(reader, start=2):
            try:
                rows.append({
                    "nim": r["nim"].strip(), "angkatan": int(r["angkatan"]), "nama_mhs": (r.get("nama") or "").strip(),
                    "term": r["kode_semester"].strip(), "kode": r["kode_mk"].strip(), "nama": r["nama_mk"].strip(),
                    "smt": int(r["semester_mk"]), "sks": int(r["sks"]),
                    "sks_utama": int(r["sks_utama"]) if r.get("sks_utama") else None,
                    "huruf": r["nilai_huruf"].strip().upper() or None,
                })
            except (ValueError, KeyError) as e:
                sys.exit(f"Baris {i} tidak valid: {e}")
    if not rows:
        sys.exit("CSV kosong.")
    # SKS utama per mata kuliah: dari kolom sks_utama bila ada, jika tidak pakai SKS yang paling sering muncul
    freq = {}
    for r in rows:
        freq.setdefault(r["kode"], {}).setdefault(r["sks"], 0)
        freq[r["kode"]][r["sks"]] += 1
    for r in rows:
        if r["sks_utama"] is None:
            r["sks_utama"] = max(freq[r["kode"]], key=freq[r["kode"]].get)
    return rows


def term_payload(term_codes):
    """'2023-1' -> semester ganjil tahun akademik 2023/2024. Urutan kronologis dari tahun terkecil."""
    ymin = min(int(t.split("-")[0]) for t in term_codes)
    out = []
    for code in sorted(term_codes):
        y, t = (int(x) for x in code.split("-"))
        out.append({"code": code, "academic_year": f"{y}/{y + 1}", "term": t,
                    "sort_order": (y - ymin) * 2 + t, "is_active": False})
    out[-1]["is_active"] = True  # semester terakhir = semester berjalan
    return out


def summarize(rows):
    students = {r["nim"] for r in rows}
    courses = {r["kode"] for r in rows}
    graded = sum(1 for r in rows if r["huruf"])
    return (f"Baris: {len(rows)} | mahasiswa: {len(students)} | mata kuliah: {len(courses)} | "
            f"bernilai: {graded} | KRS tanpa nilai: {len(rows) - graded}")


def chunked(lst, n=500):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]


def bersihkan_audit(db, t0):
    """Hapus catatan audit yang dibuat otomatis oleh proses impor ini (bukan aktivitas pengguna)."""
    db.table("audit_logs").delete().gte("created_at", t0).in_("table_name", ["students", "course_grades"]).execute()


def main(path: str, dry_run: bool, hanya_nama: bool = False):
    rows = read_clean(path)
    terms = term_payload({r["term"] for r in rows})
    print(summarize(rows), flush=True)
    print(f"Semester: {terms[0]['code']} sampai {terms[-1]['code']} ({len(terms)} semester, "
          f"aktif: {terms[-1]['code']})", flush=True)
    if dry_run:
        print("Dry run selesai. Tidak ada data yang ditulis.")
        return

    from app.db import get_db
    from app.utils import fetch_all

    db = get_db()
    t0 = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    try:
        db.table("enrollments").select("credits").limit(1).execute()
        db.table("courses").select("curriculum_semester").limit(1).execute()
    except Exception:
        sys.exit("Kolom baru belum ada di database. Jalankan 003_khs.sql di SQL Editor Supabase dulu.")

    letters = {g["letter"] for g in fetch_all("grade_scale", "letter")}
    unknown = {r["huruf"] for r in rows if r["huruf"]} - letters
    if unknown:
        sys.exit(f"Nilai huruf tidak ada di tabel grade_scale: {sorted(unknown)}")

    # 1. Program studi
    db.table("academic_programs").upsert([PROGRAM], on_conflict="code").execute()
    prog = {p["code"]: p["id"] for p in fetch_all("academic_programs", "id,code")}[PROGRAM["code"]]

    # 2. Semester
    db.table("semesters").upsert(terms, on_conflict="code").execute()
    sem = {s["code"]: s["id"] for s in fetch_all("semesters", "id,code")}

    # 3. Mata kuliah
    courses = {}
    for r in rows:
        courses.setdefault(r["kode"], {"code": r["kode"], "name": r["nama"], "credits": r["sks_utama"],
                                       "program_id": prog, "curriculum_semester": r["smt"]})
    db.table("courses").upsert(list(courses.values()), on_conflict="code").execute()
    crs = {c["code"]: c["id"] for c in fetch_all("courses", "id,code")}
    print(f"Mata kuliah: {len(courses)}", flush=True)

    # 4. Mahasiswa. Nama dari kolom nama; tanpa kolom itu dipakai "Mahasiswa <NIM>" (hanya untuk
    #    mahasiswa baru, nama yang sudah tersimpan tidak ditimpa).
    names, entry = {}, {}
    for r in rows:
        names.setdefault(r["nim"], r["nama_mhs"])
        entry.setdefault(r["nim"], r["angkatan"])
    existing = {s["student_number"] for s in fetch_all("students", "student_number")}
    studs = []
    for nim in sorted(names):
        if not names[nim] and nim in existing:
            continue
        studs.append({"student_number": nim, "full_name": names[nim] or f"Mahasiswa {nim}",
                      "program_id": prog, "entry_year": entry[nim]})
    for part in chunked(studs):
        db.table("students").upsert(part, on_conflict="student_number").execute()
    sid = {s["student_number"]: s["id"] for s in fetch_all("students", "id,student_number")}
    n_named = sum(1 for nim in names if names[nim])
    print(f"Mahasiswa: {len(names)} ({n_named} dengan nama dari CSV)", flush=True)
    if hanya_nama:
        bersihkan_audit(db, t0)
        print("Selesai. Hanya nama mahasiswa yang diperbarui.")
        return

    # 5a. KRS dengan SKS per baris
    enr = [{"student_id": sid[r["nim"]], "course_id": crs[r["kode"]], "semester_id": sem[r["term"]],
            "credits": r["sks"]} for r in rows]
    done = 0
    for part in chunked(enr):
        db.table("enrollments").upsert(part, on_conflict="student_id,course_id,semester_id").execute()
        done += len(part)
        print(f"KRS: {done}/{len(enr)}", flush=True)
    eid = {(e["student_id"], e["course_id"], e["semester_id"]): e["id"]
           for e in fetch_all("enrollments", "id,student_id,course_id,semester_id")}

    # 5b. Nilai (langsung final). Yang sudah punya nilai dilewati, jadi aman diulang.
    have = {g["enrollment_id"] for g in fetch_all("course_grades", "enrollment_id")}
    now = datetime.now(timezone.utc).isoformat()
    grades = []
    for r in rows:
        if not r["huruf"]:
            continue
        e = eid[(sid[r["nim"]], crs[r["kode"]], sem[r["term"]])]
        if e not in have:
            grades.append({"enrollment_id": e, "letter": r["huruf"], "status": "final", "finalized_at": now})
    done = 0
    for part in chunked(grades):
        db.table("course_grades").insert(part).execute()
        done += len(part)
        print(f"Nilai: {done}/{len(grades)}", flush=True)

    # 6. Hitung IP dan IPK, urut dari semester paling awal
    total = 0
    for t in terms:
        n = db.rpc("compute_semester_records", {"p_semester_id": sem[t["code"]]}).execute().data or 0
        total += n
        print(f"IP dihitung {t['code']}: {n} mahasiswa", flush=True)

    # 7. Bersihkan catatan audit yang dibuat otomatis oleh proses impor ini
    bersihkan_audit(db, t0)
    print(f"Selesai. {len(names)} mahasiswa, {len(enr)} KRS, {len(grades)} nilai baru, "
          f"{total} catatan IP/IPK dihitung. Catatan audit impor dibersihkan.")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit("Pemakaian: python scripts/load_khs.py data/khs_bersih.csv [--dry-run]")
    main(args[0], "--dry-run" in sys.argv, "--hanya-nama" in sys.argv)