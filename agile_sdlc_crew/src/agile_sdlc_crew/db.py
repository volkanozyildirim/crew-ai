"""MySQL job queue ve step logging."""

import logging
import os
import json
from datetime import datetime
from contextlib import contextmanager

import pymysql
import pymysql.cursors

log = logging.getLogger("pipeline")


DB_CONFIG = {
    "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
    "port": int(os.environ.get("MYSQL_PORT", 3306)),
    "user": os.environ.get("MYSQL_USER", "root"),
    "password": os.environ.get("MYSQL_PASSWORD", ""),
    "database": os.environ.get("MYSQL_DATABASE", "agile_sdlc_crew"),
    "charset": "utf8mb4",
    "cursorclass": pymysql.cursors.DictCursor,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INT AUTO_INCREMENT PRIMARY KEY,
    work_item_id VARCHAR(20) NOT NULL,
    wi_title VARCHAR(255) DEFAULT '',
    status ENUM('queued','running','completed','failed','needs_human','needs_info') DEFAULT 'queued',
    use_hal TINYINT(1) DEFAULT 1,
    repo_name VARCHAR(100) DEFAULT '',
    branch_name VARCHAR(100) DEFAULT '',
    pr_id VARCHAR(20) DEFAULT '',
    pr_url VARCHAR(500) DEFAULT '',
    current_step VARCHAR(100) DEFAULT '',
    error_message TEXT,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    INDEX idx_status (status),
    INDEX idx_wi (work_item_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS job_steps (
    id INT AUTO_INCREMENT PRIMARY KEY,
    job_id INT NOT NULL,
    step_key VARCHAR(50) NOT NULL,
    step_name VARCHAR(100) NOT NULL,
    status ENUM('pending','running','completed','failed','skipped') DEFAULT 'pending',
    agent VARCHAR(50) DEFAULT '',
    output LONGTEXT,
    error_message TEXT,
    started_at DATETIME NULL,
    finished_at DATETIME NULL,
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE,
    INDEX idx_job (job_id)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS llm_calls (
    id INT AUTO_INCREMENT PRIMARY KEY,
    job_id INT NULL,
    step_key VARCHAR(50) DEFAULT '',
    agent VARCHAR(50) DEFAULT '',
    model VARCHAR(60) DEFAULT '',
    provider VARCHAR(30) DEFAULT '',
    turns INT DEFAULT 0,
    tool_calls INT DEFAULT 0,
    cost_usd DECIMAL(12,6) DEFAULT 0,
    duration_ms INT DEFAULT 0,
    input_tokens INT DEFAULT 0,
    output_tokens INT DEFAULT 0,
    cache_read_tokens INT DEFAULT 0,
    cache_creation_tokens INT DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_job (job_id),
    INDEX idx_job_agent (job_id, agent)
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS quality_items (
    id INT AUTO_INCREMENT PRIMARY KEY,
    fingerprint VARCHAR(512) NOT NULL,
    source VARCHAR(32) NOT NULL,
    repo VARCHAR(128) DEFAULT '',
    story_id INT NULL,
    wi_id INT NULL,
    job_id INT NULL,
    sp DECIMAL(4,1) DEFAULT 0,
    score DOUBLE DEFAULT 0,
    needs_human TINYINT(1) DEFAULT 0,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_fp (fingerprint(191)),
    INDEX idx_wi (wi_id)
) ENGINE=InnoDB;
"""

STEP_DEFINITIONS = [
    ("kickoff_meeting_task", "Kickoff Toplantısı", "scrum_master"),
    ("requirements_analysis_task", "İş Analizi", "business_analyst"),
    ("discover_repos_task", "Repo Keşfetme", "software_architect"),
    ("dependency_analysis_task", "Bağımlılık Analizi", "software_architect"),
    ("technical_design_task", "Teknik Tasarım", "software_architect"),
    ("create_branch_task", "Branch Oluşturma", "senior_developer"),
    ("implement_change_task", "Kod Yazma & Push", "senior_developer"),
    ("create_pr_task", "PR Oluşturma", "senior_developer"),
    ("review_pr_task", "Kod İnceleme", "code_reviewer"),
    ("pr_build_gate", "PR Test Build", "senior_developer"),
    ("test_planning_task", "Test Planlama", "qa_engineer"),
    ("uat_task", "UAT Doğrulama", "uat_specialist"),
    ("completion_report_task", "Tamamlanma Raporu", "scrum_master"),
]


@contextmanager
def get_conn():
    conn = pymysql.connect(**DB_CONFIG)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """Tablolari olustur + idempotent migration'lar."""
    with get_conn() as conn:
        cur = conn.cursor()
        for stmt in SCHEMA.split(";"):
            stmt = stmt.strip()
            if stmt:
                cur.execute(stmt)

        # Kickoff debug akisi icin eklenen kolonlar — INFORMATION_SCHEMA
        # ile yoklayip yoksa ekle (eski DB'ler icin idempotent).
        # Mevcut kurulumlarda jobs.status ENUM'una 'needs_human' ekle (idempotent).
        # 'failed' DEGIL: pipeline kullanilabilir is uretip kendi kapisini
        # gecemediginde kullanilir — PR acik kalir, sayimlarda basarisiz gorunmez.
        # quality_items.source ENUM('sonar','newrelic') idi: yeni kaynak (manual,
        # sonar_smell…) insert'i hata verip yalnız warning'e düşüyordu, geçmiş kaybolurdu.
        try:
            cur.execute("SHOW COLUMNS FROM quality_items LIKE 'source'")
            _qrow = cur.fetchone()
            if _qrow and "enum" in (_qrow.get("Type") or "").lower():
                cur.execute("ALTER TABLE quality_items MODIFY source VARCHAR(32) NOT NULL")
        except Exception:
            pass
        try:
            cur.execute("SHOW COLUMNS FROM jobs LIKE 'status'")
            _row = cur.fetchone()
            _typ = (_row.get("Type") or "") if _row else ""
            if _row and ("needs_human" not in _typ or "needs_info" not in _typ):
                cur.execute(
                    "ALTER TABLE jobs MODIFY status "
                    "ENUM('queued','running','completed','failed','needs_human','needs_info') "
                    "DEFAULT 'queued'"
                )
                log.info("jobs.status ENUM'una 'needs_human'/'needs_info' eklendi")
        except Exception as e:
            log.warning(f"jobs.status ENUM guncellenemedi (atlaniyor): {e}")

        _ensure_column(cur, "jobs", "kickoff_only", "TINYINT(1) DEFAULT 0")
        _ensure_column(cur, "jobs", "kickoff_feedback", "TEXT")
        _ensure_column(cur, "jobs", "kickoff_approved", "TINYINT(1) DEFAULT 0")
        _ensure_column(cur, "jobs", "parent_job_id", "INT NULL")
        # Dry-run: development stays local; no push, no PR, no review
        _ensure_column(cur, "jobs", "dry_run", "TINYINT(1) DEFAULT 0")
        # Maliyet & arac-cagri muhasebesi (denormalize toplamlar)
        _ensure_column(cur, "jobs", "total_cost_usd", "DECIMAL(12,6) DEFAULT 0")
        _ensure_column(cur, "jobs", "total_llm_calls", "INT DEFAULT 0")
        _ensure_column(cur, "jobs", "total_tool_calls", "INT DEFAULT 0")
        _ensure_column(cur, "jobs", "total_turns", "INT DEFAULT 0")
        _ensure_column(cur, "jobs", "estimate_sp", "TINYINT NULL")
        _ensure_column(cur, "jobs", "job_kind", "VARCHAR(20) NOT NULL DEFAULT 'pipeline'")
        # WI yaşam döngüsü: kuyruğa alınırken WI In Progress'e taşınır; sorun
        # olursa dönülecek durum burada (NULL = henüz işaretlenmedi).
        _ensure_column(cur, "jobs", "wi_state_before", "VARCHAR(64) NULL")
        # İşin onaylanmış kapsamı (araç düzeltmesi: dil/repo/kural × dosya) — WI açıklaması değil
        _ensure_column(cur, "jobs", "job_payload", "TEXT NULL")
        _ensure_column(cur, "job_steps", "cost_usd", "DECIMAL(12,6) DEFAULT 0")
        _ensure_column(cur, "job_steps", "tool_calls", "INT DEFAULT 0")
        _ensure_column(cur, "job_steps", "turns", "INT DEFAULT 0")
        # Token muhasebesi (claude -p result.usage'dan)
        # Cagrinin nasil bittigi. Bos = normal; 'error_max_budget_usd' =
        # CREW_CLI_CALL_MAX_USD cap'i kesti → para harcandi, cikti KAYIP.
        _ensure_column(cur, "llm_calls", "stop_reason", "VARCHAR(40) NOT NULL DEFAULT ''")
        _ensure_column(cur, "jobs", "total_input_tokens", "BIGINT DEFAULT 0")
        _ensure_column(cur, "jobs", "total_output_tokens", "BIGINT DEFAULT 0")
        for _c in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
            _ensure_column(cur, "llm_calls", _c, "INT DEFAULT 0")


def _ensure_column(cur, table: str, column: str, ddl: str):
    """Bir kolonu yoksa ekler (idempotent ALTER TABLE)."""
    cur.execute(
        "SELECT COUNT(*) AS c FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table, column),
    )
    row = cur.fetchone()
    exists = bool(row and (row.get("c") if isinstance(row, dict) else row[0]))
    if not exists:
        cur.execute(f"ALTER TABLE `{table}` ADD COLUMN `{column}` {ddl}")


def create_job(
    work_item_id: str,
    use_hal: bool = True,
    wi_title: str = "",
    *,
    kickoff_only: bool = False,
    kickoff_feedback: str = "",
    parent_job_id: int | None = None,
    dry_run: bool = False,
    job_kind: str = "pipeline",
    job_payload: str = "",
) -> int:
    """Create a new job, add step rows, return job_id.

    kickoff_only=True stops pipeline after step0 (debug flow).
    dry_run=True keeps development local — no push, no PR, no review.
    """
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO jobs (work_item_id, use_hal, wi_title, kickoff_only, "
            "kickoff_feedback, parent_job_id, dry_run, job_kind, job_payload) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                work_item_id, int(use_hal), wi_title,
                int(bool(kickoff_only)), kickoff_feedback or "", parent_job_id,
                int(bool(dry_run)), job_kind, job_payload or None,
            ),
        )
        job_id = cur.lastrowid
        for step_key, step_name, agent in STEP_DEFINITIONS:
            cur.execute(
                "INSERT INTO job_steps (job_id, step_key, step_name, agent) VALUES (%s, %s, %s, %s)",
                (job_id, step_key, step_name, agent),
            )
        return job_id


def list_kickoff_only_jobs(limit: int = 50) -> list[dict]:
    """Sadece kickoff debug jobs."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, work_item_id, wi_title, status, kickoff_approved, "
            "kickoff_feedback, parent_job_id, error_message, "
            "created_at, started_at, finished_at "
            "FROM jobs WHERE kickoff_only=1 ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return cur.fetchall()


def mark_kickoff_approved(job_id: int):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE jobs SET kickoff_approved=1 WHERE id=%s", (job_id,))


def get_next_queued_job() -> dict | None:
    """Kuyrukta bekleyen ilk isi getir."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY id LIMIT 1")
        return cur.fetchone()


def list_unmarked_queued_jobs() -> list[dict]:
    """Kuyruktaki, WI durumu henüz işaretlenmemiş pipeline işleri."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, work_item_id FROM jobs WHERE status='queued' AND dry_run=0 "
            "AND kickoff_only=0 AND job_kind IN ('pipeline','modern_fix') AND wi_state_before IS NULL ORDER BY id")
        return list(cur.fetchall() or [])


def set_wi_state_before(job_id: int, state: str):
    with get_conn() as conn:
        conn.cursor().execute("UPDATE jobs SET wi_state_before=%s WHERE id=%s", (state[:64], job_id))


def list_running_jobs() -> list[dict]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, work_item_id, wi_state_before, repo_name, job_kind FROM jobs WHERE status='running'")
        return list(cur.fetchall() or [])


def recent_activity_rows(limit: int = 40) -> tuple[list[dict], list[dict]]:
    """Genel bakış 'Aktivite' paneli için son adım ve iş olayları (her iş türü)."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT s.job_id, j.work_item_id, s.step_name, s.status, s.started_at, s.finished_at "
                    "FROM job_steps s JOIN jobs j ON j.id = s.job_id WHERE s.started_at IS NOT NULL "
                    "ORDER BY COALESCE(s.finished_at, s.started_at) DESC LIMIT %s", (int(limit),))
        steps = list(cur.fetchall() or [])
        cur.execute("SELECT id, work_item_id, job_kind, status, started_at, finished_at FROM jobs "
                    "WHERE started_at IS NOT NULL ORDER BY COALESCE(finished_at, started_at) DESC LIMIT %s",
                    (int(limit),))
        return steps, list(cur.fetchall() or [])


def pr_review_jobs(days: int = 14) -> list[dict]:
    """Son `days` gündeki PR inceleme işleri (yeni → eski): push başına yeniden inceleme adayları."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, work_item_id, repo_name, pr_id, status, job_payload, created_at FROM jobs "
                    "WHERE job_kind='pr_review' AND created_at >= NOW() - INTERVAL %s DAY ORDER BY id DESC",
                    (int(days),))
        return list(cur.fetchall() or [])


def modern_fix_done_wis() -> set[int]:
    """Araç düzeltmesi (modern_fix) işi TAMAMLANMIŞ iş kalemleri. Teknik borç taraması, aracın bir yeri
    bilerek bıraktığını buradan anlar: iş tamamlandı ama bulgu hâlâ duruyor."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT DISTINCT work_item_id FROM jobs WHERE job_kind='modern_fix' AND status='completed'")
        return {int(r["work_item_id"]) for r in cur.fetchall() or [] if str(r.get("work_item_id") or "").isdigit()}


