"""PHP modernleştirme — teknik borç aşama 2a.

Repo 8.4 imajında koşuyor ama kod 7.4 gibi yazılmış: tipsiz property, sabit
grubu sınıfları, dizi şekli dönen metotlar, `strpos(...) !== false`. Burada:

* hedef PHP sürümü FLODevOps imajından (`FROM …/php-8-4:1.0`; birden çok imaj
  → en düşük), yoksa composer.json alt sınırı, yoksa repo taranmaz;
* `config/php_modern_rules.yaml` kataloğu: kural başına sürüm, sınıf, ayrıntı,
  avantajlar, riskler, önce/sonra; yalnız hedefin sunduğu kurallar önerilir;
* tarama `php_modern_scan.php` (token_get_all) ile, LLM yok; gruplama/skor/
  dedup Sonar hattıyla aynı; Task'lar `techdebt` hattında açılır.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import math
import os
import threading
from collections import Counter
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agile_sdlc_crew.quality import app_map

log = logging.getLogger("pipeline")

_CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
RULES_PATH = _CONFIG_DIR / "php_modern_rules.yaml"
TARGETS_CACHE_PATH = _CONFIG_DIR / "quality_php_targets.yaml"

SOURCE = "php_modern"
KINDS = ("deprecation", "mechanical", "structural", "report")
BREAKS = ("error", "behavior", "deprecation")
WEIGHT = {"deprecation": 20, "structural": 10, "mechanical": 8, "report": 0}


# ── Katalog ──────────────────────────────────────────────────────────────

@dataclass
class Rule:
    key: str
    since: tuple[int, int]
    kind: str
    title: str
    summary: str
    advantages: list[str]
    risks: list[str]
    before: str
    after: str
    ref: str
    unit: str = "file"
    auto: bool = False
    sp_unit: int = 1
    rector: str = ""
    fixer: str = ""  # "tempo": kendi deterministik düzelticimiz (Rector karşılığı yok)
    # Bulgu satırına dar bir pencerede (±birkaç satır) çözülebilir mi — araç kaçırırsa kalan yeri
    # LLM pencereyle düzeltir. switch→match, promotion, dinamik property: sınıf/blok düzeyinde → hayır.
    line_local: bool = True
    # Yükseltmeyi etkiler mi: ""|error (hedefte çalışmaz)|behavior (sessiz davranış değişir)|deprecation (uyarı)
    breaks: str = ""
    fix_min: tuple[int, int] = (7, 0)  # düzeltmenin çalıştığı en düşük PHP sürümü
    requires: list[str] = field(default_factory=list)            # PHP eklentileri
    requires_if: dict[str, list[str]] = field(default_factory=dict)  # bulunan yerde geçen ad → eklentiler
    # Sürüm yükseltme dalının (katalog v4) EKLEDİĞİ kural: modernleştirme hattında yalnız CREW_TECHDEBT_UPGRADE
    # açıkken görünür (yeni davranış varsayılan kapalı); yükseltme hattı her zaman görür.
    upgrade_catalog: bool = False

    @property
    def since_str(self) -> str:
        return f"{self.since[0]}.{self.since[1]}"

    @property
    def weight(self) -> int:
        return WEIGHT.get(self.kind, 0)


def _ver(s) -> tuple[int, int]:
    m = re.match(r"^\s*(\d+)\.(\d+)", str(s))
    if not m:
        raise ValueError(f"PHP sürümü anlaşılamadı: {s!r}")
    return int(m.group(1)), int(m.group(2))


def load_rules(path: Path = RULES_PATH) -> list[Rule]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: list[Rule] = []
    for r in data.get("rules") or []:
        kind = str(r.get("kind") or "")
        if kind not in KINDS:
            raise ValueError(f"php_modern kuralı {r.get('key')}: kind geçersiz ({kind})")
        breaks = str(r.get("breaks") or "")
        if breaks and breaks not in BREAKS:
            raise ValueError(f"php_modern kuralı {r.get('key')}: breaks geçersiz ({breaks})")
        out.append(Rule(
            key=str(r["key"]), since=_ver(r["since"]), kind=kind, title=str(r.get("title") or ""),
            summary=str(r.get("summary") or ""), advantages=[str(x) for x in r.get("advantages") or []],
            risks=[str(x) for x in r.get("risks") or []], before=str(r.get("before") or "").rstrip("\n"),
            after=str(r.get("after") or "").rstrip("\n"), ref=str(r.get("ref") or ""),
            unit=str(r.get("unit") or "file"),
            # structural / report asla otonom değil — YAML ne derse desin
            auto=bool(r.get("auto")) and kind in ("deprecation", "mechanical"),
            sp_unit=int(r.get("sp_unit") or 0), rector=str(r.get("rector") or ""),
            breaks=breaks, fix_min=_ver(r.get("fix_min") or "7.0"),
            fixer=str(r.get("fixer") or ""), line_local=bool(r.get("line_local", True)),
            requires=[str(x) for x in r.get("requires") or []],
            requires_if={str(k): [str(x) for x in v or []] for k, v in (r.get("requires_if") or {}).items()},
            upgrade_catalog=bool(r.get("upgrade_catalog")),
        ))
    return out


def rules_version(path: Path = RULES_PATH) -> str:
    try:
        return str((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("version") or "0")
    except (OSError, yaml.YAMLError):
        return "0"


def _upgrade_on() -> bool:
    from agile_sdlc_crew import pipeline_config as pc
    try:
        return bool(pc.get("CREW_TECHDEBT_UPGRADE"))
    except Exception:  # noqa: BLE001 — ayar okunamazsa yeni davranış kapalı
        return False


def lane_rules(rules, *, upgrade_lane: bool = False) -> list[Rule]:
    """Hattın görebileceği kurallar — TEK yüklem: modernleştirme hattı (tarama, alım, Teknik borç listesinden Rector
    kapsamı) CREW_TECHDEBT_UPGRADE kapalıyken `upgrade_catalog` kurallarını görmez; yükseltme hattı hep görür."""
    if upgrade_lane or _upgrade_on():
        return list(rules)
    return [r for r in rules if not getattr(r, "upgrade_catalog", False)]


def applicable(rules: list[Rule], version: str | None, *, upgrade_lane: bool = False) -> list[Rule]:
    """Yalnız hedef sürümün sunduğu kurallar (since ≤ hedef), hattın görebildikleri arasından (lane_rules)."""
    if not version:
        return []
    v = _ver(version)
    return [r for r in lane_rules(rules, upgrade_lane=upgrade_lane) if r.since <= v]


# ── Hedef sürüm ──────────────────────────────────────────────────────────

_IMAGE = re.compile(r"(?:^|/)php[-:]?(\d+)[-.](\d+)(?:[-:.]|$)")
_FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", re.M | re.I)
_COMPOSER_PHP = re.compile(r"(\d+)\.(\d+)")


def parse_php_image(image: str) -> tuple[int, int] | None:
    """`…/php-8-4:1.0` → (8, 4); `php:8.3-fpm` → (8, 3); PHP imajı değilse None."""
    m = _IMAGE.search((image or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _read_yaml(path: Path) -> dict:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}


def _dockerfile_versions(client, repo: str, amap: dict, index: dict | None = None,
                         per_src: list | None = None) -> tuple[list[tuple[int, int]], list[str]]:
    """Repoyu çalıştıran FLODevOps production servislerinin PHP imajları. Kaynaklar: app_map
    (New Relic adı olan servisler) + build_index (Jenkinsfile'ı repoyu çeken tüm servisler —
    flo-dashboard'un anatolia servisi app_map'te yok, yalnız russia vardı). `per_src`'e her
    servisin sürümü yazılır: liste hangi servisin hedefi belirlediğini gösterebilsin."""
    srcs = sorted({e.get("src", "") for e in amap.values()
                   if isinstance(e, dict) and (e.get("repo") or "").lower() == repo.lower() and e.get("src")})
    known = {s.strip("/") for s in srcs}
    from_index = {}
    for e in (index or {}).get(repo.lower(), []):
        src = str(e.get("src") or "").strip("/")
        if src and src not in known:
            from_index[src] = list(e.get("images") or [])
    versions: list[tuple[int, int]] = []
    images: list[str] = []

    def _add(src, imgs):
        for img in imgs:
            v = parse_php_image(img)
            if v:
                versions.append(v)
                if img not in images:
                    images.append(img)
                if per_src is not None:
                    per_src.append({"src": src, "version": f"{v[0]}.{v[1]}", "image": img})
    for src in srcs:
        devrepo, _, path = src.partition("/")
        _add(src, _FROM.findall(app_map._read(client, devrepo, "/" + path.strip("/") + "/Dockerfile") or ""))
    for src, imgs in sorted(from_index.items()):
        _add(src, imgs)
    return versions, images


_NOT_APP_DIRS = {"vendor", "node_modules"}


def composer_paths(root: Path) -> list[Path]:
    """Kökteki ve bir alt dizindeki composer.json'lar. flo-dashboard gibi repolarda uygulama
    kökte değil (`main/composer.json`, `ru/`); yalnız köke bakınca repo PHP sayılmıyordu."""
    root = Path(root)
    out = [root / "composer.json"] if (root / "composer.json").is_file() else []
    try:
        subs = sorted(d for d in root.iterdir() if d.is_dir() and not d.name.startswith(".")
                      and d.name not in _NOT_APP_DIRS)
    except OSError:
        subs = []
    out += [d / "composer.json" for d in subs if (d / "composer.json").is_file()]
    return out


def is_php_repo(root: Path) -> bool:
    """composer.json (kökte ya da bir alt dizinde) veya kökte .php dosyası."""
    root = Path(root)
    if composer_paths(root):
        return True
    try:
        return any(f.suffix == ".php" and f.is_file() for f in root.iterdir())
    except OSError:
        return False


def _composer_version(repo_root: Path | None) -> tuple[int, int] | None:
    if not repo_root:
        return None
    found = []
    for path in composer_paths(repo_root):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        req = str(((data or {}).get("require") or {}).get("php") or "")
        found += [(int(a), int(b)) for a, b in _COMPOSER_PHP.findall(req)]
    return min(found) if found else None


_TARGETS_V = 2  # önbellek kaydı biçimi; eski kayıtlar (yalnız app_map, per_src yok) yeniden kurulur


def target_version(client, repo: str, *, app_map_cache: dict | None = None, repo_root: Path | None = None,
                   cache_path: Path = TARGETS_CACHE_PATH, max_age_h: int = 24, write_cache: bool = True,
                   index: dict | None = None) -> dict:
    """{"version": "8.4"|None, "images": [...], "source": "dockerfile"|"composer"|None, "per_src": [...]}.
    Birden çok imaj → EN DÜŞÜK sürüm: aynı kod her serviste çalışır, yüksek alınırsa düşük
    imajlı servise (ör. 7.4) o sürümde olmayan yapı (match) önerilir ve orada kırılır."""
    cached = _read_yaml(cache_path)
    hit = (cached.get("repos") or {}).get(repo)
    if (hit and hit.get("v") == _TARGETS_V and max_age_h > 0
            and time.time() - float(hit.get("built_at") or 0) < max_age_h * 3600):
        return {"version": hit.get("version"), "images": list(hit.get("images") or []), "source": hit.get("source"),
                "per_src": list(hit.get("per_src") or [])}
    amap = app_map_cache if app_map_cache is not None else app_map.load_map(client)
    per_src: list[dict] = []
    versions, images = _dockerfile_versions(client, repo, amap, index, per_src)
    if versions:
        v = min(versions)
        res = {"version": f"{v[0]}.{v[1]}", "images": images, "source": "dockerfile", "per_src": per_src}
    else:
        cv = _composer_version(repo_root)
        res = ({"version": f"{cv[0]}.{cv[1]}", "images": [], "source": "composer", "per_src": []} if cv
               else {"version": None, "images": [], "source": None, "per_src": []})
    if write_cache:
        try:
            cached.setdefault("repos", {})[repo] = {**res, "built_at": time.time(), "v": _TARGETS_V}
            cache_path.write_text(yaml.safe_dump(cached, allow_unicode=True), encoding="utf-8")
        except OSError as e:
            log.warning(f"⚠️ php_modern: hedef sürüm önbelleği yazılamadı: {e}")
    return res


# ── Tarama ───────────────────────────────────────────────────────────────

SCAN_PHP = Path(__file__).resolve().parent / "php_modern_scan.php"
DEFAULT_EXCLUDE = "vendor,node_modules,app/Themes,tmp,webroot,public,storage,cache,Test,tests"
MODULE_DEPTH = 2


def module_of(rel_path: str, depth: int = MODULE_DEPTH) -> str:
    parts = rel_path.replace("\\", "/").split("/")
    dirs = parts[:-1]
    return "/".join(dirs[:depth]) if dirs else "."


def _head_sha(root: Path) -> str:
    import subprocess
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def scan_repo(repo_root: Path, *, exclude: list[str] | None = None, php_bin: str = "php", timeout: int = 300) -> dict:
    """php_modern_scan.php'yi koştur. php yok / hata / bozuk JSON → QualitySourceError
    (kısmi veriyle liste gösterilmez)."""
    import subprocess
    from agile_sdlc_crew.quality.model import QualitySourceError
    root = Path(repo_root)
    if not root.is_dir():
        raise QualitySourceError(f"Repo dizini yok: {root}")
    ex = DEFAULT_EXCLUDE.split(",") if exclude is None else list(exclude)
    try:
        r = subprocess.run([php_bin, "-d", "display_errors=stderr", str(SCAN_PHP), str(root), ",".join(ex)],
                           capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise QualitySourceError(f"PHP bulunamadı ({php_bin}) — CREW_PHP_BIN ayarlayın") from e
    except subprocess.TimeoutExpired as e:
        raise QualitySourceError(f"Tarama {timeout} sn içinde bitmedi") from e
    if r.returncode != 0:
        raise QualitySourceError(f"Tarayıcı hata verdi (kod {r.returncode}): {(r.stderr or r.stdout)[-400:]}")
    try:
        data = json.loads(r.stdout)
    except ValueError as e:
        raise QualitySourceError(f"Tarayıcı çıktısı okunamadı: {r.stdout[:200]!r}") from e
    from agile_sdlc_crew.quality.render import mask_secrets
    hits = []
    for h in data.get("hits") or []:
        h = dict(h)
        h["module"] = module_of(h.get("file", ""))
        # Satır metni kimlik doğrulamasız /scan yanıtına ve önbelleğe gider: `private $apiKey = '…'`
        # gibi satırlar tipsiz property kuralına takılır → daha burada maskelenir.
        h["text"] = mask_secrets(str(h.get("text") or ""))[:200]
        hits.append(h)
    return {"files": int(data.get("files") or 0), "sha": _head_sha(root), "hits": hits,
            "adoption": data.get("adoption") or {}, "errors": data.get("errors") or []}


# ── Gruplama / skor / dedup ──────────────────────────────────────────────

def fingerprint(repo: str, rule: str, where: str, source: str = SOURCE) -> str:
    from agile_sdlc_crew.quality.rank import cap_fingerprint
    return cap_fingerprint(f"{source}:{repo}:{rule}:{where}")


def _units(hits: list[dict], rules_by_key: dict[str, Rule], repo: str, source: str = SOURCE) -> tuple[list, dict]:
    """Kural birimine göre Group'lar: file birimi dosya başına, module birimi modül başına.
    report kuralları grup üretmez, yalnız özete girer."""
    from agile_sdlc_crew.quality.model import Finding, Group
    by: dict[str, Group] = {}
    summary: dict[str, dict] = {}
    for h in hits:
        r = rules_by_key.get(h.get("rule", ""))
        if r is None:
            continue
        s = summary.setdefault(r.key, {"count": 0, "_files": set(), "_modules": set(), "kind": r.kind, "auto": r.auto,
                                        "title": r.title, "since": r.since_str, "unit": r.unit, "sp_unit": r.sp_unit})
        s["count"] += 1
        s["_files"].add(h["file"])
        s["_modules"].add(h.get("module") or module_of(h["file"]))
        if r.kind == "report":
            continue
        where = h["file"] if r.unit == "file" else (h.get("module") or module_of(h["file"]))
        fp = fingerprint(repo, r.key, where, source)
        g = by.get(fp)
        if g is None:
            label = where.rsplit("/", 1)[-1] if r.unit == "file" else where
            g = by[fp] = Group(source=source, repo=repo, title=f"{r.title} — {label}", fingerprints=[fp], findings=[],
                               needs_human=r.kind == "structural",
                               human_reason=("Tasarım kararı: " + (r.risks[0] if r.risks else "")) if r.kind == "structural" else "")
        f = next((x for x in g.findings if x.file == h["file"]), None)
        if f is None:
            f = Finding(source=source, repo=repo, file=h["file"], rule=r.key, rule_name=r.title, count=0, lines=[],
                        message="")
            g.findings.append(f)
        f.count += 1
        f.lines.append(int(h.get("line") or 0))
        # satır metinleri: render "bulunan yerler" için (dosya:satır → metin)
        f.uris.append(f"{h.get('line') or 0}|{h.get('text') or ''}")
    for k, s in summary.items():
        s["files"] = len(s.pop("_files"))
        s["modules"] = len(s.pop("_modules"))
    for g in by.values():
        r = rules_by_key[g.findings[0].rule]
        g.score = r.weight * (1 + math.log10(max(1, g.total)))
        # modül birimi (yapısal): katalogdaki sp_unit TAVAN, küçük modül daha az (her modüle 5 SP
        # verince channel'da 20 yapısal iş 100 SP çıkıyordu)
        g.sp = (min(MODERN_SP_MAX, max(1, r.sp_unit), 2 if g.total <= 10 else (3 if g.total <= 40 else r.sp_unit))
                if r.unit == "module" else max(1, r.sp_unit))
    return list(by.values()), summary


# Eklentinin üretimde var olduğuna dair repo kanıtı: composer'da ext-<ad> şartı / polyfill,
# ya da uygulama kodunda (vendor hariç) o eklentinin API'si zaten kullanılıyor.
# git grep -E POSIX ERE ister (\b / \s yok)
EXT_EVIDENCE = {
    "mbstring": r"(^|[^A-Za-z0-9_])mb_[a-z_]+[[:space:]]*\(",
    "intl": r"(NumberFormatter|IntlDateFormatter|Collator|Transliterator|Normalizer)",
    "iconv": r"(^|[^A-Za-z0-9_])iconv[[:space:]]*\(",
}


def ext_available(root: Path, ext: str) -> bool:
    import subprocess
    root = Path(root)
    for cj in composer_paths(root):
        for name in ("composer.json", "composer.lock"):
            try:
                txt = (cj.parent / name).read_text(encoding="utf-8")
            except OSError:
                continue
            if f'"ext-{ext}"' in txt or f"symfony/polyfill-{ext}" in txt:
                return True
    pat = EXT_EVIDENCE.get(ext)
    if not pat:
        return False
    try:
        r = subprocess.run(["git", "grep", "-q", "-E", pat, "HEAD", "--", "*.php", ":(exclude,glob)**/vendor/**",
                            ":(exclude,glob)**/node_modules/**"],
                           cwd=str(root), capture_output=True, timeout=30)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def _ext_checker(root: Path):
    seen: dict[str, bool] = {}

    def ok(ext: str) -> bool:
        if ext not in seen:
            seen[ext] = ext_available(root, ext)
        return seen[ext]
    return ok


def _devops_requests(client, repo: str, picked: list, rows: list[dict], cfg: dict) -> list[dict]:
    """Altyapı ön koşullu Task'lar için DevOps takımına ayrı iş (eklenti başına tek iş, her
    Task'a Predecessor bağı). CREW_DEVOPS_REQUESTS kapalıysa açılmaz."""
    from agile_sdlc_crew import devops_request as dr
    from agile_sdlc_crew import pipeline_config as pc
    from agile_sdlc_crew.quality import intake
    if not pc.get("CREW_DEVOPS_REQUESTS"):
        return []
    out: list[dict] = []
    deps_cache: list | None = None
    for g, row in zip(picked, rows):
        if not g.infra or not row.get("id"):
            continue
        exts = sorted(i.split(":", 1)[1] for i in g.infra if i.startswith("ext:"))
        if not exts:
            continue
        try:
            if deps_cache is None:
                deps_cache = dr.deployments(client, repo)
            body = dr.ext_request_body(repo=repo, exts=exts, deps=deps_cache, source_wi=row["id"],
                                       reason=f"Teknik borç işi ({g.title}) kodda bu eklentinin fonksiyonlarını kullanacak; "
                                              "repoda eklentinin üretimde yüklü olduğuna dair kanıt yok.")
            res = dr.open_request(client, team=pc.get("CREW_DEVOPS_TEAM") or "DevOps",
                                  title=f"[{repo}] PHP eklentisi: {', '.join(exts)}", body_html=body,
                                  source_wi=row["id"], key=f"ext:{repo}:{'+'.join(exts)}",
                                  task_fields=cfg.get("task_fields") or intake.load_task_fields())
            out.append({"task": row["id"], "devops": res["id"], "created": res["created"], "exts": exts})
        except Exception as e:  # noqa: BLE001 — Task açıldı; DevOps isteği elle de açılabilir
            log.warning(f"  🛠️ DevOps isteği açılamadı ({repo} {exts}): {e}")
            out.append({"task": row["id"], "error": str(e), "exts": exts})
    return out


