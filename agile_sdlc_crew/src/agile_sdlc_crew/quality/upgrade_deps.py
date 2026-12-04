"""Sürüm yükseltmeyi engelleyen bağımlılıkların otomatik yükseltilmesi (composer).

Kullanıcı (2026-12-04): "composer'daki bu bağımlılıkların geçiş yapılacak versiyona uyumlu versiyonu varsa
sistem otomatik yükseltsin." core 8.2 → 8.5'te iki engel vardı: `ezyang/htmlpurifier v4.17.0` ve
`mpdf/mpdf v8.2.2` — ikisinin de aynı ana sürümde 8.2 VE 8.5'i destekleyen sürümü yayınlanmıştı (4.19.1,
8.3.2); kart yalnız "yükseltilmeli" diyordu.

Akış:
  plan   — engel başına: Packagist'te ŞİMDİKİ ve HEDEF PHP'yi birlikte destekleyen en yeni kararlı sürüm
           (yoksa / ana sürüm değişiyorsa / kök kısıt izin vermiyorsa otomatik değil) + sabit daldaki PR'ın
           durumu. Yazma yok.
  apply  — yükseltilebilir paketlerin hepsi TEK taslak PR: yalnız `composer.lock` değişir.

Kilit nasıl üretilir: composer.json + composer.lock hedef dalın sabitlenen commit'inden API ile okunur,
geçici bir dizinde `composer update -- <paketler>` koşar. Ölçüldü (core): 55 sn, 2 paket, kilit farkı 35 satır.
Bilerek yapılanlar:
  · `repositories` geçici composer.json'dan ÇIKARILIR. Kısmi güncellemede öteki paketler kilitten gelir,
    yalnız güncellenen paketler depodan aranır — core'un özel Packagist'i ve 6 `git@ssh…` deposu kimlik
    ister, composer onları her çağrıda taramaya kalkar. Çıkarınca kimlik de SSH da gerekmez. composer.json
    değişmediği için kilidin `content-hash`'i ASLINDAKİ değerde bırakılır (geçici dosyanınki farklıdır).
  · ÜRETİM sürümünün PHP'siyle koşar (çözüm bugünkü platformda geçerli olsun); eklenti gereksinimleri
    yok sayılır (`ext-*`: yerel PHP üretimin eklentilerini taşımaz), PHP sürümü sayılır.
  · `--no-plugins --no-scripts --no-install`: repodan gelen hiçbir kod çalışmaz, vendor kurulmaz.
  · Sonuç doğrulanır: paket eklenmez / çıkmaz, yalnız istenen paketler (gerekirse bağımlılıkları) değişir,
    değişen her paket üretim sürümünü de destekler, composer eklentisi türünde paket giremez.
Asıl doğrulama PR build'idir (`composer install` + testler, üretim sürümünde). Bu sürümler şimdiki sürümü de
desteklediği için PR imajdan ÖNCE merge edilebilir.

Ayar: `CREW_TECHDEBT_UPGRADE_DEPS` (varsayılan açık); `CREW_COMPOSER_BIN` yalnız ortam değişkeni.
Kapsam: PHP / composer. npm engelleri (Next.js / Node) için eylem yoktur."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("pipeline")

PACKAGIST = "https://repo.packagist.org/p2/{name}.json"
_PKG_RE = re.compile(r"^[a-z0-9]([_.-]?[a-z0-9]+)*/[a-z0-9](([_.]|-{1,2})?[a-z0-9]+)*$")
_STABLE_RE = re.compile(r"^v?(\d+(?:\.\d+){0,3})$")
_BRANCH_RE = re.compile(r"^tempo/dep-php-[A-Za-z0-9][\w.-]*-\d+\.\d+$")
_HASH_RE = re.compile(r'("content-hash":\s*")[0-9a-f]{32}(")')
_API_RE = re.compile(r'("plugin-api-version":\s*")[^"]*(")')
# composer'ın curl_multi indiricisi bu makinede %100 CPU'da dönüyor (bellek notu); kapatılınca PHP akışına düşer
_NO_CURL_MULTI = ("curl_multi_init,curl_multi_exec,curl_multi_add_handle,curl_multi_remove_handle,curl_multi_select,"
                  "curl_multi_info_read,curl_multi_close,curl_multi_getcontent,curl_multi_setopt,curl_multi_errno,"
                  "curl_multi_strerror")
# Durumlar (kart aynen yazar)
OK, MAJOR, NONE, NARROW, UNKNOWN = "yükseltilebilir", "ana sürüm değişiyor", "uyumlu sürüm yok", "kısıt dar", "bilinmiyor"
PR_OPEN, PR_REJECTED = "pr açık", "pr reddedildi"


class DepError(RuntimeError):
    """Bağımlılık yükseltmesi yapılamadı (Türkçe, maskeli neden). `wrote`: dal / push yazıldı mı."""

    def __init__(self, msg: str, *, wrote: bool = False):
        super().__init__(msg)
        self.wrote = wrote


def enabled() -> bool:
    from agile_sdlc_crew import pipeline_config as pc
    try:
        return bool(pc.get("CREW_TECHDEBT_UPGRADE_DEPS"))
    except KeyError:
        return False


def branch_for(repo: str, to: str) -> str:
    return f"tempo/dep-php-{repo}-{to}"


def _vt(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in str(v).lstrip("v").split("."))


# ── Packagist: aday sürüm ────────────────────────────────────────────────────────────────────────

def _fetch(name: str) -> dict | None:
    """Açık Packagist meta verisi. Yalnız paket adı gider (kimlik / proje bilgisi yok). Hata → None."""
    import requests
    try:
        r = requests.get(PACKAGIST.format(name=name), timeout=10, headers={"User-Agent": "tempo-upgrade"})
        if r.status_code != 200:
            return None
        doc = r.json()
        return doc if isinstance(doc, dict) else None
    except Exception:  # noqa: BLE001
        return None


def versions(name: str, fetch=None) -> list[dict] | None:
    """Kararlı sürümler, en yeni önce: [{"version": "4.19.1", "php": "<kısıt>"}]. Bilinmiyorsa None.
    Packagist `p2` yanıtı küçültülmüştür: bir sürüm yalnız bir öncekinden FARKLI alanları taşır, kalkan alan
    `"__unset"` ile işaretlenir — açılmadan okunursa `require.php` çoğu sürümde yok görünür."""
    if not _PKG_RE.match(name or ""):
        return None
    doc = (fetch or _fetch)(name)
    rows = ((doc or {}).get("packages") or {}).get(name) if isinstance(doc, dict) else None
    if not isinstance(rows, list) or not rows:
        return None
    out, cur = [], {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        for k, v in row.items():
            if v == "__unset":
                cur.pop(k, None)
            else:
                cur[k] = v
        m = _STABLE_RE.match(str(cur.get("version") or ""))
        if not m:
            continue   # dev / alpha / beta / RC
        req = cur.get("require") if isinstance(cur.get("require"), dict) else {}
        out.append({"version": m.group(1), "php": str(req.get("php") or "")})
    out.sort(key=lambda r: _vt(r["version"]), reverse=True)
    return out


def candidate(name: str, installed: str, current: str, to: str, *, fetch=None) -> dict:
    """Şimdiki VE hedef PHP'yi birlikte destekleyen en yeni kararlı sürüm.
    -> {"state": OK | MAJOR | NONE | UNKNOWN, "version": str}"""
    from agile_sdlc_crew.quality.upgrade import php_constraint_allows as allows
    vs = versions(name, fetch)
    if vs is None:
        return {"state": UNKNOWN, "version": ""}
    try:
        inst = _vt(installed)
    except ValueError:
        return {"state": UNKNOWN, "version": ""}
    for v in vs:
        # kısıtı olmayan sürüm her PHP'de kurulur sayılır; boş kısıt allows() için True'dur
        if _vt(v["version"]) > inst and allows(v["php"], to) and allows(v["php"], current):
            vt = _vt(v["version"])
            # 0.x'te küçük sürüm de kırıcıdır
            same = vt[0] == inst[0] and (inst[0] != 0 or vt[:2] == inst[:2])
            return {"state": OK if same else MAJOR, "version": v["version"]}
    return {"state": NONE, "version": ""}


# ── plan ─────────────────────────────────────────────────────────────────────────────────────────

def plan(client, repo: str, current: str, to: str, blockers: list[dict], *, fetch=None, project: str | None = None) -> list[dict]:
    """Engel başına durum; yazma yok. PR sabit dalda aranır: açık → yeni PR açılmaz; reddedilmiş → bir daha
    AÇILMAZ (insan "hayır" dedi). Hiçbir hata dışarı çıkmaz: okunamayan şey `bilinmiyor` olur."""
    from agile_sdlc_crew.quality.upgrade import php_constraint_allows as allows
    deps = [b for b in blockers or [] if b.get("kind") == "dependency" and _PKG_RE.match(str(b.get("name") or ""))
            and b.get("version")]
    if not deps:
        return []
    pr = None
    pr_err = ""
    try:
        pr = client.find_pull_request(repo, branch_for(repo, to), project=project)
    except Exception as e:  # noqa: BLE001
        pr_err = str(e)[:120]
    out = []
    for b in deps:
        name, inst = str(b["name"]), str(b["version"]).lstrip("v")
        c = candidate(name, inst, current, to, fetch=fetch)
        row = {"name": name, "installed": inst, "candidate": c["version"], "state": c["state"], "reason": "", "pr": None}
        if c["state"] == OK and b.get("direct") and b.get("root_constraint") \
                and not allows(str(b["root_constraint"]), c["version"]):
            row["state"] = NARROW
            row["reason"] = (f"composer.json'daki kısıt ({b['root_constraint']}) {c['version']} sürümüne izin vermiyor — "
                             "kısıt elle güncellenmeli")
        elif c["state"] == MAJOR:
            row["reason"] = (f"PHP {to} destekleyen ilk sürüm {c['version']} — ana sürüm değişiyor, kırıcı değişiklik "
                             "olabilir; elle değerlendirilmeli")
        elif c["state"] == NONE:
            row["reason"] = (f"PHP {current} ve {to} sürümlerini birlikte destekleyen sürüm yayınlanmamış — beklenmeli "
                             "ya da paket değiştirilmeli")
        elif c["state"] == UNKNOWN:
            row["reason"] = "Packagist okunamadı — aday sürüm bilinmiyor"
        if row["state"] == OK:
            if pr_err:
                row["state"], row["reason"] = UNKNOWN, f"PR durumu okunamadı ({pr_err})"
            elif pr and pr.get("status") == "active":
                row["state"], row["pr"] = PR_OPEN, {"id": pr.get("id"), "url": pr.get("url", "")}
                row["reason"] = "Yükseltme PR'ı açık — merge edilince engel kalkar"
            elif pr and pr.get("status") == "abandoned":
                row["state"], row["pr"] = PR_REJECTED, {"id": pr.get("id"), "url": pr.get("url", "")}
                row["reason"] = "Yükseltme PR'ı reddedilmiş — yeniden açılmaz; elle ele alınmalı"
            else:
                row["reason"] = (f"{c['version']} sürümü PHP {current} ve {to} sürümlerini birlikte destekliyor — "
                                 "yükseltme PR'ı açılabilir (yalnız composer.lock değişir)")
        out.append(row)
    return out


# ── composer koşusu ve kilit doğrulaması ─────────────────────────────────────────────────────────

def _composer_bin() -> str | None:
    v = (os.environ.get("CREW_COMPOSER_BIN") or "").strip()
    if v:
        p = Path(v)
        return str(p) if p.is_absolute() and p.is_file() and p.name.startswith("composer") else None
    return shutil.which("composer")


def run_composer(json_text: str, lock_text: str, names: list[str], php_bin: str, *, with_deps: bool = False,
                 timeout: int = 420, runner=None) -> str:
    """Geçici dizinde yalnız `names` için `composer update`; dönen: yeni composer.lock metni."""
    from agile_sdlc_crew import verify
    from agile_sdlc_crew.quality.render import mask_secrets
    if not names or any(not _PKG_RE.match(n) for n in names):
        raise DepError("Geçersiz paket adı — composer çalıştırılmadı.")
    comp = _composer_bin()
    if not comp:
        raise DepError("composer bulunamadı (CREW_COMPOSER_BIN ya da PATH).")
    try:
        doc = json.loads(json_text)
        if not isinstance(doc, dict):
            raise ValueError("kök nesne değil")
    except ValueError as e:
        raise DepError(f"composer.json okunamadı: {e}") from e
    doc.pop("repositories", None)   # özel depo / SSH taraması yok: kısmi güncellemede ötekiler kilitten gelir
    tmp = Path(tempfile.mkdtemp(prefix="tempo-dep-"))
    try:
        work, home = tmp / "work", tmp / "home"
        work.mkdir()
        home.mkdir()
        (work / "composer.json").write_text(json.dumps(doc, indent=4, ensure_ascii=False), encoding="utf-8")
        (work / "composer.lock").write_text(lock_text, encoding="utf-8")
        env = {**verify._env(), "HOME": str(home), "COMPOSER_HOME": str(home), "COMPOSER_NO_INTERACTION": "1",
               "COMPOSER_ALLOW_SUPERUSER": "1", "GIT_TERMINAL_PROMPT": "0"}
        cmd = [php_bin, "-d", f"disable_functions={_NO_CURL_MULTI}", "-d", "memory_limit=-1", comp, "update",
               "--no-install", "--no-scripts", "--no-plugins", "--no-interaction", "--no-progress",
               "--ignore-platform-req=ext-*"] + (["--with-dependencies"] if with_deps else []) + ["--", *names]
        try:
            r = (runner or subprocess.run)(cmd, cwd=str(work), env=env, capture_output=True, text=True,
                                           timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as e:
            raise DepError(f"composer {timeout} sn içinde bitmedi.") from e
        except OSError as e:
            raise DepError(f"composer çalıştırılamadı: {e}") from e
        if r.returncode != 0:
            tail = mask_secrets((r.stderr or r.stdout or "").strip())[-600:]
            raise DepError(f"composer çözüm üretemedi (kod {r.returncode}): {tail}")
        try:
            return (work / "composer.lock").read_text(encoding="utf-8")
        except OSError as e:
            raise DepError(f"composer kilit dosyası yazmadı: {e}") from e
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def check_lock(old_text: str, new_text: str, names: list[str], current: str, to: str, *, with_deps: bool = False) -> list[dict]:
    """Yeni kilit yalnız beklenen değişikliği taşıyor mu. Dönen: değişen paketler [{name, old, new, php}].
    Uymuyorsa DepError — kilit itilmez."""
    from agile_sdlc_crew.quality.upgrade import php_constraint_allows as allows
    try:
        a, b = json.loads(old_text), json.loads(new_text)
    except ValueError as e:
        raise DepError(f"Kilit dosyası okunamadı: {e}") from e
    for k in set(a) | set(b):
        if k not in ("packages", "packages-dev", "content-hash", "plugin-api-version") and a.get(k) != b.get(k):
            raise DepError(f"Kilit dosyasının '{k}' alanı değişti — beklenmiyordu.")
    changed: list[dict] = []
    for sec in ("packages", "packages-dev"):
        pa = {p.get("name"): p for p in a.get(sec) or [] if isinstance(p, dict)}
        pb = {p.get("name"): p for p in b.get(sec) or [] if isinstance(p, dict)}
        if set(pa) != set(pb):
            extra = sorted(str(x) for x in (set(pb) - set(pa)) | (set(pa) - set(pb)))
            raise DepError("Yükseltme paket ekliyor / çıkarıyor (" + ", ".join(extra[:6]) + ") — otomatik yapılmaz.")
        for n, p in pb.items():
            if pa[n] == p:
                continue
            php = str((p.get("require") or {}).get("php") or "") if isinstance(p.get("require"), dict) else ""
            if str(p.get("type") or "") == "composer-plugin":
                raise DepError(f"{n}: composer eklentisi türünde paket değişiyor — otomatik yapılmaz.")
            if not allows(php, current):
                raise DepError(f"{n} {p.get('version')}: PHP {current} (üretim) sürümünü desteklemiyor — itilmez.")
            url = str((p.get("dist") or {}).get("url") or "") if isinstance(p.get("dist"), dict) else ""
            if url and not url.startswith("https://"):
                raise DepError(f"{n}: indirme adresi https değil — itilmez.")
            changed.append({"name": str(n), "old": str(pa[n].get("version") or ""), "new": str(p.get("version") or ""),
                            "php": php})
    got = {c["name"] for c in changed}
    missing = [n for n in names if n not in got]
    if missing:
        raise DepError("composer şu paketleri yükseltmedi: " + ", ".join(missing))
    if not with_deps and got - set(names):
        raise DepError("İstenmeyen paketler de değişti: " + ", ".join(sorted(got - set(names))))
    for c in changed:
        if c["name"] in names and not allows(c["php"], to):
            raise DepError(f"{c['name']} {c['new']}: PHP {to} sürümünü hâlâ desteklemiyor.")
    return changed


def final_lock(old_text: str, new_text: str) -> str:
    """composer.json değişmedi: `content-hash` aslındaki değerde kalır (geçici dosyada `repositories` yoktu,
    hash'i farklı çıkar). `plugin-api-version` da geri konur — fark yalnız paketlerde kalsın."""
    h, api = _HASH_RE.search(old_text), _API_RE.search(old_text)
    if not h or not _HASH_RE.search(new_text):
        raise DepError("Kilit dosyasında content-hash bulunamadı.")
    out = _HASH_RE.sub(lambda m: h.group(0), new_text, count=1)
    if api and _API_RE.search(out):
        out = _API_RE.sub(lambda m: api.group(0), out, count=1)
    return out


# ── apply ────────────────────────────────────────────────────────────────────────────────────────

def _body(repo: str, current: str, to: str, changed: list[dict], names: list[str], track_id: int | None) -> str:
    rows = "\n".join(f"| `{c['name']}` | {c['old']} | {c['new']} | {'engel' if c['name'] in names else 'bağımlılığı'} |"
                     for c in changed)
    return (f"`{repo}` — PHP {current} → {to} geçişini engelleyen bağımlılıklar yükseltildi.\n\n"
            "| Paket | Önce | Sonra | Neden |\n|---|---|---|---|\n" + rows + "\n\n"
            f"- **Yalnız `composer.lock` değişti**; `composer.json` kısıtları bu sürümlere zaten izin veriyor.\n"
            f"- Yeni sürümler PHP {current} **ve** {to} sürümlerini birlikte destekliyor: bu PR taban imaj "
            f"yükseltilmeden **önce** merge edilebilir (üretim {current}'de çalışmaya devam eder).\n"
            f"- Kilit, yalnız bu paketler için `composer update` ile PHP {current} altında üretildi; eklenti ve "
            "betikler kapalıydı, özel depolara erişilmedi.\n"
            "- **Asıl doğrulama bu PR'ın build'idir** (`composer install` + testler). Yeşil olmadan merge etmeyin.\n\n"
            "Geri alma: bu PR'ı revert edin.\n\n"
            + (f"Tempo — sürüm yükseltme · bağımlılık. İzleme işi: #{track_id}." if track_id
               else "Tempo — sürüm yükseltme · bağımlılık."))


def apply(client, repo: str, current: str, to: str, *, fetch=None, runner=None, php_bin: str | None = None,
          track_id: int | None = None, project: str | None = None) -> dict:
    """Yükseltilebilir bütün engel bağımlılıkları TEK taslak PR. Yazmadan önce her şey hedef dalın sabitlenen
    commit'inden yeniden hesaplanır (önbellekteki plan yazma girdisi değildir).
    -> {"state": "pr açık"|"yapılacak yok", "pr": {...}, "changed": [...], "skipped": [...]}"""
    from agile_sdlc_crew.quality import upgrade
    from agile_sdlc_crew.quality.render import mask_secrets
    if not enabled():
        raise DepError("Bağımlılık yükseltme kapalı (CREW_TECHDEBT_UPGRADE_DEPS).")
    if not re.fullmatch(r"\d+\.\d+", str(current or "")) or not re.fullmatch(r"\d+\.\d+", str(to or "")):
        raise DepError("Şimdiki / hedef sürüm okunamadı.")
    branch = branch_for(repo, to)
    if not _BRANCH_RE.fullmatch(branch) or ".." in branch:
        raise DepError(f"Geçersiz dal adı: {branch[:80]!r}")
    php_bin = php_bin or upgrade.tool_bins("CREW_UPGRADE_PHP_BINS", "php").get(current)
    if not php_bin:
        raise DepError(f"Üretim sürümü PHP {current} bu makinede kurulu değil — kilit o sürümde üretilemez.")
    try:
        proj = project or client._repo_project_strict(repo)
        refs = {b.get("name"): b.get("objectId") for b in client.list_branches(repo, project=proj)}
        target = next((t for t in ("main", "master") if f"refs/heads/{t}" in refs), None)
        if not target:
            raise DepError(f"{repo}: hedef dal (main / master) bulunamadı.")
        base = refs[f"refs/heads/{target}"]
        if f"refs/heads/{branch}" in refs:
            pr = client.find_pull_request(repo, branch, project=proj)
            if pr and pr.get("status") == "active":
                return {"state": PR_OPEN, "pr": {"id": pr.get("id"), "url": pr.get("url", "")}, "changed": [], "skipped": []}
            if pr and pr.get("status") == "abandoned":
                raise DepError(f"Yükseltme PR'ı #{pr.get('id')} reddedilmiş — yeniden açılmaz.")
            if refs[f"refs/heads/{branch}"] != base:
                raise DepError(f"'{branch}' dalı var, açık PR'ı yok ve {target} ile aynı commit'te değil — dala "
                               "dokunulmadı. Dalı silip yeniden deneyin.")

        def read(path: str) -> str:
            raw = client.get_file_bytes(repo, path, target, project=proj, version=base, version_type="commit")
            if not raw:
                raise DepError(f"{repo}: {path} hedef dalda yok.")
            return raw.decode("utf-8")
        json_text, lock_text = read("/composer.json"), read("/composer.lock")
    except DepError:
        raise
    except Exception as e:  # noqa: BLE001
        raise DepError(f"Repo okunamadı: {mask_secrets(str(e))[:300]}") from e

    blockers = upgrade.lock_blockers(lock_text, to, composer_json=json_text)
    rows = plan(client, repo, current, to, blockers, fetch=fetch, project=proj)
    names = [r["name"] for r in rows if r["state"] == OK]
    skipped = [{"name": r["name"], "state": r["state"], "reason": r["reason"]} for r in rows if r["state"] != OK]
    if not names:
        return {"state": "yapılacak yok", "pr": None, "changed": [], "skipped": skipped}

    with_deps = False
    try:
        new_lock = run_composer(json_text, lock_text, names, php_bin, runner=runner)
        changed = check_lock(lock_text, new_lock, names, current, to)
    except DepError as first:
        # paketin yeni sürümü kendi bağımlılığının da yükselmesini istiyor olabilir: bir kez, onlarla birlikte
        log.info(f"  bağımlılık: {repo} tek başına yükseltilemedi ({str(first)[:160]}) — bağımlılıklarıyla deneniyor")
        with_deps = True
        new_lock = run_composer(json_text, lock_text, names, php_bin, with_deps=True, runner=runner)
        changed = check_lock(lock_text, new_lock, names, current, to, with_deps=True)
    out_lock = final_lock(lock_text, new_lock)
    left = {b["name"] for b in upgrade.lock_blockers(out_lock, to, composer_json=json_text)}
    still = [n for n in names if n in left]
    if still:
        raise DepError("Yükseltmeden sonra da engel sürüyor: " + ", ".join(still))

    import base64
    title = f"Sürüm yükseltme {current}→{to}: bağımlılıklar ({repo})"
    body = mask_secrets(_body(repo, current, to, changed, names, track_id))
    wrote = False
    try:
        if f"refs/heads/{branch}" not in refs:
            res = client.create_branch(repo, branch, target, project=proj, source_object_id=base)
            first_ref = ((res.get("value") if isinstance(res, dict) else None) or [{}])[0]
            if not first_ref.get("success"):
                raise DepError(f"Dal oluşturulamadı ({first_ref.get('updateStatus') or 'yanıt okunamadı'}).")
            wrote = True
        client.push_changes(repo, branch, [{"changeType": "edit", "path": "/composer.lock", "contentType": "base64encoded",
                                            "content": base64.b64encode(out_lock.encode("utf-8")).decode("ascii")}],
                            title, project=proj, old_object_id=base)
        wrote = True
        res = client.create_pull_request(repo, branch, target, title=title, description=body,
                                         work_item_ids=[int(track_id)] if track_id else None, draft=True, project=proj)
    except DepError as e:
        raise DepError(str(e), wrote=wrote) from e
    except Exception as e:  # noqa: BLE001
        raise DepError(f"PR açılamadı: {mask_secrets(str(e))[:300]}" + (" Push yapıldı; dal duruyor." if wrote else ""),
                       wrote=wrote) from e
    pid = res.get("pullRequestId")
    url = f"{getattr(client, 'org_url', '')}/{proj}/_git/{repo}/pullrequest/{pid}" if getattr(client, "org_url", None) else ""
    log.info(f"⬆️ bağımlılık: {repo} {current}→{to} PR #{pid}: " + ", ".join(f"{c['name']} {c['old']}→{c['new']}" for c in changed))
    return {"state": PR_OPEN, "pr": {"id": pid, "url": url}, "changed": changed, "skipped": skipped, "with_deps": with_deps}