def delete_job(job_id: int):
    """Job ve step'lerini sil."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM job_steps WHERE job_id=%s", (job_id,))
        cur.execute("DELETE FROM jobs WHERE id=%s", (job_id,))


_ALLOWED_JOB_FIELDS = frozenset({
    "status", "use_hal", "repo_name", "branch_name", "pr_id", "pr_url",
    "current_step", "error_message", "wi_title", "started_at", "finished_at",
    "estimate_sp",  # faz 2: nihai story point tahmini (retrospektif verisi)
    "job_kind",     # pipeline | pr_fix | pr_review — dashboard rozetleri ve retro ayrimi
    "job_payload",  # pr_review: {"post", "auto", "head"} — push basina yeniden inceleme
})


def update_job(job_id: int, **fields):
    """Job alanlarini guncelle. Sadece whitelist'teki alanlar kabul edilir."""
    if not fields:
        return
    safe = {k: v for k, v in fields.items() if k in _ALLOWED_JOB_FIELDS}
    if not safe:
        return
    sets = ", ".join(f"`{k}`=%s" for k in safe)
    vals = list(safe.values()) + [job_id]
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(f"UPDATE jobs SET {sets} WHERE id=%s", vals)


def start_job(job_id: int):
    update_job(job_id, status="running", started_at=datetime.now())


