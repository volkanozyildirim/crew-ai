"""Tempo - Always-on FastAPI server with job queue."""

import json
import logging
import logging.handlers
import os
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
except ImportError:
    pass

import asyncio

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from agile_sdlc_crew import db
from agile_sdlc_crew.tools.azure_devops_base import AzureDevOpsClient


# ── Logging Setup ──

LOG_DIR = Path("/tmp")
ACCESS_LOG = LOG_DIR / "crew_access.log"
PIPELINE_LOG = LOG_DIR / "crew_pipeline.log"

def _setup_logging():
    """Access ve pipeline loglarını ayrı dosyalara yaz."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    # Access logger (uvicorn HTTP request'leri)
    access_logger = logging.getLogger("uvicorn.access")
    access_handler = logging.handlers.RotatingFileHandler(
        ACCESS_LOG, maxBytes=5_000_000, backupCount=3, encoding="utf-8",
    )
    access_handler.setFormatter(fmt)
    access_logger.addHandler(access_handler)

    # Pipeline logger (iş adımları, agent çıktıları)
    pipeline_logger = logging.getLogger("pipeline")
    pipeline_logger.setLevel(logging.INFO)
    pipeline_handler = logging.handlers.RotatingFileHandler(
        PIPELINE_LOG, maxBytes=10_000_000, backupCount=5, encoding="utf-8",
    )
    pipeline_handler.setFormatter(fmt)
    pipeline_logger.addHandler(pipeline_handler)
    # Pipeline logları console'a da yazsın
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    pipeline_logger.addHandler(console_handler)

    return pipeline_logger

pipeline_log = _setup_logging()


app = FastAPI(title="Tempo", version="3.0")

WEB_DIR = Path(__file__).parent / "web"
STATUS_FILE = WEB_DIR / "status.json"

# Queue worker thread kontrolu
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()


import re as _re

class RunRequest(BaseModel):
    work_item_id: str
    use_hal: bool = False
    dry_run: bool = False

    def validate_wi(self) -> str | None:
        """Work item ID dogrulama. Sadece rakam kabul et."""
        wi = self.work_item_id.strip()
        if not wi or not _re.match(r'^\d{1,10}$', wi):
            return "Gecersiz Work Item ID (sadece rakam, max 10 hane)"
        return None


class PRFixRequest(BaseModel):
    repo_name: str
    pr_id: int
    work_item_id: str = ""  # opsiyonel — PR'dan da cikarilabilir


class PRReviewRequest(BaseModel):
    """Insanin gelistirdigi PR'a danisma niteliginde inceleme (pr_review.py).
    work_item_id verilirse PR WI relations'dan bulunur; ya da repo_name + pr_id."""
    work_item_id: str = ""
    pr_id: int | None = None
    repo_name: str = ""
    post: bool = True  # False: yalnizca sonucu dondur, PR/WI'a yazma


class KickoffRunRequest(BaseModel):
    """Sadece kickoff'u calistirip durduran debug akisi."""
    work_item_id: str
    feedback: str = ""

    def validate_wi(self) -> str | None:
        wi = self.work_item_id.strip()
        if not wi or not _re.match(r'^\d{1,10}$', wi):
            return "Gecersiz Work Item ID (sadece rakam, max 10 hane)"
        return None


class GuidanceAddRequest(BaseModel):
    text: str
    source_wi: str = ""
    source_job_id: int | None = None


class KickoffRefineRequest(BaseModel):
    feedback: str
    learn_globally: bool = False


class BackfillRequest(BaseModel):
    team: str = ""


class SprintReportRequest(BaseModel):
    team: str = ""
    iteration_path: str = ""
    design: str = ""  # klasik | sprint_report_designs.DESIGNS anahtarı; boş = varsayılan


class SprintQueueRequest(BaseModel):
    """Sprint planından seçilen WI satırları: [{id, title}] (faz 4)."""
    rows: list[dict] = []
    use_hal: bool = False


class TechdebtQueueRequest(BaseModel):
    ids: list[int] = []
    team: str = ""


class TechdebtModernTakeRequest(BaseModel):
    repo: str
    group_ids: list[str] = []
    team: str = ""
    lang: str = "php"
    sprint: str = ""  # sprint yolu; boşsa aktif sprint


class TechdebtUpgradeTakeRequest(BaseModel):
    repo: str
    group_ids: list[str] = []
    team: str = ""
    lang: str = "php"
    to: str = ""  # hedef sürüm; boşsa varsayılan
    sprint: str = ""


class TechdebtUpgradeStepRequest(BaseModel):
    """Yükseltmeyi başlat / durdur / sıradaki sürüm adımını kuyruğa al."""
    repo: str
    lang: str = "php"
    to: str = ""  # boşsa: başlatmada varsayılan hedef, diğerlerinde izleme işinin hedefi
    team: str = ""


class TechdebtUpgradeBumpRequest(TechdebtUpgradeStepRequest):
    step: str = ""  # kullanıcının onayladığı adım (ci|prod|code); farklıysa 409


class TechdebtUpgradeImageRequest(TechdebtUpgradeStepRequest):
    dir: str = ""  # taban imaj dizini (ör. php-8-5)


class QualityTakeRequest(BaseModel):
    source: str
    sp: int = 10
    story_id: int | None = None
    team: str = ""
    repos: list[str] = []


# ── API Routes ──

@app.get("/")
async def dashboard():
    # no-cache: tarayıcı her açılışta doğrular; yoksa güncelleme sonrası eski sayfa (eski düğme kodu) çalışmaya devam eder
    return FileResponse(str(WEB_DIR / "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def health():
    stats = db.get_queue_stats()
    sr_on = os.environ.get("CREW_SPRINT_REPORT", "0") not in ("0", "false", "False", "")
    return JSONResponse({"status": "ok", "sprint_report_enabled": sr_on, **stats})


@app.get("/api/status")
async def get_status():
    """Aktif is varsa onun durumunu, yoksa bos dondur."""
    if STATUS_FILE.exists():
        try:
            data = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
            return JSONResponse(_idle_if_stale(data))
        except (json.JSONDecodeError, OSError):
            pass
    return JSONResponse({"status": "idle"})


def _idle_if_stale(data: dict) -> dict:
    """status.json'u yalnız `StatusTracker.finish()` boşaltır — o da yalnız başarılı bitişte çağrılır.
    Durdurulan / hata veren / sunucu restart'ında orphan-fail olan iş dosyayı 'working' bırakır ve
    Ekip paneli kuyruk boşken ajanları çalışıyor gösterir (2026-11-04: 11-03'te durdurulan #77527'nin
    mimar + inceleyicisi bir gün 'aktif' kaldı).

    `live`: dosya ŞU AN çalışan bir pipeline işine mi ait. Yalnız o zaman log canlı aktivitedir;
    değilse panel /api/activity'ye döner. Araç düzeltmesi / PR inceleme StatusTracker kullanmaz,
    dosya eski pipeline işinde kalır (2026-11-05: Aktivite 03.11'deki #77527'yi gösteriyordu)."""
    live = False
    if not data.get("finished_at"):
        try:
            wid = str(data.get("work_item_id") or "")
            live = any((j.get("job_kind") or "pipeline") == "pipeline" and str(j.get("work_item_id")) == wid
                       for j in db.list_running_jobs())
        except Exception:  # noqa: BLE001
            live = True
    data["live"] = live
    if not live and not data.get("finished_at"):
        for a in (data.get("agents") or {}).values():
            a["status"], a["current_task"] = "idle", None
    return data


_ACT_DONE = {"completed": "tamamlandı", "failed": "başarısız", "needs_human": "insan incelemesine",
             "needs_info": "bilgi bekliyor", "skipped": "atlandı"}
_ACT_KIND = {"pipeline": "pipeline", "modern_fix": "araç düzeltmesi", "pr_review": "PR inceleme",
             "refinement": "refinement", "upgrade_bump": "sürüm adımı"}


def activity_events(steps: list[dict], jobs: list[dict], limit: int = 40, now=None) -> list[dict]:
    """İş + adım olaylarından kronolojik aktivite (her iş türü). Bugünse saat, değilse gün.ay saat."""
    from datetime import datetime as _dt
    now = now or _dt.now()
    ev = []
    for j in jobs:
        kind = _ACT_KIND.get(j.get("job_kind") or "pipeline", j.get("job_kind") or "")
        ev.append((j["started_at"], f"#{j['work_item_id']} {kind} başladı"))
        if j.get("finished_at"):
            ev.append((j["finished_at"], f"#{j['work_item_id']} {kind} {_ACT_DONE.get(j.get('status'), j.get('status'))}"))
    for s in steps:
        ev.append((s["started_at"], f"#{s['work_item_id']} {s['step_name']} başladı"))
        if s.get("finished_at"):
            ev.append((s["finished_at"], f"#{s['work_item_id']} {s['step_name']} "
                                         f"{_ACT_DONE.get(s.get('status'), s.get('status'))}"))
    ev = sorted((e for e in ev if e[0]), key=lambda e: e[0])[-limit:]
    return [{"time": t.strftime("%H:%M:%S") if t.date() == now.date() else t.strftime("%d.%m %H:%M"),
             "message": m} for t, m in ev]


@app.get("/api/activity")
async def get_activity(limit: int = 40):
    """Genel bakış 'Aktivite': çalışan pipeline işi yokken son iş/adım olayları (DB'den, her tür)."""
    try:
        steps, jobs = db.recent_activity_rows(min(max(limit, 1), 200))
        return JSONResponse({"log": activity_events(steps, jobs, limit)})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"log": [], "error": str(e)})


@app.post("/api/run")
async def queue_job(req: RunRequest):
    """Is kuyruğa ekle. dry_run=true ise PR/review/test/UAT atlanir,
    sonuc lokal kalir."""
    err = req.validate_wi()
    if err:
        return JSONResponse({"error": err}, status_code=400)
    job_id = db.create_job(
        req.work_item_id.strip(), req.use_hal, dry_run=req.dry_run,
    )
    _ensure_worker()
    msg_suffix = " (DRY-RUN)" if req.dry_run else ""
    return JSONResponse({
        "job_id": job_id,
        "status": "queued",
        "dry_run": req.dry_run,
        "message": f"#{req.work_item_id} kuyruga eklendi{msg_suffix}",
    }, status_code=202)


@app.post("/api/pr-fix")
async def pr_fix(req: PRFixRequest):
    """PR yorumlarindaki geri bildirimlere gore kodu duzelt.
    Mevcut branch'teki kodu okur, sadece eksikleri tamamlar, push eder."""
    job_id = db.create_job(req.work_item_id or f"PR#{req.pr_id}", use_hal=False)
    # PR fix bilgisini job metadata olarak sakla
    db.update_job(job_id, pr_id=str(req.pr_id), repo_name=req.repo_name)

    def _run_pr_fix():
        try:
            db.start_job(job_id)
            from agile_sdlc_crew.pr_fix import run_pr_fix
            result = run_pr_fix(req.repo_name, req.pr_id, req.work_item_id)
            db.complete_job(job_id)
            pipeline_log.info(f"PR-fix #{job_id} (PR #{req.pr_id}) tamamlandi: {result}")
        except Exception as e:
            db.fail_job(job_id, str(e))
            pipeline_log.error(f"PR-fix #{job_id} (PR #{req.pr_id}) basarisiz: {e}")

    fix_thread = threading.Thread(target=_run_pr_fix, daemon=True)
    fix_thread.start()

    return JSONResponse({
        "job_id": job_id,
        "status": "started",
        "message": f"PR #{req.pr_id} fix basladi",
    }, status_code=202)


def _to_jsonable(obj):
    """Decimal → float, datetime → isoformat (JSONResponse serialize edebilsin)."""
    from decimal import Decimal
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj


@app.get("/api/jobs")
async def list_jobs():
    """Tum isleri listele."""
    jobs = db.get_all_jobs()
    return JSONResponse(_to_jsonable(jobs))


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: int):
    """Tek is detayi + step'ler."""
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadi"}, status_code=404)
    for k in ("created_at", "started_at", "finished_at"):
        if job.get(k) and isinstance(job[k], datetime):
            job[k] = job[k].isoformat()
    for s in job.get("steps", []):
        for k in ("started_at", "finished_at"):
            if s.get(k) and isinstance(s[k], datetime):
                s[k] = s[k].isoformat()
    # Maliyet & arac muhasebesi: toplamlar (job uzerinde) + per-agent kirilim
    try:
        job["cost"] = db.get_job_cost_summary(job_id)
    except Exception:
        job["cost"] = {"totals": {}, "by_agent": []}
    return JSONResponse(_to_jsonable(job))