def _missing_exts(u, r: Rule, ext_ok) -> list[str]:
    need = list(r.requires)
    texts = " ".join(uri for f in u.findings for uri in f.uris)
    for name, exts in r.requires_if.items():
        if name in texts:
            need += exts
    return [e for e in dict.fromkeys(need) if not (ext_ok and ext_ok(e))]


# Aynı öneri her yerde aynı düzenleme: TEK iş (Task) — kullanıcı kararı (2026-10-30). Eskiden
# dosya başına 1 SP toplanıyor ve ≤5 dosyalık paketlere bölünüyordu: webservice'te 150 dosya
# 64 SP, `strpos → str_contains` tek başına 14 iş / 40 SP. SP iş miktarından (yer sayısı), en
# çok 8; araç uygulayan dillerde (Go/Python) iş yalnız inceleme olduğu için daha düşük.
MODERN_SP_MAX = 8


def modern_sp(occurrences: int, tool_fix: bool = False) -> int:
    if tool_fix:
        steps = ((200, 1), (1000, 2), (3000, 3))
    else:
        steps = ((20, 1), (60, 2), (150, 3), (400, 5))
    for limit, sp in steps:
        if occurrences <= limit:
            return sp
    return MODERN_SP_MAX if not tool_fix else 5


def structural_sp(occurrences: int) -> int:
    """Tasarım kararı gerektiren iş: kapsamı insan belirler; SP yer sayısından, en çok 8."""
    for limit, sp in ((10, 2), (40, 3), (150, 5)):
        if occurrences <= limit:
            return sp
    return MODERN_SP_MAX