def complete_job(job_id: int, **extra):
    update_job(job_id, status="completed", finished_at=datetime.now(), **extra)


def fail_job(job_id: int, error: str):
    update_job(job_id, status="failed", finished_at=datetime.now(), error_message=error[:2000])


def needs_human_job(job_id: int, reason: str):
    """Is 'insan mudahalesi gerekli' durumuna alinir — 'failed' DEGIL.

    Pipeline kullanilabilir is uretip kendi kalite kapisini gecemediginde
    kullanilir: PR acik kalir, teshis PR ve WI yorumuna yazilir, is sayimlarda
    'basarisiz' olarak gorunmez. Job #178+#179'da $16.21 harcandi ve geriye
    teshissiz iki yetim PR kaldi; tek sebep 'reviewer razi olmadi = job oldu'
    denklemiydi.

    TERMINAL durum: worker yeniden almaz, ama /api/jobs/{id}/retry ile elle
    kuyruga alinabilir."""
    update_job(job_id, status="needs_human", finished_at=datetime.now(),
               error_message=reason[:2000])


def needs_info_job(job_id: int, reason: str):
    """Is 'WI detay bekliyor' durumuna alinir — 'failed' DEGIL, silinmez.

    Hazirlik kapisi: WI bir gelistiricinin kimseye sormadan uygulayabilecegi
    kadar detayli degilse (BA skoru < esik, ya da mimar kodu gorunce 'tek
    repoda karsilanamaz' dedi / plan kapsami < esik) is burada durur, eksik
    detaylar WI yorumuna yazilir. WI sahibi detaylari ekleyip /api/jobs/{id}/
    retry ile ayni isi tekrar kuyruga alir. Job #190 (WI 73061)."""
    update_job(job_id, status="needs_info", finished_at=datetime.now(),
               error_message=reason[:2000])