@app.get("/api/jobs/{job_id}/diff")
async def get_job_diff(job_id: int):
    """Return unified diff for a job's branch (main..<branch>).
    Works for both dry-run (local-only) and regular jobs (after fetching the
    pushed branch from origin). Returns raw diff text + per-file metadata."""
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadi"}, status_code=404)
    repo_name = job.get("repo_name") or ""
    branch = job.get("branch_name") or ""
    if not repo_name or not branch:
        return JSONResponse({
            "error": "Job henuz repo/branch atamamis",
            "repo_name": repo_name, "branch": branch,
        }, status_code=409)

    from agile_sdlc_crew.tools.local_repo import LocalRepoManager
    mgr = LocalRepoManager()
    repo_dir = mgr.base_dir / repo_name
    if not (repo_dir / ".git").exists():
        return JSONResponse({
            "error": f"Repo lokal'de yok: {repo_dir}",
        }, status_code=404)

    # For regular jobs the branch was pushed to remote — fetch it so the
    # local diff reflects what's in the PR.
    is_dry = bool(job.get("dry_run"))
    if not is_dry:
        try:
            mgr._git(["fetch", "origin", branch], cwd=repo_dir, timeout=60)
        except Exception as e:
            # Not fatal — local branch may still exist from when we created it
            pass

    # Pick the branch ref that exists
    branch_ref = branch
    for candidate in (branch, f"origin/{branch}"):
        check = mgr._git(["rev-parse", "--verify", "--quiet", candidate], cwd=repo_dir)
        if check.returncode == 0:
            branch_ref = candidate
            break

    try:
        diff = mgr.get_diff(repo_name, branch_ref, base="main")
    except Exception as e:
        return JSONResponse({"error": f"Diff cikarilamadi: {e}"}, status_code=500)

    # Per-file numstat (added/removed lines)
    files: list[dict] = []
    try:
        ns = mgr._git(["diff", "--numstat", f"main...{branch_ref}"], cwd=repo_dir, timeout=30)
        for line in (ns.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                added, removed, path = parts
                files.append({
                    "path": path,
                    "added": 0 if added == "-" else int(added or 0),
                    "removed": 0 if removed == "-" else int(removed or 0),
                })
    except Exception:
        pass

    return JSONResponse({
        "job_id": job_id,
        "work_item_id": job.get("work_item_id"),
        "repo_name": repo_name,
        "branch": branch,
        "dry_run": is_dry,
        "pr_url": job.get("pr_url") or "",
        "files": files,
        "diff": diff,
    })


@app.get("/api/jobs/{job_id}/dry-run-report")
async def get_dry_run_report(job_id: int):
    """Dry-run bir isin lokal raporunu donder (markdown).
    Rapor ~/.crew_repos/<repo>/.dry_run_<job_id>.md'de tutulur."""
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadi"}, status_code=404)
    if not job.get("dry_run"):
        return JSONResponse({"error": "Bu is dry-run degil"}, status_code=400)
    repo_name = job.get("repo_name") or ""
    if not repo_name:
        return JSONResponse({"error": "Job henuz repo set etmemis"}, status_code=409)
    import os as _os
    from pathlib import Path as _P
    base = _P(_os.environ.get("CREW_REPOS_DIR", "~/.crew_repos")).expanduser()
    report_path = base / repo_name / f".dry_run_{job_id}.md"
    if not report_path.exists():
        return JSONResponse({
            "error": "Rapor henuz yazilmadi (is tamamlanmis olmali)",
            "expected_path": str(report_path),
        }, status_code=404)
    try:
        content = report_path.read_text(encoding="utf-8")
    except Exception as e:
        return JSONResponse({"error": f"Rapor okunamadi: {e}"}, status_code=500)
    return JSONResponse({
        "job_id": job_id,
        "report_path": str(report_path),
        "repo_path": str(base / repo_name),
        "branch": job.get("branch_name") or "",
        "content": content,
    })


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: int):
    """Hata alan bir isi yeniden kuyruga ekle (yeni job olarak)."""
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadi"}, status_code=404)
    if job["status"] not in ("failed", "completed", "needs_human", "needs_info"):
        return JSONResponse(
            {"error": f"Sadece failed/completed/needs_human/needs_info isler retry edilebilir (durum: {job['status']})"},
            status_code=409,
        )
    # araç düzeltmesi / sürüm adımı yeniden denenince yine kendi türüyle ve onaylı kapsamıyla koşsun
    # (pipeline'a düşmesin); sürüm adımı başta zaten yeniden doğrular.
    keep = job.get("job_kind") in ("modern_fix", "upgrade_bump")

    def _create():
        return db.create_job(
            job["work_item_id"],
            bool(job.get("use_hal", False)),
            job.get("wi_title", ""),
            job_kind=job["job_kind"] if keep else "pipeline",
            job_payload=(job.get("job_payload") or "") if keep else "",
        )
    if job.get("job_kind") == "upgrade_bump":
        # queue_step'in açık iş koruması burada da: aynı izleme işi için kuyrukta / çalışan bir sürüm adımı
        # varken ikinci adım işi açılmaz (kontrol + INSERT aynı kilit altında, kart düğmesi / oto ilerletmeyle yarışmaz).
        from agile_sdlc_crew.quality import upgrade_bump
        with upgrade_bump._QUEUE_LOCK:
            busy = upgrade_bump._open_bump_jobs(job["work_item_id"])
            if busy:
                ids = ", ".join(f"#{(r or {}).get('id')}" for r in busy)
                return JSONResponse(
                    {"error": f"İzleme işi #{job['work_item_id']} için bir sürüm adımı zaten kuyrukta ya da "
                              f"çalışıyor ({ids}) — bitmesini bekleyin."},
                    status_code=409,
                )
            new_job_id = _create()
    else:
        new_job_id = _create()
    _ensure_worker()
    return JSONResponse({
        "job_id": new_job_id,
        "status": "queued",
        "message": f"Job #{job_id} → #{new_job_id} olarak kuyruga eklendi",
    }, status_code=202)


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: int, force: bool = False):
    """İş sil. force=true ile takılı kalmış running işler de silinebilir."""
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadı"}, status_code=404)
    if job["status"] == "running" and not force:
        return JSONResponse(
            {"error": "Çalışan iş silinemez. Zorla silmek için force=true kullanın."},
            status_code=409,
        )
    if job["status"] == "running":
        db.fail_job(job_id, "Kullanıcı tarafından iptal edildi")
    if job["status"] in ("queued", "running"):
        _wi_revert_async(job["work_item_id"], job.get("wi_state_before") or "", f"iş #{job_id} silindi")
    db.delete_job(job_id)
    return JSONResponse({"status": "ok", "message": f"Job #{job_id} silindi"})


@app.get("/api/queue")
async def queue_stats():
    """Kuyruk istatistikleri."""
    return JSONResponse(db.get_queue_stats())


# ── Kickoff Debug Akisi ────────────────────────────────────
# Sadece kickoff'u calistirir, sonuc kullaniciya gosterilir, devam isin
# istenirse `/api/kickoff-runs/{id}/approve` ile ayni WI icin tam pipeline
# baslatilir (resume mekanizmasi cache'i kullanir).

@app.post("/api/kickoff-runs")
async def kickoff_run(req: KickoffRunRequest):
    """Yeni kickoff-only debug calistir."""
    err = req.validate_wi()
    if err:
        return JSONResponse({"error": err}, status_code=400)
    job_id = db.create_job(
        req.work_item_id.strip(),
        use_hal=False,
        kickoff_only=True,
        kickoff_feedback=req.feedback or "",
    )
    _ensure_worker()
    return JSONResponse({
        "job_id": job_id,
        "status": "queued",
        "kickoff_only": True,
        "message": f"Kickoff debug #{job_id} (WI #{req.work_item_id}) kuyruga eklendi",
    }, status_code=202)


@app.get("/api/kickoff-runs")
def list_kickoff_runs():
    """Tum kickoff-only debug joblarinin ozeti."""
    jobs = db.list_kickoff_only_jobs()
    for j in jobs:
        for k in ("created_at", "started_at", "finished_at"):
            if j.get(k):
                j[k] = j[k].isoformat()
    return JSONResponse({"runs": jobs})


@app.get("/api/kickoff-runs/{job_id}/logs")
def kickoff_run_logs(job_id: int, lines: int = 200, since: int = 0):
    """Pipeline log tail — kickoff debug UI canli akis icin.

    `since`: dosyanin byte offset'i; daha onceki byte'lardan SONRASI okunur
    (delta polling icin). Donen `offset` bir sonraki cagriya verilmeli.
    `lines`: ilk cagri (since=0) icin son N satir donulur.
    """
    job = db.get_job(job_id)
    if not job:
        return JSONResponse({"error": "Job bulunamadi"}, status_code=404)

    log_path = PIPELINE_LOG
    if not log_path.exists():
        return JSONResponse({"lines": [], "offset": 0, "running": job["status"] == "running"})

    try:
        size = log_path.stat().st_size
        with open(log_path, "rb") as f:
            if since and since < size:
                f.seek(since)
                data = f.read()
            else:
                # Ilk cagri: son N satir
                # Basit ama yeterli: dosyayi acip son ~256KB'i oku, satir bol, son N'yi al
                tail_bytes = min(size, 256 * 1024)
                f.seek(max(0, size - tail_bytes))
                data = f.read()
        text = data.decode("utf-8", errors="replace")
        all_lines = text.splitlines()
        if not since:
            all_lines = all_lines[-max(1, min(lines, 1000)):]
        # Bos satir + cok uzun satir filtrele
        cleaned = [ln for ln in all_lines if ln.strip()]
        return JSONResponse({
            "lines": cleaned,
            "offset": size,
            "running": job["status"] in ("running", "queued"),
            "status": job["status"],
        })
    except Exception as e:
        return JSONResponse({"error": f"log oku: {e}"}, status_code=500)


def _build_kickoff_detail(job_id: int) -> dict:
    """Detail payload — hem HTTP hem WS yolu icin tek nokta."""
    job = db.get_job(job_id)
    if not job:
        return {"error": "Job bulunamadi", "_status": 404}
    if not job.get("kickoff_only"):
        return {"error": "Bu job kickoff-only degil", "_status": 400}

    for k in ("created_at", "started_at", "finished_at"):
        if job.get(k):
            job[k] = job[k].isoformat()
    if job.get("steps"):
        for s in job["steps"]:
            for k in ("started_at", "finished_at"):
                if s.get(k):
                    s[k] = s[k].isoformat()

    detail_path = Path("/tmp/crew_kickoff") / f"job_{job_id}.json"
    debug_blob = None
    if detail_path.exists():
        try:
            debug_blob = json.loads(detail_path.read_text(encoding="utf-8"))
        except Exception as e:
            debug_blob = {"error": f"detail JSON parse: {e}"}

    return {"job": job, "debug": debug_blob}


@app.get("/api/kickoff-runs/{job_id}")
def kickoff_run_detail(job_id: int):
    """Bir kickoff-only debug calistirmasinin tam ciktisi + grade gecmisi."""
    payload = _build_kickoff_detail(job_id)
    sc = payload.pop("_status", 200)
    return JSONResponse(payload, status_code=sc)


@app.websocket("/ws/kickoff-runs/{job_id}")
async def kickoff_run_ws(websocket: WebSocket, job_id: int):
    """Canli log + status akisi. HTTP polling yerine kullanilir.

    Mesaj formatlari (sunucudan istemciye):
      {"type":"log","lines":[...],"initial":true|false}
      {"type":"status","status":"running|completed|failed|needs_human|needs_info|queued"}
      {"type":"done","detail":{job,debug}}   # tamamlandiginda 1 kez
      {"type":"error","message":"..."}
    """
    await websocket.accept()
    log_path = PIPELINE_LOG
    offset = 0
    last_status = None

    try:
        job = db.get_job(job_id)
        if not job:
            await websocket.send_json({"type": "error", "message": "Job bulunamadi"})
            return

        # 1) Initial: son ~200 satir + status
        if log_path.exists():
            size = log_path.stat().st_size
            tail = min(size, 256 * 1024)
            with open(log_path, "rb") as f:
                f.seek(max(0, size - tail))
                data = f.read()
            text = data.decode("utf-8", errors="replace")
            init_lines = [ln for ln in text.splitlines() if ln.strip()][-200:]
            await websocket.send_json({"type": "log", "lines": init_lines, "initial": True})
            offset = size

        last_status = job["status"]
        await websocket.send_json({"type": "status", "status": last_status})

        # Job zaten bitmis ise hemen detail gonder ve kapat
        if last_status in ("completed", "failed", "needs_human", "needs_info"):
            detail = _build_kickoff_detail(job_id)
            detail.pop("_status", None)
            await websocket.send_json({"type": "done", "detail": detail})
            return

        # 2) Tail + status poll loop (server-side, single connection)
        while True:
            await asyncio.sleep(1.0)

            # Log delta
            try:
                if log_path.exists():
                    new_size = log_path.stat().st_size
                    if new_size < offset:
                        # Rotated/truncated — yeniden okumaya basla
                        offset = 0
                    if new_size > offset:
                        with open(log_path, "rb") as f:
                            f.seek(offset)
                            data = f.read(new_size - offset)
                        text = data.decode("utf-8", errors="replace")
                        new_lines = [ln for ln in text.splitlines() if ln.strip()]
                        offset = new_size
                        if new_lines:
                            await websocket.send_json({"type": "log", "lines": new_lines})
            except WebSocketDisconnect:
                raise
            except Exception as e:
                pipeline_log.warning(f"WS log read hatasi: {e}")

            # Status delta
            try:
                job = db.get_job(job_id)
            except Exception:
                job = None
            if not job:
                break
            if job["status"] != last_status:
                last_status = job["status"]
                await websocket.send_json({"type": "status", "status": last_status})
                if last_status in ("completed", "failed", "needs_human", "needs_info"):
                    # Son log gecisi (race: status set olduktan sonra son satirlar gelmis olabilir)
                    try:
                        if log_path.exists():
                            new_size = log_path.stat().st_size
                            if new_size > offset:
                                with open(log_path, "rb") as f:
                                    f.seek(offset)
                                    data = f.read(new_size - offset)
                                text = data.decode("utf-8", errors="replace")
                                tail_lines = [ln for ln in text.splitlines() if ln.strip()]
                                offset = new_size
                                if tail_lines:
                                    await websocket.send_json({"type": "log", "lines": tail_lines})
                    except Exception:
                        pass
                    detail = _build_kickoff_detail(job_id)
                    detail.pop("_status", None)
                    await websocket.send_json({"type": "done", "detail": detail})
                    break

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)})
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


@app.post("/api/kickoff-runs/{job_id}/approve")
async def kickoff_run_approve(job_id: int):
    """Kickoff'u onayla — ayni WI icin tam pipeline kuyruga eklenir.
    flow.py resume mekanizmasi (job_steps.output cache) sayesinde kickoff
    yeniden calistirilmaz, dogrudan step4'ten devam edilir."""
    job = db.get_job(job_id)
    if not job or not job.get("kickoff_only"):
        return JSONResponse({"error": "Kickoff-only job bulunamadi"}, status_code=404)
    if job["status"] != "completed":
        return JSONResponse(
            {"error": f"Kickoff henuz tamamlanmadi (status={job['status']})"},
            status_code=409,
        )

    db.mark_kickoff_approved(job_id)
    # Ayni WI icin yeni tam pipeline jobu (kickoff_only=False)
    new_job_id = db.create_job(
        job["work_item_id"],
        use_hal=False,
        kickoff_only=False,
        parent_job_id=job_id,
    )
    _ensure_worker()
    return JSONResponse({
        "approved_job_id": job_id,
        "pipeline_job_id": new_job_id,
        "status": "queued",
        "message": (
            f"Kickoff #{job_id} onaylandi → Pipeline #{new_job_id} kuyruga eklendi "
            f"(WI #{job['work_item_id']})"
        ),
    }, status_code=202)


@app.post("/api/kickoff-runs/{job_id}/refine")
async def kickoff_run_refine(job_id: int, req: KickoffRefineRequest):
    """Kickoff'u iyilestir — yeni feedback ile YENI kickoff-only job baslatir.
    Istege bagli learn_globally=True ise feedback global guidance'a eklenir
    (gelecekteki tum WI'larda dikkate alinir)."""
    job = db.get_job(job_id)
    if not job or not job.get("kickoff_only"):
        return JSONResponse({"error": "Kickoff-only job bulunamadi"}, status_code=404)

    fb = (req.feedback or "").strip()
    if not fb:
        return JSONResponse({"error": "feedback bos olamaz"}, status_code=400)

    learned_id = None
    if req.learn_globally:
        from agile_sdlc_crew import kickoff_guidance as _kg
        rule = _kg.add_rule(fb, source_wi=job["work_item_id"], source_job_id=job_id)
        learned_id = rule.get("id") if rule else None

    new_job_id = db.create_job(
        job["work_item_id"],
        use_hal=False,
        kickoff_only=True,
        kickoff_feedback=fb,
        parent_job_id=job_id,
    )
    _ensure_worker()
    return JSONResponse({
        "refined_job_id": new_job_id,
        "parent_job_id": job_id,
        "learned_guidance_id": learned_id,
        "status": "queued",
        "message": (
            f"Kickoff #{job_id} icin iyilestirme — yeni debug #{new_job_id} "
            f"kuyruga eklendi" + (f" + global kural ogrenildi" if learned_id else "")
        ),
    }, status_code=202)


# ── Kickoff Global Guidance (Ogrenilmis Kurallar) ──────────

@app.get("/api/kickoff-guidance")
async def list_kickoff_guidance():
    from agile_sdlc_crew import kickoff_guidance as _kg
    return JSONResponse({"rules": _kg.list_rules()})


@app.post("/api/kickoff-guidance")
async def add_kickoff_guidance(req: GuidanceAddRequest):
    from agile_sdlc_crew import kickoff_guidance as _kg
    if not (req.text or "").strip():
        return JSONResponse({"error": "text bos olamaz"}, status_code=400)
    rule = _kg.add_rule(req.text, source_wi=req.source_wi, source_job_id=req.source_job_id)
    return JSONResponse({"rule": rule}, status_code=201)


@app.delete("/api/kickoff-guidance/{rule_id}")
async def remove_kickoff_guidance(rule_id: str):
    from agile_sdlc_crew import kickoff_guidance as _kg
    ok = _kg.remove_rule(rule_id)
    if not ok:
        return JSONResponse({"error": "Kural bulunamadi"}, status_code=404)
    return JSONResponse({"status": "ok"})