def pack_modern(units: list, *, source: str, tool_fix: bool = False, tool_rules: set | frozenset = frozenset()) -> list:
    """Aynı repo + kural (+ insan/altyapı durumu) birimlerini TEK işte topla — dosya birimleri de
    modül birimleri de. SP yer sayısından, en çok MODERN_SP_MAX. Parmak izleri birim başına kalır
    (dedup dosya/modül düzeyinde çalışmaya devam eder)."""
    from agile_sdlc_crew.quality.model import Group
    buckets: dict[tuple, list] = {}
    for u in units:
        buckets.setdefault((u.repo, u.findings[0].rule, u.needs_human, tuple(u.infra)), []).append(u)
    out = []
    for (repo, rule, human, infra), us in buckets.items():
        us.sort(key=lambda x: (-x.score, x.fingerprints[0]))
        g = Group(source=source, repo=repo, title=us[0].title.split(" — ")[0], fingerprints=[], findings=[],
                  score=max(u.score for u in us), needs_human=human, human_reason=us[0].human_reason,
                  recurring_of=next((u.recurring_of for u in us if u.recurring_of), None), infra=list(infra))
        for u in us:
            g.fingerprints += u.fingerprints
            g.findings += u.findings
        n = len(g.files)
        g.title += f" — {n} dosya" if n > 1 else f" — {g.files[0].rsplit('/', 1)[-1]}" if n else ""
        structural = human and not infra
        g.sp = min(MODERN_SP_MAX, structural_sp(g.total) if structural
                   else modern_sp(g.total, tool_fix or rule in tool_rules))
        out.append(g)
    return out