def fail_orphan_running_jobs(reason: str = "Sunucu yeniden baslatildi, is yarida kaldi") -> int:
    """Sunucu restart sonrasi 'running' statusunde kalan job/step'leri failed yap.
    Process oldugu icin aslinda calismiyorlar. Sayi dondurur."""
    now = datetime.now()
    count = 0
    with get_conn() as conn:
        cur = conn.cursor()
        # Once running step'leri failed yap
        cur.execute(
            "UPDATE job_steps SET status='failed', finished_at=%s, "
            "error_message=%s WHERE status='running'",
            (now, reason[:5000]),
        )
        # Running job'lari failed yap
        cur.execute(
            "UPDATE jobs SET status='failed', finished_at=%s, "
            "error_message=%s WHERE status='running'",
            (now, reason[:2000]),
        )
        count = cur.rowcount
    return count


def start_step(job_id: int, step_key: str):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE job_steps SET status='running', started_at=%s WHERE job_id=%s AND step_key=%s",
            (datetime.now(), job_id, step_key),
        )


def complete_step(job_id: int, step_key: str, output: str = ""):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE job_steps SET status='completed', finished_at=%s, output=%s WHERE job_id=%s AND step_key=%s",
            (datetime.now(), output[:50000], job_id, step_key),
        )