@app.post("/api/reset")
async def reset_status():
    """Dashboard sifirla."""
    empty = {
        "work_item_id": "", "started_at": "", "finished_at": "",
        "agents": {}, "tasks": [],
        "progress": {"completed": 0, "total": 11},
        "log": [], "repo_map": None,
    }
    try:
        STATUS_FILE.write_text(json.dumps(empty, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
    return JSONResponse({"status": "ok", "message": "Dashboard sifirlandi"})


# ── Config API (Agent / Task YAML) ──

CONFIG_DIR = Path(__file__).parent / "config"

@app.get("/api/config/env")
async def get_env_config_route():
    """Pipeline ile ilgili env degiskenleri (read-only diagnostic).

    Not: Asagidaki anahtarlarin cogu artik dashboard'dan da yonetilebilir.
    Dashboard tarafi bu env'lere göre fallback yapar."""
    env_keys = [
        # MySQL
        "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_DATABASE",
        # Repo / vector DB paths
        "CREW_REPOS_DIR", "CREW_VECTOR_DB",
        # Dashboard tarafindan yonetilenler (diagnostic icin)
        "CREW_USE_LOCAL_LLM", "CREW_LOCAL_LLM_MODEL", "CREW_LOCAL_CODER_MODEL",
        "OLLAMA_BASE_URL", "OLLAMA_CODER_BASE_URL",
        "CREW_KICKOFF_MEETING", "CREW_MAX_JOB_COST",
        "CREW_ARCHITECT_MAX_ITER", "CREW_REVIEW_MAX_RETRIES",
        "CREW_DEV_CONTEXT_BUDGET", "CREW_DEV_CONTEXT_PER_FILE",
        "CREW_MIN_WI_CONTENT_CHARS", "CREW_SM_REVIEW",
        "CREW_ANALYZE_WI_MEDIA",
        "CREW_PRICE_INPUT_USD_PER_M", "CREW_PRICE_OUTPUT_USD_PER_M",
        "CREW_WORK_ITEM_PROVIDER", "CREW_SCM_PROVIDER",
    ]
    env_vals = {k: os.environ.get(k, "") for k in env_keys}
    return JSONResponse(env_vals)


_EDITABLE_CONFIGS = {"agents", "tasks", "llm_profiles"}


@app.get("/api/config/{config_name}")
async def get_config(config_name: str):
    """YAML config dosyasini oku. config_name: 'agents' | 'tasks' | 'llm_profiles'."""
    if config_name not in _EDITABLE_CONFIGS:
        return JSONResponse(
            {"error": f"Gecersiz config: {sorted(_EDITABLE_CONFIGS)}"},
            status_code=400,
        )
    config_file = CONFIG_DIR / f"{config_name}.yaml"
    if not config_file.exists():
        return JSONResponse({"error": f"{config_name}.yaml bulunamadi"}, status_code=404)
    content = config_file.read_text(encoding="utf-8")
    return JSONResponse({"name": config_name, "content": content})


@app.put("/api/config/{config_name}")
async def update_config(config_name: str, request: Request):
    """YAML config dosyasini guncelle. Body: {"content": "yaml string"}
    Sonraki job otomatik olarak yeni config'i kullanir."""
    if config_name not in _EDITABLE_CONFIGS:
        return JSONResponse(
            {"error": f"Gecersiz config: {sorted(_EDITABLE_CONFIGS)}"},
            status_code=400,
        )

    body = await request.json()
    content = body.get("content", "")
    if not content.strip():
        return JSONResponse({"error": "Bos icerik gonderilemez"}, status_code=400)

    # YAML syntax kontrolu
    import yaml
    try:
        parsed = yaml.safe_load(content)
        if not isinstance(parsed, dict):
            return JSONResponse({"error": "YAML bir dict olmali"}, status_code=400)
    except yaml.YAMLError as e:
        return JSONResponse({"error": f"YAML syntax hatasi: {e}"}, status_code=400)

    # tasks.yaml icin zorunlu degisken kontrolu
    if config_name == "tasks":
        required_vars = ["{work_item_id}"]
        for var in required_vars:
            if var not in content:
                return JSONResponse({
                    "error": f"tasks.yaml icinde '{var}' degiskeni zorunlu"
                }, status_code=400)

    # llm_profiles icin profil yapisini dogrula
    if config_name == "llm_profiles":
        profiles = parsed.get("profiles") or {}
        if not isinstance(profiles, dict) or not profiles:
            return JSONResponse({
                "error": "llm_profiles.yaml en az bir profile iceren 'profiles:' bloku icermeli",
            }, status_code=400)
        for name, p in profiles.items():
            if not isinstance(p, dict) or not p.get("provider") or not p.get("model"):
                return JSONResponse({
                    "error": f"Profile {name!r} 'provider' ve 'model' alanlari icermeli",
                }, status_code=400)

    # Yedek al + kaydet
    config_file = CONFIG_DIR / f"{config_name}.yaml"
    backup_file = CONFIG_DIR / f"{config_name}.yaml.bak"
    if config_file.exists():
        backup_file.write_text(config_file.read_text(encoding="utf-8"), encoding="utf-8")
    config_file.write_text(content, encoding="utf-8")

    # Resolver cache'i invalidate et — yeni profil bilgisi sonraki job'da gecsin
    if config_name in ("llm_profiles", "agents"):
        try:
            from agile_sdlc_crew.llm.resolver import reset_cache
            reset_cache()
        except Exception:
            pass

    pipeline_log.info(f"Config guncellendi: {config_name}.yaml ({len(content)} char)")
    return JSONResponse({
        "status": "ok",
        "message": f"{config_name}.yaml guncellendi. Sonraki job yeni config'i kullanacak.",
        "backup": str(backup_file),
    })


# ── LLM API ──

_AGENT_KEYS = [
    "scrum_master", "business_analyst", "software_architect",
    "senior_developer", "code_reviewer", "qa_engineer", "uat_specialist",
    # Angarya fazlari: ayni personanin karar URETMEYEN fazlari. Ayri anahtar
    # olmalarinin sebebi model'i bagimsiz secebilmek (varsayilan sonnet,
    # bkz. llm_profiles.yaml). Burada kayitli olmalari dashboard'dan
    # degistirilebilmeleri icin — kayit disi config sessizce kayar.
    "software_architect_explore", "software_architect_kickoff",
    "senior_developer_kickoff",
]
_AGENT_DISPLAY = {
    "scrum_master": "Scrum Master",
    "business_analyst": "İş Analisti",
    "software_architect": "Yazılım Mimarı",
    "senior_developer": "Kıdemli Geliştirici",
    "code_reviewer": "Kod İnceleyici",
    "qa_engineer": "QA Mühendisi",
    "uat_specialist": "UAT Uzmanı",
    "software_architect_explore": "Yazılım Mimarı — repo keşfi",
    "software_architect_kickoff": "Yazılım Mimarı — kickoff",
    "senior_developer_kickoff": "Kıdemli Geliştirici — kickoff",
}


@app.get("/api/llm/state")
async def llm_state():
    """Mevcut LLM provider/profile/agent eslesmelerini dondurur."""
    from agile_sdlc_crew.llm.registry import list_providers
    from agile_sdlc_crew.llm.resolver import _load_profiles_doc, resolve_spec_with_source

    profiles_doc = _load_profiles_doc()
    profiles = profiles_doc.get("profiles") or {}
    defaults = profiles_doc.get("agent_defaults") or {}

    agents_info = []
    for key in _AGENT_KEYS:
        info = {"agent_key": key, "display_name": _AGENT_DISPLAY.get(key, key)}
        try:
            spec, source = resolve_spec_with_source(key)
            info.update({
                "profile": spec.get("_profile"),  # None ise inline override
                "provider": spec.get("provider", ""),
                "model": spec.get("model", ""),
                "max_tokens": int(spec.get("max_tokens", 0)),
                "source": source,
            })
        except Exception as e:
            info["error"] = str(e)
        agents_info.append(info)

    return JSONResponse({
        "providers": list_providers(),
        "profiles": profiles,
        "agent_defaults": defaults,
        "agents": agents_info,
    })


@app.get("/api/llm/models")
async def llm_models(provider: str = ""):
    """Bir provider icin onerilen model listesi. Static ya da dinamik (canli sunucudan).

    Yanit: {provider, models: [name,...], source: 'static'|'dynamic'|'error', error?}
    """
    if not provider:
        return JSONResponse({"error": "provider parametresi gerekli"}, status_code=400)

    from agile_sdlc_crew.llm.registry import list_providers
    if provider not in list_providers():
        return JSONResponse(
            {"error": f"Bilinmeyen provider: {provider}", "valid": list_providers()},
            status_code=400,
        )

    static_lists = {
        "claude_cli": ["sonnet", "opus", "haiku"],
        "anthropic": [
            "claude-sonnet-4-20250514",
            "claude-opus-4-1-20250805",
            "claude-haiku-4-5-20251001",
            "claude-3-5-sonnet-20241022",
        ],
    }
    if provider in static_lists:
        return JSONResponse({
            "provider": provider,
            "models": static_lists[provider],
            "source": "static",
        })

    # Dinamik: ollama / lmstudio / litellm — endpoint'lere sor
    import os
    import requests

    try:
        if provider == "ollama":
            base = os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434")
            r = requests.get(f"{base.rstrip('/')}/api/tags", timeout=5, verify=False)
            r.raise_for_status()
            data = r.json()
            models = sorted({m.get("name", "") for m in data.get("models", []) if m.get("name")})
            return JSONResponse({"provider": provider, "models": models, "source": "dynamic"})

        if provider == "lmstudio":
            base = (
                os.environ.get("LMSTUDIO_BASE_URL")
                or os.environ.get("OLLAMA_BASE_URL")
                or "http://localhost:1234/v1"
            )
            url = base.rstrip("/")
            if not url.endswith("/v1"):
                url += "/v1"
            r = requests.get(f"{url}/models", timeout=5, verify=False)
            r.raise_for_status()
            data = r.json()
            models = sorted({m.get("id", "") for m in data.get("data", []) if m.get("id")})
            return JSONResponse({"provider": provider, "models": models, "source": "dynamic"})

        if provider == "litellm":
            base = os.environ.get("LITELLM_BASE_URL", "")
            if not base:
                return JSONResponse({
                    "provider": provider, "models": [], "source": "error",
                    "error": "LITELLM_BASE_URL ayarlanmadi",
                })
            api_key = os.environ.get("LITELLM_API_KEY", "")
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            url = base.rstrip("/")
            # base zaten /v1 ile bitiyorsa tekrar ekleme
            url = f"{url}/models" if url.endswith("/v1") else f"{url}/v1/models"
            r = requests.get(url, timeout=5, headers=headers, verify=False)
            r.raise_for_status()
            data = r.json()
            models = sorted({m.get("id", "") for m in data.get("data", []) if m.get("id")})
            return JSONResponse({"provider": provider, "models": models, "source": "dynamic"})
    except Exception as e:
        return JSONResponse({
            "provider": provider, "models": [], "source": "error",
            "error": str(e),
        })

    return JSONResponse({"provider": provider, "models": [], "source": "static"})


@app.put("/api/llm/agents/{agent_key}")
async def update_agent_llm(agent_key: str, request: Request):
    """Agent LLM override'i ayarla. 3 farkli body formati:

    - {"profile": "<name>"}                       profile referansi
    - {"profile": null}                           override sil
    - {"provider": "ollama", "model": "qwen3:8b", "max_tokens": 4096}
                                                  inline spec
    """
    from agile_sdlc_crew.llm.resolver import set_agent_override

    if agent_key not in _AGENT_KEYS:
        return JSONResponse(
            {"error": f"Bilinmeyen agent: {agent_key}", "valid": _AGENT_KEYS},
            status_code=400,
        )

    try:
        body = await request.json()
    except Exception:
        body = {}

    # Inline spec
    if isinstance(body.get("provider"), str) and body.get("model"):
        spec = {
            "provider": body["provider"],
            "model": body["model"],
        }
        if "max_tokens" in body:
            spec["max_tokens"] = body["max_tokens"]
        for k, v in body.items():
            if k not in spec and k not in ("profile",):
                spec[k] = v
        try:
            set_agent_override(agent_key, inline_spec=spec)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        pipeline_log.info(
            f"LLM override (inline): {agent_key} -> {spec['provider']}/{spec['model']}"
        )
        return JSONResponse({"status": "ok", "agent_key": agent_key, "spec": spec})

    # Profile reference / clear
    profile = body.get("profile")
    if profile is not None and not isinstance(profile, str):
        return JSONResponse({"error": "profile string ya da null olmali"}, status_code=400)

    try:
        set_agent_override(agent_key, profile_name=profile or None)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    pipeline_log.info(f"LLM override: {agent_key} -> {profile or '(silindi)'}")
    return JSONResponse({"status": "ok", "agent_key": agent_key, "profile": profile})


# ── Provider Credentials API ──

_VALID_NS = ("llm", "embedding", "vision", "work_item", "scm")


def _registry_for_ns(ns: str):
    if ns == "llm":
        from agile_sdlc_crew.llm import registry as r
        return r
    if ns == "embedding":
        from agile_sdlc_crew.embed import registry as r
        return r
    if ns == "vision":
        from agile_sdlc_crew.vision import registry as r
        return r
    if ns == "work_item":
        from agile_sdlc_crew.providers.registry import work_item_registry
        return work_item_registry
    if ns == "scm":
        from agile_sdlc_crew.providers.registry import scm_registry
        return scm_registry
    raise ValueError(f"Bilinmeyen namespace: {ns}")


@app.get("/api/providers/credentials")
async def providers_credentials():
    """Tum provider credential schema'larini ve mevcut degerlerini dondurur.

    Secret degerler maskelenir; UI 'edit' moduna girince ayri endpoint'ten alir."""
    from agile_sdlc_crew import credentials as creds

    out: dict = {}
    for ns in _VALID_NS:
        reg = _registry_for_ns(ns)
        schemas = reg.get_credential_schemas()
        ns_data: dict = {}
        for prov, schema in schemas.items():
            stored = creds.get_all(ns, prov)
            fields = []
            for f in schema:
                stored_val = stored.get(f["name"], "")
                env_val = os.environ.get(f.get("env_fallback", ""), "") if f.get("env_fallback") else ""
                if f.get("secret") and stored_val:
                    display_val = creds.mask(stored_val)
                else:
                    display_val = stored_val
                fields.append({
                    **f,
                    "value": display_val,
                    "has_value": bool(stored_val),
                    "env_present": bool(env_val),
                })
            ns_data[prov] = {"schema": schema, "fields": fields}
        out[ns] = ns_data
    return JSONResponse(out)


@app.get("/api/providers/credentials/{namespace}/{provider}/raw")
async def providers_credentials_raw(namespace: str, provider: str):
    """Edit modu icin ham (mask edilmemis) degerleri dondurur."""
    if namespace not in _VALID_NS:
        return JSONResponse({"error": f"Bilinmeyen namespace: {namespace}"}, status_code=400)
    from agile_sdlc_crew import credentials as creds

    reg = _registry_for_ns(namespace)
    schemas = reg.get_credential_schemas()
    if provider not in schemas:
        return JSONResponse({"error": f"Bilinmeyen provider: {provider}"}, status_code=400)

    return JSONResponse({
        "namespace": namespace,
        "provider": provider,
        "values": creds.get_all(namespace, provider),
    })


@app.put("/api/providers/credentials/{namespace}/{provider}")
async def providers_credentials_update(namespace: str, provider: str, request: Request):
    """Bir provider'in credential alanlarini gunceller.

    Body: alan_adi -> deger dict'i. Bos string veya null -> alan silinir.
    Schema'da bulunmayan alanlar reddedilir.
    """
    if namespace not in _VALID_NS:
        return JSONResponse({"error": f"Bilinmeyen namespace: {namespace}"}, status_code=400)
    from agile_sdlc_crew import credentials as creds

    reg = _registry_for_ns(namespace)
    schemas = reg.get_credential_schemas()
    if provider not in schemas:
        return JSONResponse({"error": f"Bilinmeyen provider: {provider}"}, status_code=400)

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body bir dict olmali"}, status_code=400)

    allowed = {f["name"] for f in schemas[provider]}
    unknown = set(body.keys()) - allowed
    if unknown:
        return JSONResponse({
            "error": f"Schema'da olmayan alanlar: {sorted(unknown)}. Izinli: {sorted(allowed)}"
        }, status_code=400)

    try:
        saved = creds.save(namespace, provider, body, allowed=allowed)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    pipeline_log.info(f"Credentials guncellendi: {namespace}/{provider} ({list(saved.keys())})")
    return JSONResponse({"status": "ok", "namespace": namespace, "provider": provider, "fields": list(saved.keys())})


@app.delete("/api/providers/credentials/{namespace}/{provider}")
async def providers_credentials_delete(namespace: str, provider: str):
    """Bir provider'in tum kayitli credential'lerini siler."""
    if namespace not in _VALID_NS:
        return JSONResponse({"error": f"Bilinmeyen namespace: {namespace}"}, status_code=400)
    from agile_sdlc_crew import credentials as creds

    reg = _registry_for_ns(namespace)
    schemas = reg.get_credential_schemas()
    if provider not in schemas:
        return JSONResponse({"error": f"Bilinmeyen provider: {provider}"}, status_code=400)

    creds.save(namespace, provider, {}, allowed={f["name"] for f in schemas[provider]})
    pipeline_log.info(f"Credentials silindi: {namespace}/{provider}")
    return JSONResponse({"status": "ok"})


# ── Pipeline Behavior API ──

@app.get("/api/pipeline/state")
async def pipeline_state():
    """Pipeline davranis knob'larinin schema + degerleri + kaynaklari."""
    from agile_sdlc_crew import pipeline_config as pc
    return JSONResponse({
        "fields": pc.all_values(),
        "config": pc.load_config(),
    })


@app.put("/api/pipeline/config")
async def pipeline_config_update(request: Request):
    """Pipeline knob degerlerini yaz. Body: {KEY: value, ...}.

    Bilinmeyen key veya gecersiz tip 400 doner. Bos/null deger ilgili anahtari
    yaml'dan siler (env veya default'a duser).
    """
    from agile_sdlc_crew import pipeline_config as pc

    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        return JSONResponse({"error": "body bir dict olmali"}, status_code=400)

    try:
        doc = pc.save(body)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)

    pipeline_log.info(f"Pipeline config guncellendi: {list(body.keys())}")
    return JSONResponse({"status": "ok", "config": doc})


# ── Work Item / SCM Provider State API ──

@app.get("/api/work-item/state")
async def work_item_state():
    """Aktif work_item provider + kayitli provider listesi + config dosyasi."""
    from agile_sdlc_crew.providers import (
        get_work_item_provider_name,
        list_work_item_providers,
        load_work_item_config,
    )
    return JSONResponse({
        "provider": get_work_item_provider_name(),
        "providers": list_work_item_providers(),
        "config": load_work_item_config(),
    })


@app.get("/api/scm/state")
async def scm_state():
    """Aktif scm provider + kayitli provider listesi + config dosyasi."""
    from agile_sdlc_crew.providers import (
        get_scm_provider_name,
        list_scm_providers,
        load_scm_config,
    )
    return JSONResponse({
        "provider": get_scm_provider_name(),
        "providers": list_scm_providers(),
        "config": load_scm_config(),
    })


# ── Vision API ──

@app.get("/api/vision/state")
async def vision_state():
    """Aktif vision provider/model + kayitli providerlar + bilinen modeller."""
    from agile_sdlc_crew.vision import (
        KNOWN_VISION_MODELS, get_base_url, get_model, get_provider,
        list_providers, load_config,
    )
    return JSONResponse({
        "provider": get_provider(),
        "providers": list_providers(),
        "model": get_model(),
        "base_url": get_base_url(),
        "config": load_config(),
        "known_models": KNOWN_VISION_MODELS,
    })


@app.put("/api/vision/config")
async def vision_config_update(request: Request):
    """Vision ayarlarini kaydet. Body: {provider, model, base_url?, api_key_env?}."""
    from agile_sdlc_crew.vision import save_config

    try:
        body = await request.json()
    except Exception:
        body = {}

    provider = body.get("provider")
    model = body.get("model")
    if not isinstance(provider, str) or not provider.strip():
        return JSONResponse({"error": "provider gerekli"}, status_code=400)
    if not isinstance(model, str) or not model.strip():
        return JSONResponse({"error": "model gerekli"}, status_code=400)

    base_url = body.get("base_url", "")
    api_key_env = body.get("api_key_env", "")

    try:
        cfg = save_config(
            provider=provider.strip(),
            model=model.strip(),
            base_url=(base_url or "").strip(),
            api_key_env=(api_key_env or "").strip(),
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    pipeline_log.info(f"Vision config guncellendi: {cfg}")
    return JSONResponse({"status": "ok", "config": cfg})


@app.post("/api/vision/test")
async def vision_test(request: Request):
    """Vision config'i 1x1 test gorseli ile dene. Yanit: {status, model, provider, ...}."""
    import base64, time
    from agile_sdlc_crew.vision import (
        analyze_image, get_api_key, get_base_url, get_model, get_provider,
    )

    # 1x1 transparent PNG (smallest valid image)
    tiny_png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    b64 = base64.b64encode(tiny_png).decode("ascii")

    t0 = time.time()
    try:
        result = analyze_image(
            provider=get_provider(),
            image_b64=b64,
            mime="image/png",
            prompt="Test image. Reply with one short word.",
            model=get_model(),
            base_url=get_base_url(),
            api_key=get_api_key(),
            max_tokens=20,
        )
        elapsed_ms = int((time.time() - t0) * 1000)
        return JSONResponse({
            "status": "ok",
            "provider": get_provider(),
            "model": get_model(),
            "base_url": get_base_url(),
            "elapsed_ms": elapsed_ms,
            "response": (result or "")[:200],
        })
    except Exception as e:
        return JSONResponse({
            "status": "error",
            "provider": get_provider(),
            "model": get_model(),
            "base_url": get_base_url(),
            "error": str(e)[:500],
        }, status_code=500)


# ── Embedding / Vector DB API ──

@app.get("/api/embed/state")
async def embed_state():
    """Embedding provider/model/dim/url/db durumunu dondurur."""
    import os, glob
    from agile_sdlc_crew.embed import (
        KNOWN_EMBED_DIMS, get_base_url, get_dim, get_model, get_provider,
        list_providers, load_config,
    )

    db_path = os.path.expanduser(
        os.environ.get("CREW_VECTOR_DB", "~/.crew_repos/.vectordb")
    )
    db_exists = os.path.isdir(db_path)
    db_size = 0
    db_tables = 0
    if db_exists:
        for root, dirs, files in os.walk(db_path):
            db_size += sum(
                os.path.getsize(os.path.join(root, f))
                for f in files if os.path.exists(os.path.join(root, f))
            )
        db_tables = len(glob.glob(os.path.join(db_path, "*.lance")))

    return JSONResponse({
        "provider": get_provider(),
        "providers": list_providers(),
        "model": get_model(),
        "dimension": get_dim(),
        "base_url": get_base_url(),
        "config": load_config(),
        "known_dims": KNOWN_EMBED_DIMS,
        "db": {
            "path": db_path,
            "exists": db_exists,
            "size_bytes": db_size,
            "tables": db_tables,
        },
    })


@app.put("/api/embed/config")
async def embed_config_update(request: Request):
    """Embedding ayarlarini kaydet. Body: {provider, model, base_url?, api_key_env?, dimension?}"""
    from agile_sdlc_crew.embed import save_config

    try:
        body = await request.json()
    except Exception:
        body = {}

    provider = body.get("provider")
    model = body.get("model")
    if not isinstance(provider, str) or not provider.strip():
        return JSONResponse({"error": "provider gerekli"}, status_code=400)
    if not isinstance(model, str) or not model.strip():
        return JSONResponse({"error": "model gerekli"}, status_code=400)

    base_url = body.get("base_url", "")
    if base_url and not isinstance(base_url, str):
        return JSONResponse({"error": "base_url string olmali"}, status_code=400)

    api_key_env = body.get("api_key_env", "")
    if api_key_env and not isinstance(api_key_env, str):
        return JSONResponse({"error": "api_key_env string olmali"}, status_code=400)

    dimension = body.get("dimension")
    if dimension is not None:
        try:
            dimension = int(dimension)
            if dimension < 32 or dimension > 8192:
                raise ValueError("dimension 32-8192 araliginda olmali")
        except (TypeError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    try:
        cfg = save_config(
            provider=provider.strip(),
            model=model.strip(),
            base_url=(base_url or "").strip(),
            api_key_env=(api_key_env or "").strip(),
            dimension=dimension,
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    pipeline_log.info(f"Embedding config guncellendi: {cfg}")
    return JSONResponse({"status": "ok", "config": cfg})


@app.post("/api/embed/test")
async def embed_test(request: Request):
    """Mevcut config ile bir test embedding cek. Sure + dim raporlar."""
    import time
    from agile_sdlc_crew.embed import get_base_url, get_model, get_provider
    from agile_sdlc_crew.tools.vector_store import _embed_text

    try:
        body = await request.json()
    except Exception:
        body = {}
    text = (body.get("text") or "Bu bir test cumlesidir.").strip()

    t0 = time.time()
    try:
        emb = _embed_text(text, retries=0)
        elapsed_ms = int((time.time() - t0) * 1000)
        return JSONResponse({
            "status": "ok",
            "provider": get_provider(),
            "model": get_model(),
            "base_url": get_base_url(),
            "dimension": len(emb),
            "elapsed_ms": elapsed_ms,
        })
    except Exception as e:
        return JSONResponse({
            "status": "error",
            "provider": get_provider(),
            "model": get_model(),
            "base_url": get_base_url(),
            "error": str(e)[:500],
        }, status_code=500)


@app.post("/api/embed/clear")
async def embed_clear():
    """Vector DB'yi tamamen sil. Yeni dim ile yeniden olusur."""
    import os, shutil

    db_path = os.path.expanduser(
        os.environ.get("CREW_VECTOR_DB", "~/.crew_repos/.vectordb")
    )
    if not os.path.isdir(db_path):
        return JSONResponse({"status": "ok", "message": "DB zaten yok", "path": db_path})

    try:
        shutil.rmtree(db_path)
        pipeline_log.info(f"Vector DB temizlendi: {db_path}")
        return JSONResponse({"status": "ok", "message": f"Vector DB silindi: {db_path}"})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)




# ── Sprint / Board API ──

@app.get("/api/teams")
async def list_teams():
    """Azure DevOps takim listesi."""
    try:
        client = AzureDevOpsClient()
        teams = client.list_teams()
        result = [{"id": t.get("id", ""), "name": t.get("name", "")} for t in teams]
        result.sort(key=lambda t: t["name"])
        return JSONResponse(result)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/sprints")
async def list_sprints(team: str = ""):
    """Azure DevOps sprint/iteration listesi."""
    try:
        client = AzureDevOpsClient()
        iterations = client.list_iterations(team=team)
        sprints = []
        for it in iterations:
            attrs = it.get("attributes", {})
            sprints.append({
                "id": it.get("id", ""),
                "name": it.get("name", ""),
                "path": it.get("path", ""),
                "startDate": attrs.get("startDate", ""),
                "finishDate": attrs.get("finishDate", ""),
                "timeFrame": attrs.get("timeFrame", ""),
            })
        return JSONResponse(sprints)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/board/workitems")
async def board_work_items(iteration_path: str = ""):
    """Secilen sprintteki work item'lari dondurur.

    Her is, `aging` blogu ile zenginlestirilir: su anki durumda kac gundur
    bekledigi ve bunun o durum icin normal olup olmadigi (bkz. aging.py).
    Esikler sunucuda cozulur; arayuz yalnizca boyar."""
    if not iteration_path.strip():
        return JSONResponse({"error": "iteration_path parametresi gerekli"}, status_code=400)
    try:
        from agile_sdlc_crew import aging
        client = AzureDevOpsClient()
        items = client.get_iteration_work_items(iteration_path.strip())
        aging.annotate(items)
        return JSONResponse(items)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/aging/config")
async def aging_config():
    """Yaslandirma esikleri (arayuz etiketleri/tooltip'leri icin)."""
    from agile_sdlc_crew import aging
    return JSONResponse({"enabled": aging.enabled(), "thresholds": aging.thresholds()})


@app.post("/api/backfill/start")
async def backfill_start(req: BackfillRequest):
    """Azure DevOps gecmis-is backfill'i baslat (async daemon thread)."""
    from agile_sdlc_crew import azure_backfill, pipeline_config
    from agile_sdlc_crew.tools.vector_store import VectorStore
    team = (req.team or "").strip()
    if azure_backfill.is_running():
        return JSONResponse({"error": "Backfill zaten calisiyor"}, status_code=409)
    try:
        started = azure_backfill.start_backfill(
            team, VectorStore(), AzureDevOpsClient(), pipeline_config,
        )
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    if not started:
        return JSONResponse({"error": "Backfill zaten calisiyor"}, status_code=409)
    return JSONResponse({"status": "started", "team": team}, status_code=202)


@app.get("/api/backfill/status")
async def backfill_status():
    """Aktif/son backfill progress'i."""
    from agile_sdlc_crew import azure_backfill
    return JSONResponse(azure_backfill.read_progress())


@app.post("/api/backfill/cancel")
async def backfill_cancel():
    """Calisan backfill'i iptal et."""
    from agile_sdlc_crew import azure_backfill
    cancelled = azure_backfill.request_cancel()
    return JSONResponse({"cancelled": cancelled}, status_code=202 if cancelled else 409)


# ── Sprint Report (.pptx) ──

_sprint_reports: dict[str, dict] = {}
_sprint_running: dict[str, str] = {}  # "team|iteration" -> report_id (aktif üretim)
_sprint_report_lock = threading.Lock()
_sprint_report_seq = [0]


def _sprint_report_enabled() -> bool:
    return os.environ.get("CREW_SPRINT_REPORT", "0") not in ("0", "false", "False", "")


@app.post("/api/sprint-report")
async def sprint_report_start(req: SprintReportRequest):
    """Secilen takim+sprint icin FLO sablonlu .pptx sprint raporu uret (async thread)."""
    if not _sprint_report_enabled():
        return JSONResponse(
            {"error": "Sprint raporu kapali (CREW_SPRINT_REPORT=1 ile ac)"}, status_code=409
        )
    iteration_path = (req.iteration_path or "").strip()
    if not iteration_path:
        return JSONResponse({"error": "iteration_path gerekli"}, status_code=400)

    key = f"{req.team}|{iteration_path}"
    with _sprint_report_lock:
        # mükerrer engeli: aynı sprint için üretim sürüyorsa mevcut olana bağla
        existing = _sprint_running.get(key)
        if existing:
            return JSONResponse(
                {"report_id": existing, "status": "running",
                 "message": "Bu sprint için rapor zaten üretiliyor"},
                status_code=409,
            )
        _sprint_report_seq[0] += 1
        report_id = f"{int(time.time())}_{_sprint_report_seq[0]}"
        _sprint_reports[report_id] = {"status": "running", "team": req.team}
        _sprint_running[key] = report_id

    def _run():
        try:
            from agile_sdlc_crew import sprint_report
            res = sprint_report.generate_sprint_report(
                team=req.team,
                iteration_path=iteration_path,
                report_id=report_id,
                design=req.design,
            )
            with _sprint_report_lock:
                _sprint_reports[report_id] = {"status": "done", "team": req.team, **res}
            pipeline_log.info(f"Sprint raporu {report_id} tamam: {res.get('file_path')}")
        except Exception as e:
            with _sprint_report_lock:
                _sprint_reports[report_id] = {"status": "error", "error": str(e)}
            pipeline_log.error(f"Sprint raporu {report_id} basarisiz: {e}")
        finally:
            with _sprint_report_lock:
                if _sprint_running.get(key) == report_id:
                    del _sprint_running[key]

    threading.Thread(target=_run, daemon=True).start()
    return JSONResponse({"report_id": report_id, "status": "running"}, status_code=202)


@app.get("/api/sprint-report/status")
async def sprint_report_status(report_id: str = ""):
    """Sprint raporu uretim durumu."""
    with _sprint_report_lock:
        info = _sprint_reports.get(report_id)
    if not info:
        return JSONResponse({"error": "report_id bulunamadi"}, status_code=404)
    out = dict(info)
    if out.get("status") == "done":
        out["download_url"] = f"/api/sprint-report/download/{report_id}"
    out.pop("file_path", None)  # sunucu-ic yolu disari verme
    return JSONResponse(out)


@app.get("/api/sprint-report/config")
async def sprint_report_config():
    """Popup'ta gösterilecek aktif sprint raporu ayarları (env'den)."""
    from agile_sdlc_crew import sprint_report as sr
    from agile_sdlc_crew import sprint_report_designs as sd
    return JSONResponse({
        "enabled": _sprint_report_enabled(),
        "ai_summary": sr._ai_enabled(),
        "visuals": sr._visuals_enabled(),
        "azure_charts": sr._azure_charts_enabled(),
        "min_items": sr._min_items(),
        "designs": sd.design_options(),
        "default_design": sd.resolve(""),
        "digest_per_slide": sr._digest_per_slide(),
        "velocity_sprints": sr._velocity_sprints(),
        "template": sr.template_path(),
        "team_image": sr.team_image_path(),
    })


@app.get("/api/sprint-report/download/{report_id}")
async def sprint_report_download(report_id: str):
    """Uretilen .pptx dosyasini indir."""
    with _sprint_report_lock:
        info = _sprint_reports.get(report_id)
    if not info or info.get("status") != "done":
        return JSONResponse({"error": "Rapor hazir degil"}, status_code=404)
    path = info.get("file_path", "")
    if not path or not os.path.exists(path):
        return JSONResponse({"error": "Dosya bulunamadi"}, status_code=404)
    return FileResponse(
        path,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=info.get("file_name", os.path.basename(path)),
    )


# ── Retrospektif (Scrum faz 3; retrospective.py) ──

@app.get("/api/costs")
async def cost_report(days: int = 0, job_kind: str = ""):
    """Maliyet analizi: llm_calls'tan adim/model/ajan/is kirilimi + bulgular.

    days=0 tum zaman. job_kind bos ise tum turler (pipeline + pr_review +
    refinement) birlikte; tur kirilimi yanitta by_kind olarak zaten var.
    Salt okunur — LLM yok, yazma yok."""
    from agile_sdlc_crew import cost_analytics as _ca
    from agile_sdlc_crew import pipeline_config as _pc
    try:
        if not _pc.get("CREW_COST_ANALYTICS"):
            return JSONResponse({"error": "Maliyet analizi kapali (CREW_COST_ANALYTICS)"},
                                status_code=409)
        d = max(0, min(int(days or 0), 3650))
        kind = (job_kind or "").strip() or None
        rep = await asyncio.to_thread(
            _ca.build_report,
            title=(f"son {d} gün" if d else "tüm zaman"),
            since_days=d or None, job_kind=kind,
        )
        return JSONResponse(rep)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/retro")
async def retrospective_report(days: int = 14, iteration_path: str = ""):
    """Deterministik retrospektif: sprint (iteration_path → o sprintin WI'larinin
    isleri) ya da son N gun. LLM yok; jobs/job_steps'ten okur. Kural onerileri
    insan onayiyla /api/kickoff-guidance'a eklenir (UI 'Kılavuza ekle')."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew import retrospective as _retro
    try:
        if not _pc.get("CREW_RETRO"):
            return JSONResponse({"error": "Retrospektif kapali (CREW_RETRO)"}, status_code=409)
        wi_ids = None
        days = max(1, min(int(days or 14), 365))
        title = f"son {days} gün"
        ip = (iteration_path or "").strip()
        if ip:
            client = AzureDevOpsClient()
            items = await asyncio.to_thread(client.get_iteration_work_items, ip)
            wi_ids = [str(i.get("id")) for i in (items or []) if i.get("id")]
            title = ip.replace("/", "\\").split("\\")[-1] or ip
        rep = await asyncio.to_thread(
            _retro.build_report, title=title,
            since_days=None if ip else days, wi_ids=wi_ids,
        )
        return JSONResponse(rep)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Sprint planlama + günlük özet (Scrum faz 4; sprint_planning.py, daily.py) ──

def _wi_base_url() -> str:
    try:
        c = AzureDevOpsClient()
        return f"{c.org_url}/{c.project}/_workitems/edit"
    except Exception:
        return ""


@app.get("/api/wi-base-url")
async def wi_base_url():
    """WI numaralarini linke cevirmek icin temel URL (dashboard acilista bir kez cagirir).

    Tek bir taban donulur, is basina URL degil: `/api/jobs` sicak bir yol ve
    her satira ayni org/proje onekini koymak payload'i bosuna sisirir."""
    return JSONResponse({"url": _wi_base_url()})


@app.get("/api/sprint-plan")
async def sprint_plan(iteration_path: str = "", team: str = "",
                      capacity_sp: float | None = None, velocity: int = 1):
    """Seçili sprintin WI'larından pipeline aday listesi: Proposed durum, tip,
    açık/tamamlanmış iş kontrolü; öncelik+SP sırası; kapasiteye göre ön-seçim;
    retro ortalamalarıyla maliyet/süre tahmini. Salt okunur."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew import sprint_planning as _sp
    if not _pc.get("CREW_SPRINT_PLANNING"):
        return JSONResponse({"error": "Sprint planlama kapali (CREW_SPRINT_PLANNING)"}, status_code=409)
    ip = (iteration_path or "").strip()
    if not ip:
        return JSONResponse({"error": "iteration_path gerekli"}, status_code=400)
    try:
        client = AzureDevOpsClient()
        plan = await asyncio.to_thread(
            _sp.build_plan, client, ip, team=team, capacity_sp=capacity_sp,
            with_velocity=bool(velocity),
        )
        return JSONResponse(plan)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/sprint-plan/queue")
async def sprint_plan_queue(req: SprintQueueRequest):
    """Seçilen WI'ları toplu kuyruğa al (açık işi olan atlanır). İnsan onayı UI'da."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew import sprint_planning as _sp
    if not _pc.get("CREW_SPRINT_PLANNING"):
        return JSONResponse({"error": "Sprint planlama kapali (CREW_SPRINT_PLANNING)"}, status_code=409)
    rows = [r for r in (req.rows or []) if str(r.get("id", "")).strip().isdigit()]
    if not rows:
        return JSONResponse({"error": "Seçili WI yok"}, status_code=400)
    try:
        res = await asyncio.to_thread(_sp.queue_selected, rows, use_hal=req.use_hal)
        if res.get("queued"):
            _ensure_worker()
        return JSONResponse(res, status_code=202 if res.get("queued") else 200)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _quality_guard(source: str, sp: int | None = None):
    """Ortak kapı: anahtar kapalı → 403, kaynak/SP geçersiz → 400. None = geçti."""
    from agile_sdlc_crew import pipeline_config as _pc
    if not _pc.get("CREW_QUALITY_INTAKE"):
        return JSONResponse({"error": "Kalite işi alımı kapalı (CREW_QUALITY_INTAKE)"}, status_code=403)
    if source not in ("newrelic", "sonar"):
        return JSONResponse({"error": "source 'newrelic' ya da 'sonar' olmalı"}, status_code=400)
    if sp is not None and not 1 <= int(sp) <= 40:
        return JSONResponse({"error": "sp 1 ile 40 arasında olmalı"}, status_code=400)
    return None


def _quality_error(e: Exception) -> JSONResponse:
    from agile_sdlc_crew.quality import intake as _qi
    from agile_sdlc_crew.quality.model import QualitySourceError
    if isinstance(e, QualitySourceError):
        return JSONResponse({"error": str(e)}, status_code=502)
    if isinstance(e, (_qi.Busy, _qi.NoSprint)):
        return JSONResponse({"error": str(e)}, status_code=409)
    if isinstance(e, ValueError):
        return JSONResponse({"error": str(e)}, status_code=400)
    pipeline_log.exception("Kalite alımı hatası")
    return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/quality/preview")
async def quality_preview(source: str = "newrelic", sp: int = 10, team: str = "", repos: str = ""):
    """Kalite alımının seçimini hiçbir şey yazmadan döndürür. repos: virgülle ayrılmış proje (repo) seçimi."""
    from agile_sdlc_crew.quality import intake as _qi
    bad = _quality_guard(source, sp)
    if bad:
        return bad
    sel = [r.strip() for r in repos.split(",") if r.strip()]
    try:
        return JSONResponse(await asyncio.to_thread(_qi.preview, AzureDevOpsClient(), source, sp, team=team,
                                                    repos=sel or None))
    except Exception as e:  # noqa: BLE001
        return _quality_error(e)


@app.post("/api/quality/take")
async def quality_take(req: QualityTakeRequest):
    """Tam otonom: seç → story bul/aç → child Task'lar → kuyruk. needs_human Task kuyruğa girmez."""
    from agile_sdlc_crew.quality import intake as _qi
    bad = _quality_guard(req.source, req.sp)
    if bad:
        return bad
    try:
        res = await asyncio.to_thread(_qi.take, AzureDevOpsClient(), req.source, req.sp,
                                      story_id=req.story_id, team=req.team, repos=req.repos or None)
        if any(t.get("job_id") for t in res.get("tasks") or []):
            _ensure_worker()
        return JSONResponse(res, status_code=201 if res.get("story") else 200)
    except Exception as e:  # noqa: BLE001
        return _quality_error(e)


@app.get("/api/quality/projects")
async def quality_projects(source: str = "sonar"):
    """Proje seçimi için: bu kaynakta bulgusu olan repolar ve bulgu sayıları (yazma yok)."""
    from agile_sdlc_crew.quality import intake as _qi
    bad = _quality_guard(source)
    if bad:
        return bad
    try:
        return JSONResponse(await asyncio.to_thread(_qi.projects, AzureDevOpsClient(), source))
    except Exception as e:  # noqa: BLE001
        return _quality_error(e)


@app.get("/api/quality/unmapped")
async def quality_unmapped(source: str = "newrelic"):
    """Eşlenemeyen NR uygulamaları / kapsam dışı Sonar projeleri."""
    from agile_sdlc_crew.quality import intake as _qi
    bad = _quality_guard(source)
    if bad:
        return bad
    try:
        return JSONResponse(await asyncio.to_thread(_qi.unmapped, AzureDevOpsClient(), source))
    except Exception as e:  # noqa: BLE001
        return _quality_error(e)


@app.get("/api/quality/recent")
async def quality_recent(limit: int = 30):
    """Kartın görünürlüğü + son alımlar. Kapalıyken DB'ye dokunmaz."""
    from agile_sdlc_crew import pipeline_config as _pc
    if not _pc.get("CREW_QUALITY_INTAKE"):
        return JSONResponse({"enabled": False, "items": []})
    try:
        items = await asyncio.to_thread(db.list_quality_items, max(1, min(int(limit or 30), 200)))
        return JSONResponse({"enabled": True, "items": items})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"enabled": True, "items": [], "error": str(e)})


def _techdebt_off():
    from agile_sdlc_crew import pipeline_config as _pc
    if not _pc.get("CREW_TECHDEBT"):
        return JSONResponse({"error": "Teknik borç kapalı (CREW_TECHDEBT)"}, status_code=403)
    return None


def _techdebt_error(e: Exception) -> JSONResponse:
    import requests as _rq
    if isinstance(e, ValueError):
        return JSONResponse({"error": str(e)}, status_code=400)
    if isinstance(e, _rq.RequestException):
        return JSONResponse({"error": f"Azure hatası: {e}"}, status_code=502)
    return _quality_error(e)


@app.get("/api/techdebt")
async def techdebt_list(team: str = ""):
    """Takımın açık tech-debt etiketli WI'ları (yazma yok)."""
    from agile_sdlc_crew.quality import techdebt as _td
    bad = _techdebt_off()
    if bad:
        return bad
    if not team.strip():
        return JSONResponse({"enabled": True, "items": [], "message": "Takım seçin — liste takımın alanıyla sınırlı"})
    try:
        res = await asyncio.to_thread(_td.list_items, AzureDevOpsClient(), team=team)
        return JSONResponse({"enabled": True, **res})
    except ValueError as e:
        return JSONResponse({"enabled": True, "error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"enabled": True, "error": f"Azure okunamadı: {e}"}, status_code=502)


@app.post("/api/techdebt/queue")
async def techdebt_queue(req: TechdebtQueueRequest):
    """Listeden seçilen tech-debt WI'larını kuyruğa al (insan işi ve liste dışı reddedilir)."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew.quality import techdebt as _td
    bad = _techdebt_off()
    if bad:
        return bad
    if not req.ids:
        return JSONResponse({"error": "Seçili iş yok"}, status_code=400)
    try:
        res = await asyncio.to_thread(_td.queue, AzureDevOpsClient(), req.ids, team=req.team,
                                      max_queue=int(_pc.get("CREW_TECHDEBT_MAX_QUEUE") or 5))
        if res.get("queued"):
            _ensure_worker()
        return JSONResponse(res, status_code=202 if res.get("queued") else 200)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


def _modern_off():
    from agile_sdlc_crew import pipeline_config as _pc
    bad = _techdebt_off()
    if bad:
        return bad
    if not _pc.get("CREW_TECHDEBT_PHP_MODERN"):
        return JSONResponse({"error": "Modernleştirme kapalı (CREW_TECHDEBT_PHP_MODERN)"}, status_code=403)
    return None


def _image_vuln_off():
    from agile_sdlc_crew import pipeline_config as _pc
    bad = _techdebt_off()
    if bad:
        return bad
    if not _pc.get("CREW_TECHDEBT_IMAGE_VULN"):
        return JSONResponse({"error": "Taban imaj güvenliği kapalı (CREW_TECHDEBT_IMAGE_VULN)"}, status_code=403)
    return None


@app.get("/api/techdebt/images")
async def techdebt_images():
    """Taban imaj güvenliği raporu. Yan etkisiz: taramada ve (60 sn içinde) Azure'da beklemez, bellekteki anlık
    görüntüyü döner; önbellek eksikse tek otomatik ilk tarama arka planda başlar (`scanning: true`). Yeniden tarama
    GET ile TETİKLENEMEZ — `POST /api/techdebt/images/rescan`."""
    from agile_sdlc_crew.quality import image_vuln as _iv
    bad = _image_vuln_off()
    if bad:
        return bad
    try:
        client = AzureDevOpsClient()
        res = await asyncio.to_thread(_iv.serve, client, decorate=lambda rep: _iv.attach_fix(client, rep))
        return JSONResponse({"enabled": True, **res})
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/images/rescan")
async def techdebt_images_rescan():
    """Kartın "Yeniden tara"sı: tarama sürmüyorsa ve son tarama 5 dk'dan önce bittiyse tam yeniden tarama başlatır,
    aksi halde anlık görüntüyü Türkçe nedenle (`cooldown`: kalan sn) döner."""
    from agile_sdlc_crew.quality import image_vuln as _iv
    bad = _image_vuln_off()
    if bad:
        return bad
    try:
        client = AzureDevOpsClient()
        res = await asyncio.to_thread(_iv.rescan, client, decorate=lambda rep: _iv.attach_fix(client, rep))
        return JSONResponse({"enabled": True, **res})
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


class TechdebtImageFixRequest(BaseModel):
    image: str = ""
    team: str = ""
    repos: list[str] | None = None      # sürüm yükseltme izlemesi açılacak repolar; None = hepsi


_IMAGE_FIX_REPO_RE = _re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", _re.ASCII)
_IMAGE_FIX_REPOS_MAX = 50


def _image_fix_run(image: str, team: str, repos: list[str] | None = None) -> tuple[int, dict]:
    """Taze rapordaki kaydı bulur ve gidermeyi uygular. `image` yalnız o kayıtlarla eşleştirilir (yol / dal / sorgu
    parçası olarak asla kullanılmaz); `repos` (kartın repo seçimi) da yalnız taze plandaki repo adlarıyla.
    → (HTTP kodu, gövde)."""
    from agile_sdlc_crew.quality import image_fix as _fx
    from agile_sdlc_crew.quality import image_vuln as _iv
    from agile_sdlc_crew.quality import modern as _md
    from agile_sdlc_crew.quality import upgrade_registry as _ur
    client = AzureDevOpsClient()
    index = _md.build_index(client, max_age_h=0)     # yazma yolları önbellekten değil taze index'ten türetilir
    # Taramayı beklemeden: önbellekteki tarama + sürüm işaretleri (yeni tarama başlatılmaz, önbelleğe yazılmaz).
    rep = _iv.report(client, index=index, scan_fn=lambda _image: _iv._empty_scan("bekliyor"))
    rec = next((r for r in rep.get("images") or [] if r.get("image") == image), None)
    if rec is None:
        return 404, {"error": "Bu imaj güncel raporda yok — kartı yenileyin."}
    try:
        acts = _fx.apply(client, rec, team=team, index=index, resolver=_ur.default(),
                         **({} if repos is None else {"repos": repos}))
    except _fx.SelectionError as e:
        return 400, {"error": str(e)}
    if not any(a.get("ran") for a in acts):
        why = [{"kind": a.get("kind"), "state": a.get("state"), "reason": a.get("reason")} for a in acts]
        return 409, {"error": "Başlatılacak giderme yok — " + ("; ".join(
            f"{w['kind']}: {w['state']}" + (f" ({w['reason']})" if w["reason"] else "") for w in why) or "eylem yok"),
                     "reasons": why}
    # Başlatılan giderme takibe alınır: zincirin kalanı (taşıma / etiket PR'ları, izleme adımları) kendiliğinden yürür.
    _iv.follow_add(image, team, repos)
    if team:        # yeni açılan izlemelerin ilk turu hemen (engel işleri, şablon PR'ı) — yoklayıcıyı beklemeden
        from agile_sdlc_crew.quality import upgrade_track as _ut
        for a in acts:
            for u in (a.get("repos") or []) if a.get("kind") == "yükseltme" else []:
                if u.get("state") == "açıldı" and u.get("wi"):
                    try:
                        _ut.kick(lambda: AzureDevOpsClient(), int(u["wi"]), team, on_queued=_ensure_worker)
                    except Exception as e:  # noqa: BLE001
                        pipeline_log.warning(f"izleme ilk turu başlatılamadı #{u.get('wi')}: {e}")
    return 200, {"image": image, "actions": _fx.public(acts), "followed": True}


@app.post("/api/techdebt/images/fix")
async def techdebt_images_fix(req: TechdebtImageFixRequest):
    """Karttaki "Gidermeyi başlat": imajın uyarısını gideren çalışmayı başlatır (yama PR'ı, taban dizin şablonu,
    sürüm yükseltme izlemesi). Ayar şartı yalnız `CREW_TECHDEBT_IMAGE_VULN` — düğme `_FIX` kapalıyken de çalışır."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew.quality.render import mask_secrets as _mask
    bad = _techdebt_off()
    if bad:
        return bad
    if not _pc.get("CREW_TECHDEBT_IMAGE_VULN"):
        return JSONResponse({"error": "Taban imaj güvenliği kapalı (CREW_TECHDEBT_IMAGE_VULN)"}, status_code=403)
    image = (req.image or "").strip()
    if not image or len(image) > 200:
        return JSONResponse({"error": "imaj seçin"}, status_code=400)
    repos = None
    if req.repos is not None:
        repos = list(dict.fromkeys((r or "").strip() for r in req.repos))
        if len(repos) > _IMAGE_FIX_REPOS_MAX or not all(_IMAGE_FIX_REPO_RE.fullmatch(r) for r in repos):
            return JSONResponse({"error": "Geçersiz repo seçimi"}, status_code=400)
    try:
        code, body = await asyncio.to_thread(_image_fix_run, image, (req.team or "").strip(), repos)
        return JSONResponse(body, status_code=code)
    except Exception as e:  # noqa: BLE001 — traceback / sır sızmaz
        pipeline_log.warning(f"image_fix: giderme başlatılamadı: {_mask(str(e))[:300]}")
        return JSONResponse({"error": f"Giderme başlatılamadı: {_mask(str(e) or type(e).__name__)[:300]}"},
                            status_code=502)


@app.get("/api/techdebt/modern/repos")
async def techdebt_modern_repos():
    """Yerel repolar × dil (PHP/Go/Python/Next.js) + hedef sürüm (yazma yok)."""
    from agile_sdlc_crew.quality import modern as _md
    bad = _modern_off()
    if bad:
        return bad
    try:
        res = await asyncio.to_thread(_md.repos, AzureDevOpsClient())
        return JSONResponse({"enabled": True, **res})
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.get("/api/techdebt/modern/scan")
async def techdebt_modern_scan(repo: str = "", team: str = "", force: bool = False, lang: str = "php"):
    """Repoyu kendi dilinin hedef sürümüne göre tara: kural özeti + otomatik / altyapı / insan grupları. Yazma yok."""
    from agile_sdlc_crew.quality import modern as _md
    bad = _modern_off()
    if bad:
        return bad
    if not repo.strip():
        return JSONResponse({"error": "repo seçin"}, status_code=400)
    try:
        res = await asyncio.to_thread(_md.scan, AzureDevOpsClient(), repo.strip(), (lang or "php").strip(),
                                      team=team, force=bool(force))
        return JSONResponse(res)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/modern/take")
async def techdebt_modern_take(req: TechdebtModernTakeRequest):
    """Seçilen grupları 'Teknik borç — <sprint>' story'si altında Task olarak aç; otomatikleri kuyruğa al
    (Go/Python: araç-düzeltme işi, PHP/Next.js: pipeline)."""
    from agile_sdlc_crew.quality import modern as _md
    bad = _modern_off()
    if bad:
        return bad
    if not req.repo.strip():
        return JSONResponse({"error": "repo seçin"}, status_code=400)
    if not req.group_ids:
        return JSONResponse({"error": "Seçili öneri yok"}, status_code=400)
    try:
        res = await asyncio.to_thread(_md.take, AzureDevOpsClient(), req.repo.strip(), (req.lang or "php").strip(),
                                      req.group_ids, team=req.team, sprint=(req.sprint or "").strip())
        if any(t.get("job_id") for t in res.get("tasks") or []):
            _ensure_worker()
        return JSONResponse(res, status_code=201 if res.get("story") else 200)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


def _upgrade_off():
    from agile_sdlc_crew import pipeline_config as _pc
    bad = _modern_off()
    if bad:
        return bad
    if not _pc.get("CREW_TECHDEBT_UPGRADE"):
        return JSONResponse({"error": "Sürüm yükseltme kapalı (CREW_TECHDEBT_UPGRADE)"}, status_code=403)
    return None


@app.get("/api/techdebt/upgrade/repos")
async def techdebt_upgrade_repos(team: str = ""):
    """Yerel repolar × dil: şimdiki ve hedef sürüm (tarama / probe yok). `team` verilirse takımın açık
    izleme işleri tek sorguyla okunur: satırda `tracked` + `watch_target` (izleme işinin hedefi).
    Gerçek aşama burada hesaplanmaz (repo başına tarama olurdu) — scan yanıtındaki `status`'ta."""
    from agile_sdlc_crew.quality import modern as _md
    from agile_sdlc_crew.quality import upgrade as _up
    from agile_sdlc_crew.quality import upgrade_track as _ut
    bad = _upgrade_off()
    if bad:
        return bad

    def _build():
        client = AzureDevOpsClient()
        res = _md.repos(client)
        try:
            index = _md.build_index(client)
        except Exception:  # noqa: BLE001
            index = {}
        watch, werr = {}, ""
        if team.strip():
            try:
                watch = {(t["lang"], t["repo"].lower()): t["to"] for t in _ut.tracked(client, team.strip())}
            except Exception as e:  # noqa: BLE001 — liste izleme bilgisi olmadan da döner
                werr = str(e)[:300]
        try:
            from agile_sdlc_crew.quality import upgrade_cache as _uc
            cached = _uc.summary() if _uc.enabled() else {}
        except Exception:  # noqa: BLE001 — özet yoksa liste yine döner
            cached = {}
        items = []
        for it in res.get("items", []):
            cur = it.get("version")
            lang = it.get("lang") or "php"
            tgt = _up.default_target(lang, cur, index) if cur else None
            key = (lang, str(it["repo"]).lower())
            c = cached.get(key) or {}
            items.append({"repo": it["repo"], "lang": lang, "label": it.get("label") or lang,
                          "current": cur, "target": tgt, "up_to_date": bool(cur and not tgt),
                          "stage": c.get("stage") or "hazırlık", "scanned": bool(c),
                          "blocking": c.get("blocking", 0) if c else None,
                          "tracked": key in watch, "watch_target": watch.get(key, "")})
        return items, werr

    try:
        items, werr = await asyncio.to_thread(_build)
        out = {"enabled": True, "items": items}
        if werr:
            out["tracked_error"] = werr
        return JSONResponse(out)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


def _upgrade_scan_build(repo: str, lang: str, to: str | None, team: str, *, force: bool = False) -> dict:
    """Bir reponun yükseltme taraması + aşaması (önbelleğin kurucusu; ısıtıcı da bunu çağırır)."""
    from agile_sdlc_crew.quality import upgrade as _up
    from agile_sdlc_crew.quality import upgrade_track as _ut
    client = AzureDevOpsClient()

    def with_gates(d: dict) -> dict:
        # Geçişi engelleyen her şey TEK listede (kart yalnız çizer); derleme hatası taramayı düşürmez.
        try:
            d["gates"] = _ut.gates(d)
        except Exception as e:  # noqa: BLE001
            pipeline_log.warning(f"upgrade: engel listesi derlenemedi ({repo}): {e}")
            d["gates"] = None
        return d
    try:
        res = _up.scan(client, repo, lang, to=to, team=team, force=force)
    except ValueError:
        # Üretim izlenen hedefe ulaştıysa hedef artık seçilemez; kod reposu adımı yine görünsün.
        view = _ut.watch_view(client, repo, lang, to=to)
        if view is None:
            raise
        return with_gates(view)
    if res.get("up_to_date"):
        view = _ut.watch_view(client, res.get("repo") or repo, lang, to=to)
        if view is not None:
            return with_gates(view)
    try:
        res["status"] = _ut.status(client, res.get("repo") or repo, lang, to=to, scan=res)
    except Exception as e:  # noqa: BLE001 — tarama sonucu durumsuz da gösterilir
        res["status"] = {"error": str(e)[:500]}
    return with_gates(res)


def _upgrade_cache_drop(lang: str, repo: str) -> None:
    """Yazan uçtan sonra: reponun önbellek kayıtları silinir (kart eylemden sonra bayat durumu göstermesin)."""
    from agile_sdlc_crew.quality import upgrade_cache as _uc
    try:
        _uc.invalidate((lang or "php").strip(), (repo or "").strip())
    except Exception as e:  # noqa: BLE001
        pipeline_log.warning(f"upgrade önbelleği silinemedi: {e}")


@app.get("/api/techdebt/upgrade/scan")
async def techdebt_upgrade_scan(repo: str = "", team: str = "", force: bool = False, lang: str = "php",
                                to: str = ""):
    """Hedef sürüme geçince kırılan / davranışı değişen / kullanımdan kalkan yerler. Yazma yok.
    Yanıttaki `status`: bu taramadan türetilen aşama + sıradaki sürüm adımı (ikinci tarama yok).
    `cache`: {state: yeni | taze | yenileniyor, at, ttl_h} — `yenileniyor` = eski sonuç, arka planda yenileniyor."""
    from agile_sdlc_crew.quality import upgrade_cache as _uc
    bad = _upgrade_off()
    if bad:
        return bad
    if not repo.strip():
        return JSONResponse({"error": "repo seçin"}, status_code=400)
    lg, tv = (lang or "php").strip(), (to or "").strip() or None

    def _do():
        # Önbellekli: taze kayıt hemen, süresi dolmuş kayıt eskisiyle hemen + arka planda yenilenir (`cache.state`).
        return _uc.get(lg, repo.strip(), tv, team.strip(),
                       lambda: _upgrade_scan_build(repo.strip(), lg, tv, team.strip(), force=bool(force)),
                       force=bool(force))

    try:
        return JSONResponse(await asyncio.to_thread(_do))
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/upgrade/take")
async def techdebt_upgrade_take(req: TechdebtUpgradeTakeRequest):
    """Seçilen yükseltme gruplarını Task olarak aç; otomatikleri kuyruğa al."""
    from agile_sdlc_crew.quality import upgrade as _up
    bad = _upgrade_off()
    if bad:
        return bad
    if not req.repo.strip():
        return JSONResponse({"error": "repo seçin"}, status_code=400)
    if not req.group_ids:
        return JSONResponse({"error": "Seçili öneri yok"}, status_code=400)
    try:
        res = await asyncio.to_thread(_up.take, AzureDevOpsClient(), req.repo.strip(), (req.lang or "php").strip(),
                                      req.group_ids, to=(req.to or "").strip() or None, team=req.team,
                                      sprint=(req.sprint or "").strip())
        _upgrade_cache_drop(req.lang, req.repo)
        if any(t.get("job_id") for t in res.get("tasks") or []):
            _ensure_worker()
        return JSONResponse(res, status_code=201 if res.get("story") else 200)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


def _upgrade_step_check(req: "TechdebtUpgradeStepRequest"):
    bad = _upgrade_off()
    if bad:
        return bad
    if not req.repo.strip():
        return JSONResponse({"error": "repo seçin"}, status_code=400)
    if not req.team.strip():
        return JSONResponse({"error": "takım seçin"}, status_code=400)
    return None


@app.post("/api/techdebt/upgrade/start")
async def techdebt_upgrade_start(req: TechdebtUpgradeStepRequest):
    """Yükseltmeyi başlat: izleme Task'ı (takım alanı, sprint'siz). Açık olan varsa aynısı döner.
    İş otomatik işaretliyse (`CREW_TECHDEBT_UPGRADE_AUTO_ON_START`, varsayılan açık) ilk tur HEMEN arka planda koşar:
    geçişe engel her durumun işi açılır, otomatikler kuyruğa girer, taban imaj şablonu / hazır sürüm adımı atılır;
    sonrasını yoklayıcı sürdürür. Yanıttaki `kicked`: ilk tur başladı mı."""
    from agile_sdlc_crew.quality import upgrade_track as _ut
    bad = _upgrade_step_check(req)
    if bad:
        return bad
    lg = (req.lang or "php").strip()
    try:
        res = await asyncio.to_thread(_ut.start, AzureDevOpsClient(), req.repo.strip(), lg,
                                      to=(req.to or "").strip() or None, team=req.team.strip())
        _upgrade_cache_drop(lg, req.repo)
        res["kicked"] = False
        if res.get("auto"):
            repo_name = res.get("repo") or req.repo.strip()
            res["kicked"] = _ut.kick(lambda: AzureDevOpsClient(), int(res["id"]), req.team.strip(),
                                     on_queued=_ensure_worker, on_done=lambda: _upgrade_cache_drop(lg, repo_name))
        return JSONResponse(res, status_code=201 if res.get("created") else 200)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/upgrade/stop")
async def techdebt_upgrade_stop(req: TechdebtUpgradeStepRequest):
    """Yükseltmeyi durdur: izleme Task'ını yorumla kapat (PR'lar ve hazırlık işleri kalır)."""
    from agile_sdlc_crew.quality import upgrade_track as _ut
    bad = _upgrade_step_check(req)
    if bad:
        return bad
    try:
        res = await asyncio.to_thread(_ut.stop, AzureDevOpsClient(), req.repo.strip(), (req.lang or "php").strip(),
                                      to=(req.to or "").strip() or None, team=req.team.strip())
        _upgrade_cache_drop(req.lang, req.repo)
        return JSONResponse(res)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/upgrade/bump")
async def techdebt_upgrade_bump(req: TechdebtUpgradeBumpRequest):
    """Sıradaki sürüm adımını (test hattı → üretim → kod) kuyruğa al; ön koşulu yoksa 400 + nedeni."""
    from agile_sdlc_crew.quality import upgrade_bump as _ub
    bad = _upgrade_step_check(req)
    if bad:
        return bad
    step = (req.step or "").strip()
    if step not in ("", "ci", "prod", "code"):
        return JSONResponse({"error": "Geçersiz adım (ci | prod | code)"}, status_code=400)
    try:
        res = await asyncio.to_thread(_ub.queue_step, AzureDevOpsClient(), req.repo.strip(),
                                      (req.lang or "php").strip(), to=(req.to or "").strip() or None,
                                      team=req.team.strip(), expect_step=step or None)
        _upgrade_cache_drop(req.lang, req.repo)
        _ensure_worker()
        return JSONResponse(res, status_code=202)
    except _ub.StepChanged as e:
        return JSONResponse({"error": str(e)}, status_code=409)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/upgrade/image")
async def techdebt_upgrade_image(req: TechdebtUpgradeImageRequest):
    """Yayınlanmamış taban imaj için base-images'a şablon taslak PR'ı aç (imajı DevOps üretir / yayınlar)."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew.quality import upgrade_image as _ui
    from agile_sdlc_crew.quality import upgrade_track as _ut
    bad = _upgrade_step_check(req)
    if bad:
        return bad
    if not _pc.get("CREW_TECHDEBT_UPGRADE_IMAGE"):
        return JSONResponse({"error": "Taban imaj şablonu kapalı (CREW_TECHDEBT_UPGRADE_IMAGE)"}, status_code=403)
    if not req.dir.strip():
        return JSONResponse({"error": "imaj dizini seçin"}, status_code=400)
    try:
        res = await asyncio.to_thread(_ut.open_image, AzureDevOpsClient(), req.repo.strip(),
                                      (req.lang or "php").strip(), to=(req.to or "").strip() or None,
                                      dir_name=req.dir.strip())
        _upgrade_cache_drop(req.lang, req.repo)
        return JSONResponse(res)
    except _ut.ImageStateError as e:
        return JSONResponse({"error": str(e)}, status_code=e.code)
    except _ui.ImageTemplateError as e:
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.post("/api/techdebt/upgrade/deps")
async def techdebt_upgrade_deps(req: TechdebtUpgradeStepRequest):
    """Geçişi engelleyen composer bağımlılıklarından uyumlu sürümü olanları tek taslak PR'la yükselt
    (yalnız composer.lock; ayrıntı quality/upgrade_deps.py)."""
    from agile_sdlc_crew.quality import upgrade_deps as _ud
    from agile_sdlc_crew.quality import upgrade_track as _ut
    bad = _upgrade_step_check(req)
    if bad:
        return bad
    if not _ud.enabled():
        return JSONResponse({"error": "Bağımlılık yükseltme kapalı (CREW_TECHDEBT_UPGRADE_DEPS)"}, status_code=403)
    try:
        res = await asyncio.to_thread(_ut.open_deps, AzureDevOpsClient(), req.repo.strip(),
                                      (req.lang or "php").strip(), to=(req.to or "").strip() or None)
        _upgrade_cache_drop(req.lang, req.repo)
        if not res.get("pr"):
            why = "; ".join(f"{s['name']}: {s['reason'] or s['state']}" for s in res.get("skipped") or [])
            return JSONResponse({"error": "Otomatik yükseltilebilecek bağımlılık yok" + (f" — {why}" if why else "")},
                                status_code=409)
        return JSONResponse(res)
    except _ud.DepError as e:
        _upgrade_cache_drop(req.lang, req.repo)
        return JSONResponse({"error": str(e)}, status_code=502)
    except Exception as e:  # noqa: BLE001
        return _techdebt_error(e)


@app.get("/api/daily")
async def daily_summary(hours: int = 24):
    """Günlük özet (Daily Scrum): son N saatte biten/koşan/kuyruktaki işler,
    insan bekleyen engeller, maliyet. Deterministik markdown."""
    from agile_sdlc_crew import daily as _daily
    try:
        hours = max(1, min(int(hours or 24), 24 * 14))
        rep = await asyncio.to_thread(_daily.build_daily, hours, _wi_base_url())
        rep["telegram_configured"] = _daily.telegram_configured()
        return JSONResponse(rep)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/daily/send")
async def daily_send(hours: int = 24):
    """Günlük özeti üret, dosyaya yaz ve (yapılandırılmışsa) Telegram'a gönder."""
    from agile_sdlc_crew import daily as _daily
    try:
        hours = max(1, min(int(hours or 24), 24 * 14))
        rep = await asyncio.to_thread(_daily.publish_daily, hours)
        return JSONResponse(rep)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.on_event("startup")
async def _start_daily_scheduler():
    """CREW_DAILY_ENABLED açıkken her gün CREW_DAILY_TIME'da özet üret/gönder.
    Bayrak her turda okunur → dashboard'dan kapatınca thread susar."""
    from agile_sdlc_crew import daily as _daily
    from agile_sdlc_crew import pipeline_config as _pc
    try:
        _daily.start_scheduler(lambda: bool(_pc.get("CREW_DAILY_ENABLED")))
    except Exception as e:
        pipeline_log.warning(f"Günlük özet zamanlayıcı başlatılamadı: {e}")


# ── PR inceleme katkisi (pr_review.py) ──

@app.post("/api/pr-review")
async def pr_review(req: PRReviewRequest):
    """Insanin gelistirdigi PR'a danisma niteliginde review: WI'a bagli aktif PR
    bulunur, degisen dosyalar context'e alinir, code_reviewer bir kez kosar,
    bulgular PR (ozet + satir yorumlari) ve WI yorumu olarak yazilir. Kod
    degistirmez, oy vermez, WI durumuna dokunmaz."""
    from agile_sdlc_crew import pipeline_config as _pc
    if not _pc.get("CREW_PR_REVIEW"):
        return JSONResponse({"error": "PR inceleme katkisi kapali (CREW_PR_REVIEW)"}, status_code=409)
    wi = (req.work_item_id or "").strip()
    if not wi and not (req.pr_id and req.repo_name):
        return JSONResponse({"error": "work_item_id ya da repo_name + pr_id gerekli"}, status_code=400)
    if wi and not _re.match(r"^\d{1,10}$", wi):
        return JSONResponse({"error": "Gecersiz Work Item ID"}, status_code=400)
    job_id = _new_pr_review_job(wi, req.pr_id, req.repo_name or "", post=req.post, auto=False)
    threading.Thread(target=_run_pr_review_job, args=(job_id, wi, req.pr_id, req.repo_name, req.post),
                     daemon=True).start()
    return JSONResponse({"job_id": job_id, "status": "started",
                         "message": f"İnceleme başladı (iş #{job_id}) — sonuç PR ve WI yorumuna yazılacak"},
                        status_code=202)


def _new_pr_review_job(wi: str, pr_id, repo: str, *, post: bool, auto: bool) -> int:
    """pr_review işi: tür ve payload INSERT'te yazılır, iş hemen 'running' olur — sonradan yazılsa
    kuyruk işçisi onu 'queued' bir pipeline işi sanıp alabilirdi."""
    import json as _json
    job_id = db.create_job(wi or f"PR#{pr_id}", use_hal=False, job_kind="pr_review",
                           job_payload=_json.dumps({"post": bool(post), "auto": bool(auto)}))
    db.update_job(job_id, pr_id=str(pr_id or ""), repo_name=repo or "")
    db.start_job(job_id)
    return job_id


def _run_pr_review_job(job_id: int, wi: str, pr_id, repo: str, post: bool, last_commit: str = "",
                       auto: bool = False):
    """İncelemeyi koştur; incelenen commit iş kaydına yazılır (push yoklayıcısı ona bakar)."""
    import json as _json
    try:
        from agile_sdlc_crew.pr_review import run_pr_review
        res = run_pr_review(work_item_id=wi, pr_id=pr_id, repo_name=repo, job_id=job_id, post=post,
                            last_commit=last_commit)
        # "summary": bu koşu PR'a özet yazdı / güncelledi mi — sonraki koşu, özet PR'da yoksa onu bir insanın
        # sildiğini buradan anlar (pr_review.run_pr_review) ve yeni bulgu olmadıkça yeniden yazmaz.
        db.update_job(job_id, job_payload=_json.dumps({"post": bool(post), "auto": auto, "head": res.get("head", ""),
                                                       "verdict": res.get("verdict"),
                                                       "summary": bool((res.get("posted") or {}).get("pr_summary"))}))
        db.complete_job(job_id)
        pipeline_log.info(f"PR-review #{job_id}{' (push)' if auto else ''}: PR #{res.get('pr_id')} "
                          f"{res.get('verdict')} {res.get('issues')} madde, yorum {res.get('posted')}")
    except Exception as e:
        db.fail_job(job_id, str(e))
        pipeline_log.error(f"PR-review #{job_id} basarisiz: {e}")


@app.on_event("startup")
async def _start_pr_review_poller():
    """Tempo'nun yorum yazdığı açık PR'a yeni push gelince artımlı yeniden inceleme
    (CREW_PR_REVIEW_AUTO_RERUN). Yoklayıcı tek thread: incelemeler seri koşar."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew import pr_review as _prr

    def _spawn(c: dict):
        job_id = _new_pr_review_job(c.get("work_item_id") or "", c["pr_id"], c["repo"], post=True, auto=True)
        pipeline_log.info(f"PR-review #{job_id}: PR #{c['pr_id']} ({c['repo']}) yeni push "
                          f"{(c.get('last_head') or '?')[:7]}→{c['head'][:7]} — artımlı inceleme")
        _run_pr_review_job(job_id, c.get("work_item_id") or "", c["pr_id"], c["repo"], True,
                           last_commit=c.get("last_head") or "", auto=True)

    try:
        _prr.start_poller(
            _spawn,
            enabled=lambda: bool(_pc.get("CREW_PR_REVIEW") and _pc.get("CREW_PR_REVIEW_AUTO_RERUN")
                                 and _pc.get("CREW_PR_REVIEW_TRACKED")),
            interval_min=lambda: _pc.get("CREW_PR_REVIEW_POLL_MIN"),
            debounce_min=lambda: _pc.get("CREW_PR_REVIEW_AUTO_DEBOUNCE_MIN"),
            max_per_day=lambda: _pc.get("CREW_PR_REVIEW_AUTO_MAX_PER_DAY"))
    except Exception as e:
        pipeline_log.warning(f"PR oto-inceleme yoklayıcısı başlatılamadı: {e}")


@app.on_event("startup")
async def _start_upgrade_poller():
    """Sürüm yükseltme otomatik ilerletmesi (spec §7): tek thread, ilk tur bir aralık sonra.
    CREW_TECHDEBT_UPGRADE_AUTO ve diğer ayarlar her turda okunur (panelden kapatınca tur boş geçer).
    Tur kuyruğa iş aldıysa işçiyi burası uyandırır — quality/ işçiyi bilmez."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew.quality import upgrade_track as _ut
    if not (_pc.get("CREW_TECHDEBT") and _pc.get("CREW_TECHDEBT_PHP_MODERN") and _pc.get("CREW_TECHDEBT_UPGRADE")):
        return
    try:
        _ut.start_poller(lambda: AzureDevOpsClient(),
                         interval_min=lambda: _pc.get("CREW_TECHDEBT_UPGRADE_POLL_MIN"),
                         on_queued=lambda: _ensure_worker())
    except Exception as e:
        pipeline_log.warning(f"Sürüm yükseltme yoklayıcısı başlatılamadı: {e}")
    try:        # tarama önbelleği: süresi dolan kayıtları kimse kartı açmadan yeniler
        from agile_sdlc_crew.quality import upgrade_cache as _uc
        _uc.start_warmer(lambda lang, repo, to, team: _upgrade_scan_build(repo, lang, to, team))
    except Exception as e:
        pipeline_log.warning(f"Sürüm yükseltme önbellek ısıtıcısı başlatılamadı: {e}")


@app.on_event("startup")
async def _start_image_vuln_poller():
    """Taban imaj güvenliği günlük turu: ayrı daemon thread (pipeline işlerini etkilemez), ilk tur bir aralık sonra;
    ayarlar her turda okunur. Aralık = `CREW_TECHDEBT_IMAGE_VULN_SCAN_H`."""
    from agile_sdlc_crew import pipeline_config as _pc
    from agile_sdlc_crew.quality import image_vuln as _iv
    if not (_pc.get("CREW_TECHDEBT") and _pc.get("CREW_TECHDEBT_IMAGE_VULN")):
        return
    try:
        _iv.start_poller(lambda: AzureDevOpsClient(), interval_h=lambda: _pc.get("CREW_TECHDEBT_IMAGE_VULN_SCAN_H"))
    except Exception as e:
        pipeline_log.warning(f"Taban imaj güvenliği yoklayıcısı başlatılamadı: {e}")
    try:        # elle başlatılan gidermenin zinciri (taşıma / etiket PR'ları, izleme) kendiliğinden yürüsün
        _iv.start_follow_poller(lambda: AzureDevOpsClient(),
                                interval_min=lambda: _pc.get("CREW_TECHDEBT_UPGRADE_POLL_MIN"))
    except Exception as e:
        pipeline_log.warning(f"Giderme takibi başlatılamadı: {e}")


# ── Backlog refinement (Scrum faz 6; backlog_refinement.py) ──

class RefinementActionRequest(BaseModel):
    work_item_id: str
    action: str  # comment | sp | tag_add | tag_remove | questions


def _refinement_knobs() -> dict:
    from agile_sdlc_crew import pipeline_config as _pc
    return {
        "enabled": bool(_pc.get("CREW_BACKLOG_REFINEMENT")),
        "min_score": int(_pc.get("CREW_REFINEMENT_MIN_SCORE")),
        "stale_days": int(_pc.get("CREW_REFINEMENT_STALE_DAYS")),
        "min_desc_chars": int(_pc.get("CREW_MIN_WI_CONTENT_CHARS")),
        "write_enabled": bool(_pc.get("CREW_REFINEMENT_WRITE")),
        "llm_enabled": bool(_pc.get("CREW_REFINEMENT_LLM")),
    }


@app.get("/api/refinement")
async def backlog_refinement(team: str = "", iteration_path: str = "", scope: str = "backlog"):
    """Definition of Ready raporu: Proposed durumdaki User Story/Bug/Task işleri
    deterministik kontrolden geçer (LLM yok). scope=sprint → iteration_path;
    scope=backlog → takımın alan yolu altındaki tüm Proposed işler. Salt okunur."""
    from agile_sdlc_crew import backlog_refinement as _br
    k = _refinement_knobs()
    if not k["enabled"]:
        return JSONResponse({"error": "Backlog refinement kapali (CREW_BACKLOG_REFINEMENT)"}, status_code=409)
    scope = "sprint" if scope == "sprint" else "backlog"
    if scope == "sprint" and not iteration_path.strip():
        return JSONResponse({"error": "Sprint kapsamı için iteration_path gerekli"}, status_code=400)
    if scope == "backlog" and not team.strip():
        return JSONResponse({"error": "Backlog kapsamı için team gerekli"}, status_code=400)
    try:
        client = AzureDevOpsClient()
        rep = await asyncio.to_thread(
            _br.build_report, client, team=team.strip(), iteration_path=iteration_path.strip(), scope=scope,
            min_score=k["min_score"], stale_days=k["stale_days"], min_desc_chars=k["min_desc_chars"],
            base_url=_wi_base_url(),
        )
        rep["write_enabled"] = k["write_enabled"]
        rep["llm_enabled"] = k["llm_enabled"]
        return JSONResponse(rep)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/refinement/action")
async def backlog_refinement_action(req: RefinementActionRequest):
    """Tek WI için insan tetikli eylem. comment/sp/tag_* → CREW_REFINEMENT_WRITE;
    questions → CREW_REFINEMENT_LLM (İş Analisti tek çağrı, job_kind='refinement';
    WRITE de açıksa yorum olarak yazılır). Durum değişmez, kuyruğa alınmaz."""
    from agile_sdlc_crew import backlog_refinement as _br
    k = _refinement_knobs()
    if not k["enabled"]:
        return JSONResponse({"error": "Backlog refinement kapali (CREW_BACKLOG_REFINEMENT)"}, status_code=409)
    wi = (req.work_item_id or "").strip()
    if not _re.match(r"^\d{1,10}$", wi):
        return JSONResponse({"error": "Gecersiz Work Item ID"}, status_code=400)
    act = (req.action or "").strip()
    if act not in ("comment", "sp", "tag_add", "tag_remove", "questions"):
        return JSONResponse({"error": "Gecersiz eylem"}, status_code=400)
    if act != "questions" and not k["write_enabled"]:
        return JSONResponse({"error": "Yazma eylemleri kapali (CREW_REFINEMENT_WRITE)"}, status_code=409)
    if act == "questions" and not k["llm_enabled"]:
        return JSONResponse({"error": "Soru uretimi kapali (CREW_REFINEMENT_LLM)"}, status_code=409)
    try:
        client = AzureDevOpsClient()
        common = dict(min_score=k["min_score"], stale_days=k["stale_days"], min_desc_chars=k["min_desc_chars"])
        if act == "questions":
            job_id = db.create_job(wi, use_hal=False)
            db.update_job(job_id, job_kind="refinement")
            db.start_job(job_id)
            try:
                res = await asyncio.to_thread(_br.generate_questions, client, int(wi), job_id=job_id,
                                              post=k["write_enabled"], **common)
                db.complete_job(job_id)
            except Exception:
                db.fail_job(job_id, "refinement soru uretimi basarisiz")
                raise
            res["job_id"] = job_id
            res.pop("raw", None)
            return JSONResponse(res)
        row, _item = await asyncio.to_thread(_br.assess_single, client, int(wi), base_url=_wi_base_url(), **common)
        if act == "comment":
            await asyncio.to_thread(_br.post_gaps_comment, client, row)
            return JSONResponse({"ok": True, "action": act, "row": row, "message": "Eksikler WI yorumu olarak yazıldı"})
        if act == "sp":
            field = await asyncio.to_thread(_br.write_suggested_sp, client, row)
            if not field:
                return JSONResponse({"ok": False, "action": act, "row": row,
                                     "message": "SP yazılmadı: WI'da tahmin var ya da öneri yok"})
            row["sp"] = float(row["suggest_sp"])
            return JSONResponse({"ok": True, "action": act, "row": row, "message": f"SP {row['suggest_sp']} yazıldı ({field})"})
        tags = await asyncio.to_thread(_br.set_tag, client, int(wi), _br.NEEDS_TAG, act == "tag_add")
        row["tagged"] = act == "tag_add"
        return JSONResponse({"ok": True, "action": act, "row": row, "tags": tags,
                             "message": ("Etiket eklendi: " if act == "tag_add" else "Etiket kaldırıldı: ") + _br.NEEDS_TAG})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── Static files ──
if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR), html=False), name="static")