def build_groups(scan: dict, rules: list[Rule], version: str | None, *, repo: str, board_index: dict, now: float,
                 cfg: dict, ext_ok=None, source: str = SOURCE, tool_fix: bool = False,
                 tool_rules: set | frozenset = frozenset(), keep_closed=None,
                 upgrade_lane: bool = False, tool_done=None) -> tuple[list, list[dict], dict]:
    """(gruplar, atlananlar, kural özeti). Yalnız hedef sürümün sunduğu kurallar; dedup board'dan;
    dosya birimleri Sonar gibi paketlenir, modül birimleri paketlenmez.
    `keep_closed(rule_key) -> str | None`: kapanmış (Done) işi olan birim — dedup 'recurring' dediğinde —
    yeniden açılmasın mı; dönen metin atlama nedenidir (`<neden> #<wi>`). Paketlemeden ÖNCE birim
    düzeyinde: aynı kuralın yeni dosyası yine yalnız kendi parmak iziyle gruba girer.
    `tool_done() -> {wi, …}`: aracın (modern_fix) işi TAMAMLADIĞI iş kalemleri. Blok/sınıf düzeyindeki bir
    araç kuralının (`line_local: false`) birimi, böyle bir işten sonra hâlâ görülüyorsa araç onu güvenli
    bulmayıp BİLEREK bırakmıştır — yeniden "otomatik" önerilmez (TOOL_LEFT). core #77528: 41 dosyalık
    constructor promotion işinden kalan 32 dosya (29 üretilmiş Ekol SOAP sınıfı + varsayılan değerli 3
    soyut taban) her taramada "yeniden ortaya çıktı" diye geri geliyordu; yeniden alınsa iş boş dönerdi."""
    from agile_sdlc_crew.quality import dedup, rank
    rules_by_key = {r.key: r for r in applicable(rules, version, upgrade_lane=upgrade_lane)}
    units, summary = _units(scan.get("hits") or [], rules_by_key, repo, source)
    skipped: list[dict] = []
    _done: list[set] = []

    def _done_set() -> set:
        if not _done:   # yalnız gerektiğinde, tarama başına bir kez
            try:
                _done.append({int(x) for x in (tool_done() or ())})
            except Exception as e:  # noqa: BLE001 — kayıt okunamazsa eski davranış: yeniden önerilir
                log.info(f"  araç iş kayıtları okunamadı ({e}) — bırakılan yerler yeniden öneriliyor")
                _done.append(set())
        return _done[0]
    live = []
    for u in units:
        fp = u.fingerprints[0]
        v, prev = dedup.verdict(board_index.get(fp), last_seen=now, now=now, grace_days=int(cfg.get("grace_days", 3)))
        if v == "blocked":
            skipped.append({"fingerprint": fp, "reason": f"açık WI #{prev}"})
            continue
        if v == "suppressed":
            skipped.append({"fingerprint": fp, "reason": f"iptal edilmiş WI #{prev}"})
            continue
        if v == "recurring":
            why = keep_closed(u.findings[0].rule) if keep_closed is not None else None
            if not why and tool_done is not None:
                r = rules_by_key[u.findings[0].rule]
                if r.key in tool_rules and not r.line_local and prev in _done_set():
                    why = TOOL_LEFT
            if why:
                skipped.append({"fingerprint": fp, "reason": f"{why} #{prev}"})
                continue
            u.recurring_of = prev
        # "Otomatik" yalnız KOD düzenlemesiyle çözülen iş: eklenti gibi kod dışı ön koşul
        # repoda kanıtlanamıyorsa iş insana + DevOps'a gider (kullanıcı kararı 2026-10-30).
        missing = _missing_exts(u, rules_by_key[u.findings[0].rule], ext_ok)
        if missing:
            u.needs_human = True
            u.infra = [f"ext:{e}" for e in missing]
            u.human_reason = f"Altyapı: PHP eklentisi {', '.join(missing)} imajda doğrulanamadı — DevOps isteği açılır"
        live.append(u)
    # Aynı öneri her yerde aynı düzenleme → kural başına TEK iş (dosya ve modül birimleri birlikte)
    groups = pack_modern(live, source=source, tool_fix=tool_fix, tool_rules=tool_rules)
    groups.sort(key=lambda g: (-g.score, g.fingerprints[0]))
    return groups, skipped, summary


TOOL_LEFT = "araç dönüştürmedi (bilerek bırakıldı)"


def tool_done_wis() -> set[int]:
    """Aracın (modern_fix) işi TAMAMLADIĞI iş kalemleri — build_groups'un `tool_done`'u."""
    from agile_sdlc_crew import db
    return db.modern_fix_done_wis()


# ── Tarama önbelleği ─────────────────────────────────────────────────────

CACHE_DIR = _CONFIG_DIR / "quality_php_modern_cache"
_REPO_NAME = re.compile(r"^[A-Za-z0-9][\w.-]*$")


def _inputs_key(exclude) -> str:
    """Hariç listesi ya da tarayıcı dosyası değişince önbellek geçersiz (aksi halde 24 saat
    eski hariç listesiyle Task açılır)."""
    import hashlib
    try:
        st = SCAN_PHP.stat()
        scanner = f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        scanner = "?"
    ex = ",".join(sorted(x.strip() for x in (exclude if exclude is not None else DEFAULT_EXCLUDE.split(",")) if x.strip()))
    return hashlib.sha1(f"{ex}|{scanner}".encode("utf-8")).hexdigest()[:10]


def scan_cached(repo: str, repo_root: Path, *, cache_dir: Path = CACHE_DIR, scan_fn=None, head_sha_fn=None,
                exclude: list[str] | None = None, php_bin: str = "php", ttl_h: int = 24, force: bool = False) -> dict:
    """Aynı HEAD sha + aynı katalog sürümü + TTL içinde → önbellek; aksi halde yeniden tarama.
    Dönen sözlükte `cached` alanı var."""
    if not _REPO_NAME.match(repo or "") or ".." in repo:
        raise ValueError(f"Geçersiz repo adı: {repo!r}")
    scan_fn = scan_fn or scan_repo
    head_sha_fn = head_sha_fn or _head_sha
    rv = rules_version() + "|" + _inputs_key(exclude)
    path = Path(cache_dir) / f"{repo}.json"
    sha = head_sha_fn(repo_root)
    if not force:
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cached = None
        if (cached and cached.get("sha") == sha and cached.get("rules_version") == rv
                and ttl_h > 0 and time.time() - float(cached.get("built_at") or 0) < ttl_h * 3600):
            cached["cached"] = True
            return cached
    res = scan_fn(repo_root, exclude=exclude, php_bin=php_bin)
    res = {**res, "sha": sha or res.get("sha", ""), "rules_version": rv, "built_at": time.time(), "cached": False}
    try:
        Path(cache_dir).mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log.warning(f"⚠️ php_modern: tarama önbelleği yazılamadı: {e}")
    return res


# ── Ayarlar / bağımlılıklar ──────────────────────────────────────────────

def _knob(key: str, default):
    from agile_sdlc_crew import pipeline_config
    try:
        v = pipeline_config.get(key)
    except KeyError:
        return default
    return default if v is None or v == "" else v


_BIN = re.compile(r"^[\w./~-]+$")
_BIN_NAME = re.compile(r"^php[\d.]*$")


def _safe_bin(v: str) -> str:
    """CREW_PHP_BIN yalnız .env'den okunur (dashboard knob'u DEĞİL — sunucuda kimlik
    doğrulama yok, dashboard'dan yazılabilen bir yol sunucu kullanıcısı adına keyfi
    binary çalıştırmak olurdu; CREW_SONAR_URL ile aynı karar). Ek koruma: boşluk/;
    reddedilir ve dosya adı php / php8.4 biçiminde olmalı."""
    v = (v or "").strip()
    if not v or not _BIN.match(v) or not _BIN_NAME.match(Path(v).name):
        if v:
            log.warning(f"⚠️ CREW_PHP_BIN geçersiz ({v!r}) — 'php' kullanılıyor")
        return "php"
    return v


# ── Rector: mekanik kuralı araç uygular (LLM developer'a gitmez) ──────────
# Kullanıcı kararı (2026-11-03): #249 (core, list() → [], 64 dosya) LLM pipeline'ında
# $5.40'a başarısız bitti — plan 64 dosyanın 9'unu kapsadı. Kataloğunda `rector` sınıfı
# olan mekanik kurallar Go/Python gibi modern_fix işine gider: Rector yalnız o kural ×
# o dosyalarda çalışır, verify (php -l) geçer, PR açılır, LLM yalnız bir kez inceler.
RECTOR_BIN_DEFAULT = "~/.crew_tools/rector/vendor/bin/rector"


def rector_bin() -> str:
    """CREW_RECTOR_BIN yalnız .env'den (CREW_PHP_BIN ile aynı karar: dashboard'dan
    yazılabilen bir binary yolu keyfi çalıştırma olurdu). Dosya adı 'rector' olmalı ve
    dosya var olmalı; değilse '' (kurallar pipeline'a döner)."""
    import os
    v = (os.environ.get("CREW_RECTOR_BIN") or RECTOR_BIN_DEFAULT).strip()
    p = Path(v).expanduser()
    if not _BIN.match(v) or p.name != "rector" or not p.is_file():
        return ""
    return str(p)


def rector_on() -> bool:
    return bool(_knob("CREW_TECHDEBT_RECTOR", True)) and bool(rector_bin())


_RECTOR_CLASSES: dict[str, frozenset] = {}