def fail_step(job_id: int, step_key: str, error: str):
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE job_steps SET status='failed', finished_at=%s, error_message=%s WHERE job_id=%s AND step_key=%s",
            (datetime.now(), error[:5000], job_id, step_key),
        )


def skip_steps(job_id: int, step_keys: list[str], reason: str = "Atlandı"):
    """Atlanan adimlari isaretle."""
    with get_conn() as conn:
        cur = conn.cursor()
        for key in step_keys:
            cur.execute(
                "UPDATE job_steps SET status='skipped', output=%s, "
                "finished_at=%s WHERE job_id=%s AND step_key=%s",
                (reason, datetime.now(), job_id, key),
            )


def get_prior_job_artifacts(work_item_id: str, exclude_job_id: int = 0) -> dict | None:
    """Ayni WI'nin ONCEKI islerinden branch/PR/repo bilgisini getir.

    Adim-seviyesi resume icin: branch adi ve PR id'si step CIKTISINDA serbest
    metin olarak duruyor, ordan regex'le cikarmak kirilgan. Bu bilgiler zaten
    `jobs` satirinda kolon olarak var — otoriter kaynak burasi.

    PR'i olan en yeni is tercih edilir (branch acilip PR acilmadan olen bir
    isin satiri, PR'i olan eski bir isi golgelemesin).
    """
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, repo_name, branch_name, pr_id, pr_url FROM jobs "
            "WHERE work_item_id=%s AND id<>%s AND dry_run=0 "
            "  AND branch_name IS NOT NULL AND branch_name<>'' "
            "ORDER BY (pr_id IS NOT NULL AND pr_id<>'') DESC, id DESC LIMIT 1",
            (str(work_item_id), int(exclude_job_id or 0)),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def get_cached_step_output(step_key: str, work_item_id: str = None) -> str | None:
    """Onceki job'lardan bu step'in BASARILI (completed) ciktisini getir.

    ADIM-SEVIYESI resume: job'un tamami completed olmasa bile, o ADIM
    completed ise ciktisi yeniden kullanilir. Boylece review/build'de FAIL
    olan bir isin daha once tamamlanmis kickoff/tasarim/implement adimlari
    tekrar kosulmadan reuse edilir (asil 'ucuz tekrar' senaryosu).
    Guvenilirlik: tamamen completed job'lara ait adimlar oncelikli (ORDER BY).
    """
    with get_conn() as conn:
        cur = conn.cursor()
        if work_item_id:
            cur.execute(
                "SELECT js.output FROM job_steps js "
                "JOIN jobs j ON js.job_id = j.id "
                "WHERE js.step_key = %s AND j.work_item_id = %s "
                "AND js.status = 'completed' "
                "AND js.output IS NOT NULL AND js.output != '' "
                "ORDER BY (j.status = 'completed') DESC, js.finished_at DESC LIMIT 1",
                (step_key, work_item_id),
            )
        else:
            cur.execute(
                "SELECT js.output FROM job_steps js "
                "JOIN jobs j ON js.job_id = j.id "
                "WHERE js.step_key = %s "
                "AND js.status = 'completed' "
                "AND js.output IS NOT NULL AND js.output != '' "
                "ORDER BY (j.status = 'completed') DESC, js.finished_at DESC LIMIT 1",
                (step_key,),
            )
        row = cur.fetchone()
        return row["output"] if row else None