# ── Queue Worker ──

_wi_mark_lock = threading.Lock()


def _wi_lifecycle_on() -> bool:
    from agile_sdlc_crew import pipeline_config as _pc
    try:
        return bool(_pc.get("CREW_WI_LIFECYCLE"))
    except Exception:  # noqa: BLE001
        return False


def _wi_mark_queued_jobs():
    """Kuyruğa alınan pipeline işlerinin WI'ını To Do'ya ("ilerletilecek") taşı,
    önceki durumu jobs.wi_state_before'a yaz (sorun olursa oraya dönülür).
    In Progress'e yalnızca worker işi kuyruktan ALINCA geçer (_wi_mark_started).
    Kullanıcı kararı 2026-11-03: kuyruktaki tüm kartlar aynı anda In Progress
    görünmesin — yalnız o an işlenen iş In Progress'te olsun."""
    if not _wi_lifecycle_on() or not _wi_mark_lock.acquire(blocking=False):
        return
    try:
        from agile_sdlc_crew import wi_lifecycle as _wl
        from agile_sdlc_crew.tools.azure_devops_base import AzureDevOpsClient
        rows = db.list_unmarked_queued_jobs()
        client = AzureDevOpsClient() if rows else None
        for r in rows:
            try:
                before = _wl.mark_queued(client, r["work_item_id"], logger=pipeline_log.info)
            except Exception as e:  # noqa: BLE001
                pipeline_log.warning(f"  🗂️ Kuyruk: WI #{r['work_item_id']} durumu taşınamadı: {e}")
                before = ""
            db.set_wi_state_before(r["id"], before or "")
    except Exception as e:  # noqa: BLE001
        pipeline_log.warning(f"  🗂️ Kuyruk WI işaretleme hatası: {e}")
    finally:
        _wi_mark_lock.release()