def rector_classes() -> frozenset:
    """Kurulu Rector'daki kural sınıfları (rules/<Yol>.php → Rector\\<Yol>). #263: katalogdaki
    FirstClassCallableRector 2.x'te ArrayToFirstClassCallableRector olmuş, Rector 'Expected an
    existing class name' ile düştü — kurulu sürümde olmayan sınıf araca hiç gönderilmez."""
    binp = rector_bin()
    if not binp:
        return frozenset()
    if binp not in _RECTOR_CLASSES:
        base = Path(binp).resolve().parents[1] / "rules"  # …/vendor/rector/rector/bin/rector → rules
        if not base.is_dir():
            base = Path(binp).expanduser().parent.parent / "rector" / "rector" / "rules"  # vendor/bin/rector
        names = {"Rector\\" + str(p.relative_to(base).with_suffix("")).replace("/", "\\")
                 for p in base.rglob("*Rector.php")} if base.is_dir() else set()
        _RECTOR_CLASSES[binp] = frozenset(names)
    return _RECTOR_CLASSES[binp]


def rector_fixable(r) -> bool:
    """Katalogda Rector sınıfı olan otomatik (mekanik / deprecation) kural."""
    return bool(r is not None and r.auto and r.rector and r.kind in ("mechanical", "deprecation"))


def fixer_fixable(r) -> bool:
    """Kendi deterministik düzelticimizin (php_modern_scan.php --fix-<kural>) uyguladığı kural."""
    return bool(r is not None and r.auto and r.fixer == "tempo" and r.kind in ("mechanical", "deprecation"))


def llm_line_fixable(r) -> bool:
    """Aracı olmayan ama satıra yerel otomatik kural: modern_fix'te bulunan HER yer taramadan
    bilinir ve LLM yalnız o satırların ±birkaç satırlık penceresini düzeltir. Pipeline'da
    mimar Task metnini 3000 karakterde kesik görüyor, planı eksik kalıyordu (#249)."""
    return bool(r is not None and r.auto and r.line_local and r.kind in ("mechanical", "deprecation"))


def tool_fixable(r) -> bool:
    return rector_fixable(r) or fixer_fixable(r) or llm_line_fixable(r)


def tool_rules(rules) -> set[str]:
    """Aracın (Rector ya da kendi düzelticimiz) uygulayacağı kurallar. Rector kurulu
    değilse yalnız kendi düzelticimizinkiler; CREW_TECHDEBT_RECTOR kapalıysa hiçbiri."""
    if not bool(_knob("CREW_TECHDEBT_RECTOR", True)):
        return set()
    known = rector_classes() if rector_on() else frozenset()
    return {r.key for r in rules
            if fixer_fixable(r) or (rector_fixable(r) and r.rector in known) or llm_line_fixable(r)}


def scan_files(repo_root: Path, files: list[str], *, php_bin: str = "php", timeout: int = 300) -> list[dict]:
    """Yalnız verilen dosyaların bulguları (tarayıcının --files kipi) — araç düzeltmesinden
    sonra KALAN yerleri bulmak için. Yollar tarayıcıda da kök içi olarak süzülür."""
    import subprocess
    from agile_sdlc_crew import verify
    if not files:
        return []
    r = subprocess.run([php_bin, "-d", "display_errors=stderr", str(SCAN_PHP), "--files", str(repo_root), *files],
                       capture_output=True, text=True, timeout=timeout, env=verify._env())
    if r.returncode != 0:
        raise RuntimeError(f"Tarayıcı (--files) hata verdi: {(r.stderr or r.stdout)[-300:]}")
    return list((json.loads(r.stdout or "{}") or {}).get("hits") or [])


def load_cfg() -> dict:
    """intake.load_cfg + php_modern'e özel ayarlar."""
    import os
    from agile_sdlc_crew.quality import intake
    cfg = intake.load_cfg()
    ex = str(_knob("CREW_TECHDEBT_PATH_EXCLUDE", DEFAULT_EXCLUDE))
    cfg.update({
        "php_exclude": [x.strip() for x in ex.split(",") if x.strip()],
        "php_bin": _safe_bin(os.environ.get("CREW_PHP_BIN", "php")),
        "scan_ttl_h": int(_knob("CREW_TECHDEBT_SCAN_TTL_H", 24)),
        "freshen": bool(_knob("CREW_TECHDEBT_FRESHEN", True)),
        "max_take": int(_knob("CREW_TECHDEBT_MODERN_MAX_TAKE", 8)),
        "repos_dir": Path(os.environ.get("CREW_REPOS_DIR", "~/.crew_repos")).expanduser(),
        "targets_cache": TARGETS_CACHE_PATH,
        "scan_cache": CACHE_DIR,
    })
    return cfg


def default_deps():
    from agile_sdlc_crew.quality import intake
    return intake.default_deps()._replace(cfg=load_cfg)


def _root(cfg: dict, repo: str, deps) -> Path:
    if not _REPO_NAME.match(repo or "") or ".." in repo or not deps.repo_ok(repo):
        raise ValueError(f"Repo yerelde yok ya da adı geçersiz: {repo!r}")
    base = Path(cfg["repos_dir"])
    # Dizin adı kanonik ad: macOS'ta (base / "WEBSERVICE").is_dir() da True döner, bu yüzden
    # gerçek dizin adı listeden alınır (parmak izi her zaman aynı adla üretilsin).
    low = repo.lower()
    match = None
    for p in base.iterdir() if base.is_dir() else []:
        if not p.is_dir():
            continue
        if p.name == repo:
            return p
        if match is None and p.name.lower() == low:
            match = p
    if match is not None:
        return match
    raise ValueError(f"Repo yerelde yok: {repo!r}")


def _target(client, repo: str, root: Path, cfg: dict, app_map_cache: dict | None, *, write_cache: bool = True,
            index: dict | None = None, force: bool = False) -> dict:
    """force (kartın *Yeniden tara*'sı): hedef sürüm önbelleği atlanır. flo-dashboard iki ortamda
    8.4'e alındı, kart 24 saatlik önbellekten 8.3 göstermeye devam etti — yeniden tarama yalnız
    bulguları tazeliyor, hedef sürümü tazelemiyordu."""
    return target_version(client, repo, app_map_cache=app_map_cache, repo_root=root,
                          cache_path=Path(cfg["targets_cache"]),
                          max_age_h=0 if force else int(cfg.get("scan_ttl_h", 24)),
                          write_cache=write_cache, index=index)


def _safe_index(client, app_map_cache: dict | None) -> dict:
    """FLODevOps build dizini (modern.build_index, 24 saat önbellekli). Çağıran hazır bir
    app_map verdiyse (testler) ağa çıkılmaz."""
    if app_map_cache is not None:
        return {}
    try:
        from agile_sdlc_crew.quality import modern
        return modern.build_index(client)
    except Exception as e:  # noqa: BLE001
        log.warning(f"⚠️ php_modern: FLODevOps build dizini okunamadı: {e}")
        return {}


# ── Yerel klonu güncelleme ───────────────────────────────────────────────

_FRESHENED: dict[str, float] = {}
_URL_CRED = re.compile(r"://[^@/\s]+@")


def _redact(text: str) -> str:
    """git çıktısındaki remote URL'leri PAT taşır (set_remote_auth); ayrıntı arayüze gitmeden
    kimlik bilgisi silinir ve yalnız sunucu loguna yazılır."""
    return _URL_CRED.sub("://***@", text or "")
FRESHEN_MIN_INTERVAL_S = 300