def list_successful_jobs_for_backfill(limit: int = 1000) -> list[dict]:
    """Repo-decision indeksini geri-doldurmak icin: tamamlanmis, repo_name + pr_id
    dolu isler. En yeniden eskiye."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, work_item_id, repo_name, pr_id FROM jobs "
            "WHERE status='completed' AND repo_name <> '' AND pr_id <> '' "
            "ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return cur.fetchall()


def clear_cached_step_output(step_key: str, work_item_id: str) -> int:
    """Bozuk (truncate edilmis, parse edilemeyen) cache kayitlarini sil.
    Ayni WI + step_key icin tum completed step_output'larini NULL'lar."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE job_steps js "
            "JOIN jobs j ON js.job_id = j.id "
            "SET js.output = NULL "
            "WHERE js.step_key = %s AND j.work_item_id = %s "
            "AND j.status = 'completed' AND js.status = 'completed'",
            (step_key, work_item_id),
        )
        return cur.rowcount


def record_quality_item(*, fingerprint: str, source: str, repo: str, story_id: int | None,
                        wi_id: int | None, job_id: int | None, sp: float, score: float,
                        needs_human: bool) -> None:
    """Kalite alımının geçmiş kaydı (dashboard). Dedup buna DEĞİL board'a bakar."""
    with get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO quality_items (fingerprint, source, repo, story_id, wi_id, job_id, sp, score, "
            "needs_human) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (fingerprint[:512], source, repo[:128], story_id, wi_id, job_id, sp, score, int(bool(needs_human))))


def list_quality_items(limit: int = 30) -> list[dict]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT id, fingerprint, source, repo, story_id, wi_id, job_id, sp, score, needs_human, "
                    "created_at FROM quality_items ORDER BY id DESC LIMIT %s", (int(limit),))
        rows = cur.fetchall() or []
    for r in rows:
        r["sp"] = float(r.get("sp") or 0)
        r["created_at"] = str(r.get("created_at") or "")
    return rows