def _wi_tracked(job: dict) -> bool:
    """Yaşam döngüsünün izlediği iş mi (list_unmarked_queued_jobs ile aynı süzgeç). upgrade_bump
    izlenmez: WI'ı yükseltmenin izleme Task'ıdır, board durumları arasında taşınmamalı."""
    return (not job.get("dry_run") and not job.get("kickoff_only")
            and (job.get("job_kind") or "pipeline") in ("pipeline", "modern_fix"))


def _wi_start_job(job: dict) -> None:
    """İşi running'e al ve WI'ını In Progress'e taşı.

    Kilit: süren bir kuyruk işaretleme turu bitmeden iş başlamaz — aksi hâlde
    tur, az önce In Progress'e geçen kartı To Do'ya geri yazabilirdi. Kilit
    altında status=running olduktan sonra hiçbir tur bu işi seçmez."""
    job_id = job["id"]
    with _wi_mark_lock:
        db.start_job(job_id)
        fresh = db.get_job(job_id) or job
    if not (_wi_lifecycle_on() and _wi_tracked(fresh)):
        return
    try:
        from agile_sdlc_crew import wi_lifecycle as _wl
        from agile_sdlc_crew.tools.azure_devops_base import AzureDevOpsClient
        before, _ = _wl.mark_started(AzureDevOpsClient(), fresh["work_item_id"], logger=pipeline_log.info)
        # Kuyruk turu bu işi hiç görmediyse (yaşam döngüsü sonradan açıldı, Azure
        # okunamadı) dönülecek durum işin başladığı andaki hâldir.
        if not fresh.get("wi_state_before") and before:
            db.set_wi_state_before(job_id, before)
    except Exception as e:  # noqa: BLE001 — WI durumu işi asla durdurmaz
        pipeline_log.warning(f"  🗂️ WI #{fresh.get('work_item_id')} In Progress'e taşınamadı: {e}")