def freshen_clone(root: Path, *, force: bool = False, running_repos: set[str] | None = None) -> dict:
    """Taramadan önce yerel klonu origin'in varsayılan dalına ileri sar (yalnız fast-forward).
    Tarama yerel çalışma ağacını okur; klon geride kalınca öneriler eski koda göre çıkıyordu
    (flo-dashboard 22 commit gerideydi). Klon paylaşımlı olduğundan dokunulmaz: başka dalda /
    detached (modern_fix) ise, izlenen dosyada değişiklik varsa (pipeline dosya sahnelemiş
    olabilir) ya da o repoda koşan bir iş varsa. Dönen: {"updated": n} | {"skipped": neden}."""
    import subprocess
    root = Path(root)
    repo = root.name
    if not (root / ".git").exists():
        return {"skipped": "git klonu değil"}
    if not force and time.time() - _FRESHENED.get(repo, 0) < FRESHEN_MIN_INTERVAL_S:
        return {"skipped": "az önce güncellendi", "recent": True}
    if running_repos is None:
        try:
            from agile_sdlc_crew import db
            running_repos = {str(j.get("repo_name") or "").lower() for j in db.list_running_jobs()}
        except Exception:  # noqa: BLE001
            running_repos = set()
    if repo.lower() in running_repos:
        return {"skipped": "bu repoda koşan bir iş var"}

    def git(*a, timeout=60):
        return subprocess.run(["git", *a], cwd=str(root), capture_output=True, text=True, timeout=timeout)
    try:
        head = git("symbolic-ref", "-q", "refs/remotes/origin/HEAD").stdout.strip()
        branch = head.rsplit("/", 1)[-1] if head else "main"
        cur = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if cur != branch:
            return {"skipped": f"klon '{cur or '?'}' dalında, '{branch}' değil"}
        if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            return {"skipped": "klonda commit edilmemiş değişiklik var"}
        try:
            from agile_sdlc_crew.tools.local_repo import LocalRepoManager
            LocalRepoManager(str(root.parent)).set_remote_auth(repo)
        except Exception:  # noqa: BLE001
            pass
        r = git("fetch", "-q", "origin", branch, timeout=120)
        if r.returncode != 0:
            log.warning(f"⚠️ modernleştirme: {repo} fetch başarısız: {_redact((r.stderr or r.stdout).strip())[:300]}")
            return {"skipped": "fetch başarısız (ayrıntı sunucu logunda)"}
        n = git("rev-list", "--count", f"HEAD..origin/{branch}").stdout.strip() or "0"
        if n != "0":
            m = git("merge", "-q", "--ff-only", f"origin/{branch}")
            if m.returncode != 0:
                log.warning(f"⚠️ modernleştirme: {repo} ileri sarılamadı: {_redact((m.stderr or m.stdout).strip())[:300]}")
                return {"skipped": "ileri sarılamadı (ayrıntı sunucu logunda)"}
            log.info(f"🔄 modernleştirme: {repo} yerel klonu {n} commit ileri sarıldı")
        _FRESHENED[repo] = time.time()
        return {"updated": int(n)}
    except Exception as e:  # noqa: BLE001
        log.warning(f"⚠️ modernleştirme: {repo} klon güncelleme hatası: {_redact(str(e))[:300]}")
        return {"skipped": "güncelleme hatası (ayrıntı sunucu logunda)"}


# ── Tarama ağacı: HER ZAMAN origin'in varsayılan dalının ucu ─────────────────────────────────────
# 2026-11-03, core: işler açılırken paylaşımlı klon `feature/66687` dalında duruyordu (17 Haziran,
# main'in 159 commit gerisi). freshen_clone "başka dalda" diye atladı, tarama ÇALIŞMA AĞACINI okudu →
# dört buçuk aylık kod tarandı: `metot(...)` için 8 yerine 4, `str_contains` için 12 yerine 11 dosya işe
# girdi; eksik 5 dosya sprint kapandıktan sonra "benzer iş" diye yeniden çıktı. Kart "sonuçlar eski
# olabilir" diye uyarıyordu, ama uyarı yanlış taramayı durdurmuyor.
# Artık tarama / alım girişleri ağacı buradan alır: klon varsayılan dalda, temiz, origin ucunda ve o repoda
# koşan iş yoksa yerinde; aksi halde origin ucunun GEÇİCİ worktree'si (klonun dalına / dosyalarına dokunulmaz).

SCAN_TREE_PREFIX = "tempo-scan-"
_FETCHED: dict[str, float] = {}
_SCAN_STACK: contextvars.ContextVar = contextvars.ContextVar("tempo_scan_stack", default=None)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _repo_busy(repo: str, running_repos: set[str] | None = None) -> bool:
    if running_repos is None:
        try:
            from agile_sdlc_crew import db
            running_repos = {str(j.get("repo_name") or "").lower() for j in db.list_running_jobs()}
        except Exception:  # noqa: BLE001
            running_repos = set()
    return repo.lower() in running_repos


@contextlib.contextmanager
def scan_tree(root: Path, *, force: bool = False, fetch: bool = True, running_repos: set[str] | None = None):
    """Taranacak ağaç ve durum bilgisi: `(yol, bilgi)`.

    `fetch=False` (alım): origin'e gidilmez, klon ileri sarılmaz — kullanıcının gördüğü taramayla aynı
    uç (son alınan origin ucu) doğrulanır. origin'i olmayan depo (yerel / test) olduğu gibi döner.
    Geçici ağaç `<tmp>/tempo-scan-<pid>-…/<repo adı>` altındadır (yaprak ad = repo adı: parmak izi ve
    önbellek adı değişmez), hook'suz ve sembolik bağsız açılır, çıkışta silinir; ölmüş bir süreçten
    kalan ağaçlar sonraki çağrıda temizlenir."""
    import shutil
    import subprocess
    import tempfile
    root = Path(root)
    repo = root.name
    if not (root / ".git").exists():
        yield root, {"skipped": "git klonu değil"}
        return

    def git(*a, timeout=120):
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *a], cwd=str(root),
                              capture_output=True, text=True, timeout=timeout)

    def tip_of(branch: str) -> str:
        return git("rev-parse", "--verify", "-q", f"refs/remotes/origin/{branch}^{{commit}}").stdout.strip()

    try:
        head = git("symbolic-ref", "-q", "refs/remotes/origin/HEAD").stdout.strip()
        branch = head.rsplit("/", 1)[-1] if head else "main"
        if not tip_of(branch):
            yield root, {"skipped": f"origin/{branch} yok"}
            return
        busy = _repo_busy(repo, running_repos)
        info = freshen_clone(root, force=force, running_repos={repo.lower()} if busy else set()) if fetch else {}
        fetch_failed = False
        if fetch and not busy and "updated" not in info and not info.get("recent"):
            # freshen yerinde güncelleyemedi (başka dal / kirli ağaç): origin ucunu yine de tazele
            if force or time.time() - _FETCHED.get(repo, 0) >= FRESHEN_MIN_INTERVAL_S:
                try:
                    from agile_sdlc_crew.tools.local_repo import LocalRepoManager
                    LocalRepoManager(str(root.parent)).set_remote_auth(repo)
                except Exception:  # noqa: BLE001
                    pass
                r = git("fetch", "-q", "origin", branch)
                if r.returncode == 0:
                    _FETCHED[repo] = time.time()
                else:
                    fetch_failed = True
                    log.warning(f"⚠️ tarama: {repo} fetch başarısız: {_redact((r.stderr or r.stdout).strip())[:300]}")
        tip = tip_of(branch)
        cur = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        here = git("rev-parse", "HEAD").stdout.strip()
        dirty = bool(git("status", "--porcelain", "--untracked-files=no").stdout.strip())
    except Exception as e:  # noqa: BLE001
        log.warning(f"⚠️ tarama: {repo} klon durumu okunamadı: {_redact(str(e))[:300]}")
        yield root, {"skipped": "klon durumu okunamadı (ayrıntı sunucu logunda)"}
        return
    if cur == branch and not dirty and here == tip and not busy:
        keep = dict(info)
        if keep.get("recent"):
            keep.pop("skipped", None)      # "az önce güncellendi" bir uyarı değil
        # fetch başarısızsa `skipped` kalır: ağaç doğru dalda ama origin'in SON BİLİNEN ucunda
        yield root, (keep or {"updated": 0}) | {"sha": tip}
        return
    why = ("bu repoda koşan bir iş var" if busy else f"klon '{cur or '?'}' dalında" if cur != branch
           else "klonda commit edilmemiş değişiklik var" if dirty else f"klon origin/{branch} ucunda değil")
    out = {"updated": 0, "source": f"origin/{branch}", "sha": tip, "tree": "geçici",
           "note": f"{why} — origin/{branch} ucunun geçici kopyası tarandı"}
    if fetch_failed:
        out["skipped"] = f"fetch başarısız — son bilinen origin/{branch} tarandı"   # kart "eski olabilir" der
    tmp = None
    wt = None
    try:
        _prune_scan_trees(git)
        tmp = Path(tempfile.mkdtemp(prefix=f"{SCAN_TREE_PREFIX}{os.getpid()}-"))
        wt = tmp / repo
        r = git("-c", "core.symlinks=false", "worktree", "add", "-q", "--detach", str(wt), tip, timeout=300)
        if r.returncode != 0:
            raise RuntimeError(_redact((r.stderr or r.stdout).strip())[:300])
    except Exception as e:  # noqa: BLE001
        log.warning(f"⚠️ tarama: {repo} için geçici ağaç açılamadı ({e}) — çalışma ağacı taranıyor")
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        yield root, {"skipped": f"{why}; geçici ağaç açılamadı — çalışma ağacı tarandı"}
        return
    log.info(f"🌿 tarama: {repo} — {why}; origin/{branch} ({tip[:8]}) geçici ağaçtan taranıyor")
    try:
        yield wt, out
    finally:
        try:
            git("worktree", "remove", "--force", str(wt))
            git("worktree", "prune")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def _prune_scan_trees(git) -> None:
    """Ölmüş bir süreçten (sunucu yeniden başlatılırken yarıda kesilen tarama) kalan geçici ağaçlar."""
    import shutil
    for line in git("worktree", "list", "--porcelain").stdout.splitlines():
        m = re.search(rf"^worktree (.*/{re.escape(SCAN_TREE_PREFIX)}(\d+)-[^/]+)/[^/]+$", line)
        if m and not _pid_alive(int(m.group(2))):
            git("worktree", "remove", "--force", line[len("worktree "):])
            shutil.rmtree(m.group(1), ignore_errors=True)
    git("worktree", "prune")