def record_llm_call(rec: dict) -> None:
    """Bir LLM cagrisini llm_calls'a yaz + jobs/job_steps toplamlarini guncelle.
    Muhasebe ASLA pipeline'i bozmamali — tum hatalar yutulur."""
    job_id = rec.get("job_id")
    step_key = (rec.get("step_key") or "")[:50]
    cost = float(rec.get("cost_usd") or 0)
    turns = int(rec.get("turns") or 0)
    tools = int(rec.get("tool_calls") or 0)
    itok = int(rec.get("input_tokens") or 0)
    otok = int(rec.get("output_tokens") or 0)
    cread = int(rec.get("cache_read_tokens") or 0)
    ccreate = int(rec.get("cache_creation_tokens") or 0)
    try:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO llm_calls "
                "(job_id, step_key, agent, model, provider, turns, tool_calls, cost_usd, "
                "duration_ms, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, "
                "stop_reason) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (job_id, step_key, (rec.get("agent") or "")[:50],
                 (rec.get("model") or "")[:60], (rec.get("provider") or "")[:30],
                 turns, tools, cost, int(rec.get("duration_ms") or 0),
                 itok, otok, cread, ccreate,
                 # Cagri neden bitti. Bos = normal. 'error_max_budget_usd' =
                 # CREW_CLI_CALL_MAX_USD kesti; o cagri PARA HARCADI ama CIKTI
                 # DONMEDI (salvage da bos), yani kayip. Kaydedilmezse gorunmez.
                 (rec.get("stop_reason") or "")[:40]),
            )
            if job_id:
                cur.execute(
                    "UPDATE jobs SET total_cost_usd = total_cost_usd + %s, "
                    "total_llm_calls = total_llm_calls + 1, "
                    "total_tool_calls = total_tool_calls + %s, "
                    "total_turns = total_turns + %s, "
                    "total_input_tokens = total_input_tokens + %s, "
                    "total_output_tokens = total_output_tokens + %s WHERE id = %s",
                    (cost, tools, turns, itok, otok, job_id),
                )
                if step_key:
                    cur.execute(
                        "UPDATE job_steps SET cost_usd = cost_usd + %s, "
                        "tool_calls = tool_calls + %s, turns = turns + %s "
                        "WHERE job_id = %s AND step_key = %s",
                        (cost, tools, turns, job_id, step_key),
                    )
    except Exception:
        pass


def get_job_cost_summary(job_id: int) -> dict:
    """Job'un toplam maliyet/cagri/arac/tur'u + per-agent kirilimi."""
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT total_cost_usd, total_llm_calls, total_tool_calls, total_turns, "
            "total_input_tokens, total_output_tokens "
            "FROM jobs WHERE id = %s", (job_id,),
        )
        totals = cur.fetchone() or {}
        cur.execute(
            "SELECT agent, COUNT(*) AS calls, "
            "COALESCE(SUM(tool_calls),0) AS tool_calls, "
            "COALESCE(SUM(turns),0) AS turns, "
            "COALESCE(SUM(cost_usd),0) AS cost_usd, "
            "COALESCE(SUM(input_tokens),0) AS input_tokens, "
            "COALESCE(SUM(output_tokens),0) AS output_tokens, "
            "COALESCE(SUM(cache_read_tokens),0) AS cache_read_tokens "
            "FROM llm_calls WHERE job_id = %s GROUP BY agent "
            "ORDER BY cost_usd DESC", (job_id,),
        )
        by_agent = cur.fetchall()
    return {"totals": totals, "by_agent": by_agent}


def get_job(job_id: int) -> dict | None:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM jobs WHERE id=%s", (job_id,))
        job = cur.fetchone()
        if not job:
            return None
        cur.execute("SELECT * FROM job_steps WHERE job_id=%s ORDER BY id", (job_id,))
        job["steps"] = cur.fetchall()
        return job


def get_all_jobs(limit: int = 50) -> list[dict]:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, work_item_id, wi_title, status, use_hal, repo_name, "
            "branch_name, pr_url, dry_run, current_step, error_message, "
            "created_at, started_at, finished_at, job_kind "
            "FROM jobs ORDER BY id DESC LIMIT %s",
            (limit,),
        )
        return cur.fetchall()


def get_queue_stats() -> dict:
    with get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT status, COUNT(*) as cnt FROM jobs GROUP BY status"
        )
        stats = {row["status"]: row["cnt"] for row in cur.fetchall()}
        return {
            "queued": stats.get("queued", 0),
            "running": stats.get("running", 0),
            "completed": stats.get("completed", 0),
            "failed": stats.get("failed", 0),
            # 'needs_human' TERMINAL ama basarisiz DEGIL — ayri sayilir, yoksa
            # bu isler sayimlarda tamamen kaybolur.
            "needs_human": stats.get("needs_human", 0),
            # 'needs_info': WI sahibinden detay bekleniyor — basarisiz degil.
            "needs_info": stats.get("needs_info", 0),
            "total": sum(stats.values()),
        }