def _wi_revert_async(work_item_id: str, initial: str, why: str):
    """Kuyruktan silinen / sunucu restart'ında yarım kalan iş: WI'ı geri al."""
    if not (_wi_lifecycle_on() and (initial or "").strip()):
        return

    def _run():
        try:
            from agile_sdlc_crew import wi_lifecycle as _wl
            from agile_sdlc_crew.tools.azure_devops_base import AzureDevOpsClient
            if _wl.revert_to(AzureDevOpsClient(), work_item_id, initial, logger=pipeline_log.info):
                pipeline_log.info(f"  🗂️ WI #{work_item_id} geri alındı ({why})")
        except Exception as e:  # noqa: BLE001
            pipeline_log.warning(f"  🗂️ WI #{work_item_id} geri alınamadı ({why}): {e}")

    threading.Thread(target=_run, daemon=True).start()


def _ensure_worker():
    """Worker thread yoksa baslat."""
    global _worker_thread
    threading.Thread(target=_wi_mark_queued_jobs, daemon=True).start()
    with _worker_lock:
        if _worker_thread and _worker_thread.is_alive():
            return
        _worker_thread = threading.Thread(target=_queue_worker, daemon=True)
        _worker_thread.start()


def _queue_worker():
    """Kuyruktan is al ve sirayla calistir."""
    while True:
        job = db.get_next_queued_job()
        if not job:
            time.sleep(3)
            continue

        job_id = job["id"]
        work_item_id = job["work_item_id"]
        use_hal = bool(job["use_hal"])
        kickoff_only = bool(job.get("kickoff_only") or 0)
        kickoff_feedback = job.get("kickoff_feedback") or ""

        try:
            from agile_sdlc_crew.main import run_pipeline
            from agile_sdlc_crew.dashboard import StatusTracker

            if (job.get("job_kind") or "pipeline") == "modern_fix":
                # Araç düzeltmesi (Go modernize / ruff): LLM developer yok, yalnız inceleme
                from agile_sdlc_crew.quality import modern_fix
                _wi_start_job(job)
                modern_fix.run(job_id, work_item_id)
                db.complete_job(job_id)
                continue

            if (job.get("job_kind") or "pipeline") == "upgrade_bump":
                # Sürüm adımı: tek adım, beklemez. WI yaşam döngüsü bu türü izlemez (_wi_tracked) —
                # _wi_start_job yalnız işi running'e alır, izleme Task'ının durumuna dokunmaz.
                from agile_sdlc_crew.quality import upgrade_bump
                _wi_start_job(job)
                upgrade_bump.run(job_id)
                db.complete_job(job_id)
                continue

            _wi_start_job(job)
            tracker = StatusTracker()
            run_pipeline(
                work_item_id,
                use_hal=use_hal,
                tracker=tracker,
                job_id=job_id,
                kickoff_only=kickoff_only,
                kickoff_feedback=kickoff_feedback,
            )
            db.complete_job(job_id)

        except Exception as e:
            # NeedsHumanReview 'basarisiz' DEGIL: pipeline kullanilabilir is
            # uretti, kendi kalite kapisini gecemedi. Durum flow icinde
            # 'needs_human' olarak yazildi ve PR acik birakildi — fail_job ile
            # EZMEYELIM, aksi halde is sayimlarda basarisiz gorunur ve acik PR'in
            # neden orada oldugu kaybolur.
            from agile_sdlc_crew.flow import NeedsHumanReview
            if isinstance(e, NeedsHumanReview):
                pipeline_log.info(
                    f"Job #{job_id} (WI #{work_item_id}) insan mudahalesine devredildi: {e}"
                )
            else:
                db.fail_job(job_id, str(e))
                pipeline_log.error(f"Job #{job_id} (WI #{work_item_id}) basarisiz: {e}")