def scan_scoped(fn):
    """Tarama / alım girişi: gövdede `enter_scan_tree` ile açılan geçici ağaç fonksiyon dönünce kapanır.
    İç içe çağrıda (modern.scan → php_modern.scan) kapsamı dıştaki yönetir."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        if _SCAN_STACK.get() is not None:
            return fn(*a, **kw)
        with contextlib.ExitStack() as stack:
            tok = _SCAN_STACK.set(stack)
            try:
                return fn(*a, **kw)
            finally:
                _SCAN_STACK.reset(tok)
    return wrapper


def enter_scan_tree(root: Path, *, force: bool = False, fetch: bool = True) -> tuple[Path, dict]:
    """`scan_scoped` bir fonksiyonun içinden: taranacak ağaç + bilgi. Kapsam dışında çağrılırsa klon
    olduğu gibi döner (geçici ağacı kapatacak kimse yok — sızıntı yerine eski davranış)."""
    stack = _SCAN_STACK.get()
    if stack is None:
        log.warning("⚠️ tarama: enter_scan_tree kapsam dışında çağrıldı — çalışma ağacı kullanılıyor")
        return Path(root), {}
    return stack.enter_context(scan_tree(root, force=force, fetch=fetch))


# ── Sekme akışı: repolar → tarama → iş açma ──────────────────────────────

def gid_of(g) -> str:
    import hashlib
    return hashlib.sha1("|".join(sorted(g.fingerprints)).encode("utf-8")).hexdigest()[:12]


def _row(g, rules_by_key: dict[str, Rule]) -> dict:
    from agile_sdlc_crew.quality import intake, render
    r = rules_by_key.get(g.findings[0].rule)
    row = intake._row(g)
    locs = render._modern_locations(g)
    where = g.fingerprints[0].split(":", 3)[-1] if r and r.unit == "module" else ""
    row.update({
        "gid": gid_of(g), "rule": g.findings[0].rule, "kind": r.kind if r else "", "since": r.since_str if r else "",
        "rule_title": r.title if r else "", "summary": r.summary if r else "", "advantages": list(r.advantages) if r else [],
        "risks": list(r.risks) if r else [], "before": r.before if r else "", "after": r.after if r else "",
        "ref": r.ref if r else "", "count": g.total, "files": g.files, "module": where,
        "locations": [{"file": f, "line": ln, "text": t} for f, ln, t in locs[:20]], "recurring_of": g.recurring_of,
        "infra": list(g.infra),
        # Rector uygular (modern_fix) — UI "Araç uygular" der, pipeline kuyruğu değil
        "tool": bool(not g.needs_human and r is not None and r.key in tool_rules([r])),
    })
    return row


def repos(client, *, deps=None, app_map_cache: dict | None = None, **_ignored) -> dict:
    """Yerel PHP repoları (is_php_repo) + hedef sürüm. Sürümü bilinmeyen repo taranamaz."""
    deps = deps or default_deps()
    cfg = deps.cfg()
    base = Path(cfg["repos_dir"])
    items = []
    if base.is_dir():
        amap = app_map_cache
        amap_failed = False
        index = _safe_index(client, app_map_cache)
        for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_dir() or not is_php_repo(p):
                continue
            if amap is None:
                try:
                    amap = app_map.load_map(client)
                except Exception as e:  # noqa: BLE001
                    log.warning(f"⚠️ php_modern: FLODevOps eşlemesi okunamadı, composer.json'a düşülüyor: {e}")
                    amap, amap_failed = {}, True  # geçici kesinti 24 saatlik yanlış hedef olarak kalmasın
            try:
                tv = _target(client, p.name, p, cfg, amap, write_cache=not amap_failed, index=index)
            except Exception as e:  # noqa: BLE001
                tv = {"version": None, "images": [], "source": None, "error": str(e)}
            items.append({"repo": p.name, "version": tv.get("version"), "source": tv.get("source"),
                          "images": tv.get("images") or [], "per_src": tv.get("per_src") or [],
                          "scannable": bool(tv.get("version"))})
    return {"items": items}


_SCAN_LOCKS: dict[str, threading.Lock] = {}
_SCAN_LOCKS_GUARD = threading.Lock()


def _scan_lock(repo: str) -> threading.Lock:
    with _SCAN_LOCKS_GUARD:
        return _SCAN_LOCKS.setdefault(repo, threading.Lock())


@scan_scoped
def scan(client, repo: str, *, team: str = "", force: bool = False, deps=None, scan_fn=None, head_sha_fn=None,
         app_map_cache: dict | None = None) -> dict:
    """Yazma yok: hedef sürüm + (önbellekli) tarama + kurallar + dedup → kural özeti ve aday gruplar."""
    deps = deps or default_deps()
    cfg = deps.cfg()
    root = _root(cfg, repo, deps)
    repo = root.name  # kanonik: WEBSERVICE ve webservice aynı parmak izini üretsin
    live = cfg.get("freshen", True) and scan_fn is None
    # Ağaç hedef sürümden ÖNCE seçilir: composer.json / Dockerfile da aynı (güncel) ağaçtan okunsun
    root, fresh = enter_scan_tree(root, force=force) if live else (root, {})
    tv = _target(client, repo, root, cfg, app_map_cache, index=_safe_index(client, app_map_cache), force=force)
    with _scan_lock(repo):  # aynı repo için paralel 300 sn'lik php süreçleri açılmasın
        res = scan_cached(repo, root, cache_dir=Path(cfg["scan_cache"]), scan_fn=scan_fn, head_sha_fn=head_sha_fn,
                          exclude=cfg.get("php_exclude"), php_bin=cfg.get("php_bin", "php"),
                          ttl_h=int(cfg.get("scan_ttl_h", 24)), force=force)
    rules = load_rules()
    rules_by_key = {r.key: r for r in rules}
    groups, skipped, summary = build_groups(res, rules, tv["version"], repo=repo, board_index=deps.board(client),
                                            now=deps.now(), cfg=cfg, ext_ok=_ext_checker(root),
                                            tool_rules=tool_rules(rules),
                                            tool_done=tool_done_wis if scan_fn is None else None)
    out = {
        "rector": rector_on(),
        "repo": repo, "version": tv["version"], "version_source": tv.get("source"), "images": tv.get("images") or [],
        "per_src": tv.get("per_src") or [], "freshen": fresh,
        "sha": res.get("sha", ""), "files": res.get("files", 0), "adoption": res.get("adoption") or {},
        "cached": bool(res.get("cached")), "scanned_at": res.get("built_at"), "errors": res.get("errors") or [],
        "rules": summary,
        # auto: yalnız kod düzenlemesiyle çözülen işler; infra: kod dışı ön koşul (DevOps)
        "auto": [_row(g, rules_by_key) for g in groups if not g.needs_human],
        "infra": [_row(g, rules_by_key) for g in groups if g.needs_human and g.infra],
        "human": [_row(g, rules_by_key) for g in groups if g.needs_human and not g.infra],
        "skipped": skipped[:50],
        "skipped_counts": dict(Counter(s["reason"].split(" #")[0] for s in skipped)),
    }
    if not tv["version"]:
        out["message"] = "Hedef PHP sürümü bilinmiyor (FLODevOps imajı ve composer.json'da yok) — öneri üretilmez."
    elif not groups:
        out["message"] = "Hedef sürümün sunduğu özelliklerle ilgili öneri yok."
    return out


def _rector_queue(deps, repo: str, tool_groups: list):
    """Rector'un uygulayacağı grupların işini modern_fix olarak aç; onaylı kapsam (kural ×
    dosya) INSERT'te işin kaydına yazılır — çalışırken düzenlenebilir WI açıklaması okunmaz.
    Diğer gruplar deps.queue (pipeline) ile kalır."""
    if not tool_groups or getattr(deps, "queue_tool", None) is None:
        return deps
    import json
    from agile_sdlc_crew.quality import intake, modern
    payloads = {intake._row(g)["title"]: json.dumps(modern.scope_of("php", repo, g)) for g in tool_groups}
    base, tool = deps.queue, deps.queue_tool

    def _queue(wid, title):
        if title in payloads:
            return tool(wid, title, payloads[title])  # job_kind="modern_fix", job_payload=payloads[title]
        return base(wid, title)
    return deps._replace(queue=_queue)


def _pick(by_gid: dict, group_ids, max_take) -> tuple[list, list[dict]]:
    """Seçilen gid'ler taze taramaya karşı: yoksa (tarama değişti / board'da açık) ya da istek başına
    `max_take` dolduysa atlanır; tekrar eden gid tekilleşir. Üç alımın (php_modern, modern, upgrade) ortak kuralı."""
    picked, skipped = [], []
    max_take = max(1, int(max_take))
    for gid in dict.fromkeys(str(x) for x in (group_ids or [])):
        g = by_gid.get(gid)
        if g is None:
            skipped.append({"gid": gid, "reason": "tarama değişti ya da board'da açık — yeniden tarayın"})
        elif len(picked) >= max_take:
            skipped.append({"gid": gid, "reason": f"istek başı tavan ({max_take})"})
        else:
            picked.append(g)
    return picked, skipped


def _nothing_picked(head: dict, skipped: list[dict], *, strict: bool) -> dict:
    """Seçimden iş çıkmadı. strict: yalnız 'tarama değişti' atlamaları varsa ValueError (kart yeniden tarar)."""
    if strict and skipped and all("tarama" in s["reason"] for s in skipped):
        raise ValueError("Seçim güncel taramada yok — tarama değişti, yeniden tarayın")
    return {**head, "tasks": [], "human_tasks": [], "skipped": skipped, "story": None}


def _open_and_report(client, picked: list, skipped: list[dict], *, repo: str, source: str, team: str, sprint: str,
                     task_cfg: dict, deps, head: dict, log_line: str, tail: dict | None = None,
                     devops_cfg: dict | None = None) -> dict:
    """'Teknik borç — <sprint>' story'sini bul/aç, seçilenleri Task olarak aç (insan olmayanı kuyruğa al),
    story SP'sini yaz, yanıtı kur. `deps` kuyruk yönlendirmesi (araç / pipeline) çağıranda hazırlanır;
    `devops_cfg` verilirse altyapı Task'ları için DevOps isteği açılır."""
    from agile_sdlc_crew import estimation
    from agile_sdlc_crew.quality import intake
    story = intake.resolve_story(client, source, None, team, "current_or_next", lane="techdebt", iteration=sprint)
    rows, added = intake._open_tasks(client, picked, story, task_cfg, deps, source=source, lane="techdebt", queue=True)
    if added:
        estimation.write_story_points(client, str(story["id"]), int(story["sp"] + added), logger=log.info)
    tasks = [r for r in rows if not r["needs_human"]]
    human = [r for r in rows if r["needs_human"]]
    devops = _devops_requests(client, repo, picked, rows, devops_cfg) if devops_cfg is not None else []
    log.info(f"{log_line}: story #{story['id']} · {len(rows)} Task · {added} SP")
    return {**head,
            "story": {"id": story["id"], "url": intake._wi_url(client, story["id"]), "created": story["created"],
                      "iteration": story["iteration"]},
            "tasks": tasks, "human_tasks": human, "devops": devops, "skipped": skipped,
            "total_sp": sum(r["sp"] for r in tasks if r.get("id")),
            "human_sp": sum(r["sp"] for r in human if r.get("id")), **(tail or {})}