# ── Startup ──

@app.on_event("startup")
async def startup():
    db.init_db()
    # Orphan running job'lari temizle (sunucu restart oncesinde takili kalmislar)
    try:
        _orphan_rows = db.list_running_jobs()
    except Exception:  # noqa: BLE001
        _orphan_rows = []
    orphan = db.fail_orphan_running_jobs()
    for _r in _orphan_rows:
        _wi_revert_async(_r["work_item_id"], _r.get("wi_state_before") or "", "sunucu yeniden başladı")
    if orphan:
        pipeline_log.info(f"Sunucu baslatildi: {orphan} takili kalmis is failed olarak isaretlendi")

    # ── Model config drift dogrulamasi ────────────────────────────────────
    # Gozlemlenemeyen config kayan config'tir: litellm custom provider'a model'i
    # prefix'i soyarak gecirdigi icin `--model` hic eklenmiyordu ve TUM agent'lar
    # CLI default'unda kosuyordu; agent_llm_overrides.yaml'daki sonnet ayarlari
    # AYLARCA sessizce yok sayildi. Bu sinifi ancak calisan bir dogrulama yakalar.
    # Deploy basina ~$0.45, job basina DEGIL. Env: CREW_STARTUP_MODEL_CHECK.
    if os.environ.get("CREW_STARTUP_MODEL_CHECK", "0") not in ("0", "false", "False", ""):
        try:
            from agile_sdlc_crew.llm.resolver import assert_models_reachable
            probs = assert_models_reachable()
            for p in probs:
                pipeline_log.error(f"MODEL CONFIG UYUSMAZLIGI: {p}")
            if not probs:
                pipeline_log.info("Model config dogrulandi — istenen modeller CLI'a ulasiyor")
        except Exception as e:
            pipeline_log.warning(f"Model dogrulama atlandi: {e}")

    _ensure_worker()


# ── Entry point ──

def main():
    import uvicorn
    print("=" * 60)
    print("  Tempo - Server v3")
    print("  Dashboard: http://localhost:8765")
    print("  API:       http://localhost:8765/api/jobs")
    print(f"  Access log : {ACCESS_LOG}")
    print(f"  Pipeline log: {PIPELINE_LOG}")
    print("=" * 60)

    log_config = uvicorn.config.LOGGING_CONFIG
    log_config["handlers"]["access_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": str(ACCESS_LOG),
        "maxBytes": 5_000_000,
        "backupCount": 3,
        "formatter": "access",
    }
    # Access loglarini SADECE dosyaya yaz — console'a dusmesin
    # (crew_server.log'u kirletiyordu)
    log_config["loggers"]["uvicorn.access"]["handlers"] = ["access_file"]

    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info", log_config=log_config)


if __name__ == "__main__":
    main()