@scan_scoped
def rector_scope_for(repo_root: Path, fingerprints: list[str], *, cfg: dict | None = None) -> dict | None:
    """Board'da zaten açık bir teknik borç Task'ı için Rector kapsamı: Task'ın parmak
    izlerinden (repo, kural) okunur, DOSYALAR ise taze taramadan alınır — parmak izi
    satırı düzenlenebilir metin olduğu için kapsamı tek başına belirlemez. Kural Rector'la
    uygulanamıyorsa / Rector yoksa None (iş pipeline'a gider)."""
    from agile_sdlc_crew.quality import modern
    parsed = [fp.split(":", 3) for fp in fingerprints or []]
    parsed = [p for p in parsed if len(p) == 4 and p[0] == SOURCE]
    if not parsed or len({(p[1], p[2]) for p in parsed}) != 1:
        return None
    repo, rule = parsed[0][1], parsed[0][2]
    rules = {r.key: r for r in lane_rules(load_rules())}
    if repo.lower() != repo_root.name.lower() or rule not in tool_rules(rules.values()):
        return None
    cfg = cfg or load_cfg()
    if cfg.get("freshen", True):   # dosya listesi güncel koddan: klon başka dalda olabilir
        repo_root, _fresh = enter_scan_tree(repo_root)
    res = scan_cached(repo_root.name, repo_root, cache_dir=Path(cfg["scan_cache"]), exclude=cfg.get("php_exclude"),
                      php_bin=cfg.get("php_bin", "php"), ttl_h=int(cfg.get("scan_ttl_h", 24)))
    wanted = set(fingerprints)  # uzun yol parmak izinde kısaltılmış olabilir — taramadan yeniden üretilip karşılaştırılır
    files = sorted({h["file"] for h in res.get("hits") or []
                    if h.get("rule") == rule and fingerprint(repo, rule, h.get("file", "")) in wanted})
    if not files:
        return None
    return {"lang": "php", "repo": repo_root.name, "scope": {rule: files}}


@scan_scoped
def take(client, repo: str, group_ids: list[str], *, team: str = "", sprint: str = "", deps=None, scan_fn=None,
         head_sha_fn=None, app_map_cache: dict | None = None) -> dict:
    """Seçilen grupları 'Teknik borç — <sprint>' story'si altında Task olarak aç; mekanik olanları
    kuyruğa al, yapısal olanlar needs-human. Seçim kilit altında taze taramaya (aynı sha) ve board'a
    karşı yeniden doğrulanır. `sprint`: kullanıcının seçtiği sprint yolu; boşsa aktif sprint."""
    from agile_sdlc_crew.quality import intake
    deps = deps or default_deps()
    if not intake._LOCK.acquire(blocking=False):
        raise intake.Busy("Başka bir alım / kuyruk isteği sürüyor")
    try:
        cfg = deps.cfg()
        root = _root(cfg, repo, deps)
        repo = root.name
        if cfg.get("freshen", True) and scan_fn is None:
            # Alım güncelleme yapmaz (fetch=False): kullanıcının gördüğü taramayla AYNI uç doğrulanır —
            # klon başka daldaysa çalışma ağacı değil, taramanın okuduğu origin ucu.
            root, _fresh = enter_scan_tree(root, fetch=False)
        tv = _target(client, repo, root, cfg, app_map_cache, index=_safe_index(client, app_map_cache))
        if not tv["version"]:
            raise ValueError("Hedef PHP sürümü bilinmiyor — bu repo için öneri açılamaz")
        with _scan_lock(repo):
            res = scan_cached(repo, root, cache_dir=Path(cfg["scan_cache"]), scan_fn=scan_fn, head_sha_fn=head_sha_fn,
                              exclude=cfg.get("php_exclude"), php_bin=cfg.get("php_bin", "php"),
                              ttl_h=int(cfg.get("scan_ttl_h", 24)))
        rules = load_rules()
        rules_by_key = {r.key: r for r in rules}
        tools = tool_rules(rules)
        groups, _skipped, _summary = build_groups(res, rules, tv["version"], repo=repo, board_index=deps.board(client),
                                                  now=deps.now(), cfg=cfg, ext_ok=_ext_checker(root), tool_rules=tools,
                                                  tool_done=tool_done_wis if scan_fn is None else None)
        picked, skipped = _pick({gid_of(g): g for g in groups}, group_ids, cfg.get("max_take", 8))
        if not picked:
            return _nothing_picked({"repo": repo}, skipped, strict=True)
        deps = _rector_queue(deps, repo, [g for g in picked if g.findings[0].rule in tools and not g.needs_human])
        return _open_and_report(client, picked, skipped, repo=repo, source=SOURCE, team=team, sprint=sprint,
                                task_cfg={**cfg, "php_target": tv["version"]}, deps=deps,
                                head={"repo": repo, "version": tv["version"]},
                                log_line=f"🧹 PHP modernleştirme ({repo})", devops_cfg=cfg)
    finally:
        intake._LOCK.release()
