#!/usr/bin/env python
"""Tempo - Full 11-step pipeline with 7 agents."""

import json
import logging
import re
import sys
import warnings
import webbrowser
from pathlib import Path

# .env dosyasini otomatik yukle (password'daki ozel karakterler icin guvenli)
try:
    from dotenv import load_dotenv
    env_path = Path(__file__).resolve().parents[3] / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=False)
except ImportError:
    pass

from agile_sdlc_crew.crew import AgileSDLCCrew  # train/replay/test icin
from agile_sdlc_crew.dashboard import StatusTracker, start_dashboard_server
from agile_sdlc_crew.tools.azure_devops_base import AzureDevOpsClient

warnings.filterwarnings("ignore", category=SyntaxWarning, module="pysbd")

# Pipeline logger — server.py tarafından kurulur, yoksa basit fallback
log = logging.getLogger("pipeline")
if not log.handlers:
    log.setLevel(logging.INFO)
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    log.addHandler(_h)


def _log(msg: str):
    """Pipeline log mesaji yaz."""
    log.info(msg)

DASHBOARD_PORT = 8765


# ── Yardimci fonksiyonlar ──────────────────────────────────

def _parse_architect_output(raw_output: str) -> dict:
    """Software Architect agent ciktisini JSON olarak parse eder."""
    text = raw_output.strip()

    # Code fence strip — acik code fence (kapanmamis ```) icin de destek
    json_match = re.search(r'```(?:json)?\s*\n?(.*?)(?:\n?```|$)', text, re.DOTALL)
    if json_match:
        text = json_match.group(1).strip()

    # Tool halusinasyonu temizle — tool'suz architect bazen <tool_call> uretir
    if "<tool_call>" in text:
        # JSON kismi <tool_call>'dan once olabilir
        before_tool = text.split("<tool_call>")[0].strip()
        if "{" in before_tool:
            text = before_tool

    def _try_parse(s: str) -> dict | None:
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return None

    def _try_fix_truncated(s: str) -> dict | None:
        """max_tokens yuzunden ortasinda kesilen JSON'u kurtarmayi dene.
        Strateji: son gecerli changes[] elemanina kadar kes ve kapat."""
        if not s.strip().startswith("{"):
            return None
        # changes listesindeki son tamam olan elemani bul
        last_good = None
        for m in re.finditer(r'"new_code"\s*:\s*"(?:[^"\\]|\\.)*"', s, re.DOTALL):
            last_good = m.end()
        if not last_good:
            return None
        # Son iyi noktadan sonra }]} ile kapat
        truncated = s[:last_good]
        # Acik string/object'leri kapat
        for closer in ["}]}", "]}",  "}"]:
            candidate = truncated.rstrip().rstrip(",") + closer
            parsed = _try_parse(candidate)
            if parsed and "changes" in parsed:
                return parsed
        return None

    plan = _try_parse(text)
    if plan is None:
        brace_match = re.search(r'\{.*\}', text, re.DOTALL)
        if brace_match:
            plan = _try_parse(brace_match.group(0))
        if plan is None:
            plan = _try_fix_truncated(text)
        if plan is None:
            raise ValueError(
                f"Architect ciktisi JSON formatinda degil.\n"
                f"Cikti:\n{raw_output[:500]}"
            )

    # Tool argumanlari sizdi mi? (agent tool cagrisini final output olarak bastiysa)
    tool_arg_indicators = {"repo_name", "path", "branch", "include_file_content", "search_text", "query"}
    plan_keys = set(plan.keys())
    if plan_keys.issubset(tool_arg_indicators) and "changes" not in plan:
        raise ValueError(
            f"Architect final JSON yerine tool argumani dondurdu: {list(plan.keys())}. "
            f"Agent'in tool cagrilarini bitirip JSON plan uretmesi gerekiyor."
        )

    required = ["repo_name", "changes"]
    for field in required:
        if field not in plan:
            raise ValueError(f"Architect ciktisinda '{field}' alani eksik: {list(plan.keys())}")

    if not plan["changes"]:
        raise ValueError("Architect ciktisinda degisiklik listesi bos.")

    # Placeholder pattern guard — architect bazen file_path veya new_code'da
    # `<TIMESTAMP>`, `{{CLASS}}`, `XXXX_XX_XX` gibi placeholder bırakıyor;
    # bu PHP/Go/Python linter'ı patlatıyor ve dosya push edilemiyor (sessizce
    # PR'dan düşüyor). Erken yakalayıp retry'a düşürelim.
    _placeholder_re = re.compile(
        r"<[A-Z][A-Z0-9_]+>|"          # <TIMESTAMP>, <CLASS_NAME>
        r"\{\{[A-Z][A-Z0-9_]+\}\}|"    # {{TIMESTAMP}}
        r"XXXX[_X]+|"                  # XXXX_XX_XX
        r"\bTBD\b|\bTODO_PLACEHOLDER\b",
        re.IGNORECASE,
    )

    repo_name_for_strip = (plan.get("repo_name") or "").strip()
    for i, change in enumerate(plan["changes"]):
        for field in ["file_path", "change_type", "new_code"]:
            if field not in change:
                raise ValueError(
                    f"Architect ciktisi changes[{i}] icinde '{field}' alani eksik: {list(change.keys())}"
                )
        for field in ("file_path", "new_code", "current_code"):
            val = change.get(field, "") or ""
            m = _placeholder_re.search(val)
            if m:
                raise ValueError(
                    f"Architect ciktisi changes[{i}].{field} icinde placeholder "
                    f"bulundu: '{m.group(0)}'. Somut deger uret "
                    f"(ornek: <TIMESTAMP> yerine 20260604123045)."
                )

        # file_path normalize — architect bazen kapris yapip
        # `repo_name/path` veya `./path` veya `path` (leading / yok) yazyor.
        # Pipeline path'i repo dizini ile birlestiriyor; LLM kaprisini absorbe edelim.
        original_fp = change.get("file_path") or ""
        if original_fp:
            fp = original_fp.strip(" \t\"'`\n")
            # './' ile basliyorsa kaldir
            if fp.startswith("./"):
                fp = fp[2:]
            # Repo adi prefix'i — 'webservice/app/...' -> '/app/...'
            if repo_name_for_strip and fp.startswith(repo_name_for_strip + "/"):
                fp = fp[len(repo_name_for_strip):]
            # Leading '/' garantile
            if fp and not fp.startswith("/"):
                fp = "/" + fp
            if fp != original_fp:
                change["file_path"] = fp

    return plan


def _extract_code_from_output(raw_output: str) -> str:
    """Developer agent ciktisindaki kod blogunu cikarir."""
    text = raw_output.strip()
    code_match = re.search(r'```(?:\w+)?\s*\n(.*?)\n```', text, re.DOTALL)
    if code_match:
        return code_match.group(1)
    return text


def _try_direct_edit(full_content: str, current_code: str, new_code: str, min_fuzzy_ratio: float = 0.80) -> str | None:
    """Plan'daki current_code -> new_code degistirmesini LLM ÇAĞIRMADAN yap.
    Dort katman match:
      1) Birebir substring
      2) Trimmed substring
      3) Satir-bazi normalize (her satir strip edilmis) sliding window
      4) difflib fuzzy — en yakin blok (ratio >= min_fuzzy_ratio, default 0.80)
    Bulursa indentation'i koruyarak replace eder, None dönerse LLM'e dusulur."""
    if not full_content or not current_code or not new_code:
        return None

    # 1) Birebir
    if current_code in full_content:
        return full_content.replace(current_code, new_code, 1)

    # 2) Trimmed
    cc_strip = current_code.strip()
    if cc_strip and cc_strip in full_content:
        return full_content.replace(cc_strip, new_code.strip(), 1)

    # 3) Line-by-line normalize (whitespace tolerant)
    fc_lines = full_content.splitlines()
    cc_lines_raw = cc_strip.splitlines()
    cc_norm = [l.strip() for l in cc_lines_raw if l.strip()]
    if cc_norm:
        m = len(cc_norm)
        n = len(fc_lines)
        for i in range(n):
            if fc_lines[i].strip() != cc_norm[0]:
                continue
            j = i
            k = 0
            while j < n and k < m:
                if not fc_lines[j].strip():
                    j += 1
                    continue
                if fc_lines[j].strip() != cc_norm[k]:
                    break
                j += 1
                k += 1
            if k == m:
                first_line = fc_lines[i]
                indent_len = len(first_line) - len(first_line.lstrip())
                indent = first_line[:indent_len]
                new_body = new_code.strip().splitlines()
                indented_new = [indent + nl if nl.strip() else nl for nl in new_body]
                out_lines = fc_lines[:i] + indented_new + fc_lines[j:]
                result = "\n".join(out_lines)
                if full_content.endswith("\n"):
                    result += "\n"
                return result

    # 4) difflib fuzzy — en yakin satir aralığini bul
    import difflib
    cc_lines_clean = [l for l in cc_strip.splitlines() if l.strip()]
    if not cc_lines_clean:
        return None
    target_len = len(cc_lines_clean)
    if target_len == 0 or target_len > len(fc_lines):
        return None

    best_ratio = 0.0
    best_start = -1
    best_end = -1
    # Sliding window — target_len civarinda (±%20 esnek)
    min_w = max(1, int(target_len * 0.7))
    max_w = min(len(fc_lines), int(target_len * 1.5) + 2)
    cc_joined = "\n".join(l.strip() for l in cc_lines_clean)

    for w in range(min_w, max_w + 1):
        for i in range(0, len(fc_lines) - w + 1):
            window = fc_lines[i:i + w]
            window_joined = "\n".join(l.strip() for l in window if l.strip())
            if not window_joined:
                continue
            # SequenceMatcher fiyatli — önce hizli char-based ratio
            sm = difflib.SequenceMatcher(None, cc_joined, window_joined, autojunk=False)
            # Quick ratio olarak hizli filtre
            if sm.real_quick_ratio() < min_fuzzy_ratio:
                continue
            if sm.quick_ratio() < min_fuzzy_ratio:
                continue
            r = sm.ratio()
            if r > best_ratio:
                best_ratio = r
                best_start = i
                best_end = i + w
                if r >= 0.98:
                    break
        if best_ratio >= 0.98:
            break

    if best_start < 0 or best_ratio < min_fuzzy_ratio:
        return None

    # Fuzzy match bulundu — indent koru, replace et
    matched_first = fc_lines[best_start]
    indent_len = len(matched_first) - len(matched_first.lstrip())
    indent = matched_first[:indent_len]
    new_body = new_code.strip().splitlines()
    indented_new = [indent + nl if nl.strip() else nl for nl in new_body]
    out_lines = fc_lines[:best_start] + indented_new + fc_lines[best_end:]
    result = "\n".join(out_lines)
    if full_content.endswith("\n"):
        result += "\n"
    return result


def _validate_file_boundaries(code: str, file_path: str) -> tuple[bool, list[str]]:
    """Check language-specific file structure (opening tag, package, etc.).

    Critical for PHP: `php -l` falsely marks a PHP file WITHOUT `<?php` opener
    as valid (treats it as plain text). Same gap exists for Go (needs `package X`),
    Vue SFCs (need <template> or <script>), etc. Run BEFORE the linter.

    Returns:
        (valid, issues) — valid=False blocks push.
    """
    if not code or not code.strip():
        return False, ["Empty file content"]
    ext = file_path.rsplit(".", 1)[-1].lower() if "." in file_path else ""
    head = code.lstrip()[:200]
    issues: list[str] = []

    if ext == "php":
        if "<?php" not in code[:300] and "<?=" not in code[:300]:
            issues.append(
                "PHP file missing '<?php' opening tag in first 300 chars. "
                "File will be treated as plain text by PHP."
            )
    elif ext == "go":
        # First non-comment, non-blank line should be 'package XXX'
        first_real = next(
            (l.strip() for l in code.splitlines()
             if l.strip() and not l.strip().startswith("//")),
            ""
        )
        if not first_real.startswith("package "):
            issues.append(
                "Go file missing 'package XXX' declaration as first real line."
            )
    elif ext == "vue":
        if "<template" not in code and "<script" not in code:
            issues.append("Vue SFC missing <template> or <script> block.")
    elif ext in ("jsx", "tsx"):
        # JSX/TSX should have either import or export somewhere
        if "import " not in code[:500] and "export " not in code:
            issues.append(
                "JSX/TSX file has no import/export — likely missing module boundary."
            )

    return (len(issues) == 0), issues


def _validate_code(code: str, file_path: str, original_content: str, description: str, repo_name: str = "") -> tuple[bool, str]:
    """Pre-push code validation. Local linter first, Ollama fallback.

    0. Language file-boundary check (PHP <?php, Go package, etc.) — gaps that
       native linters miss
    1. Run native linter (php -l, go vet, python -m py_compile, etc.)
    2. If linter missing or unsupported, check with Ollama
    3. On error, ask Ollama for a fix

    Returns:
        (valid, fixed_code) - valid=False blocks push
    """
    import subprocess
    import tempfile
    import os

    if not code or not code.strip():
        return False, code

    ext = file_path.rsplit(".", 1)[-1] if "." in file_path else ""

    # ── 0. File boundary check (catches gaps that linters miss) ──
    boundary_ok, boundary_issues = _validate_file_boundaries(code, file_path)
    if not boundary_ok:
        _log(f"    Code validation (boundaries): FAIL")
        for issue in boundary_issues:
            _log(f"      - {issue}")
        # Try Ollama-based repair for boundary issues
        fixed = _fix_with_ollama(code, file_path, boundary_issues, original_content)
        if fixed:
            recheck_ok, _ = _validate_file_boundaries(fixed, file_path)
            if recheck_ok:
                _log(f"    Ollama boundary fix succeeded")
                code = fixed  # keep going, run linter on fixed code
            else:
                _log(f"    Ollama could not fix file boundaries")
                return False, code
        else:
            return False, code

    # ── 1. Native Linter ──
    lint_result = _lint_with_native(code, ext, repo_name=repo_name)
    if lint_result is not None:
        if lint_result["valid"]:
            _log(f"    Code validation (linter): PASS")
            return True, code
        else:
            _log(f"    Code validation (linter): FAIL")
            for issue in lint_result.get("issues", [])[:3]:
                _log(f"      - {issue}")
            # Ollama ile duzeltme dene
            fixed = _fix_with_ollama(code, file_path, lint_result["issues"], original_content)
            if fixed:
                # Duzeltilmis kodu tekrar lint et
                recheck = _lint_with_native(fixed, ext)
                if recheck is None or recheck["valid"]:
                    _log(f"    Ollama duzeltme basarili")
                    return True, fixed
                _log(f"    Ollama duzeltme de lint'ten gecemedi")
            return False, code

    # ── 2. Linter desteklemiyor → Ollama ile kontrol ──
    ollama_result = _check_with_ollama(code, file_path, original_content, description)
    if ollama_result is None:
        # Ollama da calismiyorsa gecir
        _log(f"    Kod dogrulama: atlandı (linter ve ollama yok)")
        return True, code

    if ollama_result["valid"]:
        _log(f"    Code validation (ollama): PASS")
        return True, code

    _log(f"    Code validation (ollama): FAIL")
    for issue in ollama_result.get("issues", [])[:3]:
        _log(f"      - {issue}")

    fixed = ollama_result.get("fixed_code", "")
    if fixed and fixed.strip():
        _log(f"    Duzeltilmis kod alindi ({len(fixed)} karakter)")
        return True, fixed

    return False, code


def _resolve_php_binary(repo_name: str = "") -> str:
    """Repo'nun composer.json'daki PHP versiyonuna gore dogru binary'yi sec.
    /opt/homebrew/opt/php@8.2/bin/php gibi versiyonlu binary kullanir."""
    import json as _json
    from pathlib import Path
    import os

    # Repo'dan PHP versiyon bilgisi al
    if repo_name:
        repos_dir = Path(os.environ.get("CREW_REPOS_DIR", "~/.crew_repos")).expanduser()
        composer = repos_dir / repo_name / "composer.json"
        if composer.exists():
            try:
                cj = _json.loads(composer.read_text(encoding="utf-8", errors="replace"))
                php_req = cj.get("require", {}).get("php", "")
                # "^8.2", ">=8.2", "~8.2" gibi formatlardan major.minor cikar
                import re as _re
                m = _re.search(r'(\d+\.\d+)', php_req)
                if m:
                    ver = m.group(1)  # "8.2", "8.4" vb.
                    versioned = f"/opt/homebrew/opt/php@{ver}/bin/php"
                    if Path(versioned).exists():
                        return versioned
            except Exception:
                pass

    # Default: PATH'teki php
    return "php"


# Repo bazli PHP binary cache (her seferinde composer.json okumamak icin)
_php_binary_cache: dict[str, str] = {}


_LINT_NOISE = re.compile(r"^\s*(PHP\s+)?(Deprecated|Notice|Warning):", re.I)


def _lint_issue_lines(output: str) -> list[str]:
    """Linter çıktısından gerçek hata satırları. Yerel PHP yeni sürüm olduğu için
    eski koddaki `(double)` cast'leri onlarca 'Deprecated' satırı basıyor; sonuç
    (dönüş kodu) doğru ama log'a ve düzeltme isteğine ilk 3 satır olarak bu gürültü
    gidiyordu — job #229'da asıl 'Parse error' 50 Deprecated satırının altında kaldı."""
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    real = [ln for ln in lines if not _LINT_NOISE.match(ln)]
    return real or lines[-3:]


def _lint_with_native(code: str, ext: str, repo_name: str = "") -> dict | None:
    """Dile gore native linter calistir. None = dil desteklenmiyor.
    PHP icin repo'nun gerektirdigi versiyonu kullanir."""
    import subprocess
    import tempfile
    import os

    if ext not in ("php", "py", "go"):
        return None

    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=f".{ext}", delete=False, encoding="utf-8") as f:
            f.write(code)
            tmp_path = f.name

        if ext == "php":
            # Repo bazli PHP binary sec
            if repo_name not in _php_binary_cache:
                _php_binary_cache[repo_name] = _resolve_php_binary(repo_name)
            php_bin = _php_binary_cache[repo_name]
            result = subprocess.run([php_bin, "-l", tmp_path], capture_output=True, text=True, timeout=10)
            if result.returncode == 0:
                return {"valid": True, "issues": []}
            return {"valid": False, "issues": _lint_issue_lines(
                (result.stdout or "") + "\n" + (result.stderr or ""))}

        elif ext == "py":
            result = subprocess.run(
                ["python3", "-m", "py_compile", tmp_path],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                return {"valid": True, "issues": []}
            errors = result.stderr.strip()
            return {"valid": False, "issues": [errors]}

        elif ext == "go":
            result = subprocess.run(
                ["gofmt", "-e", tmp_path],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0:
                return {"valid": True, "issues": []}
            errors = result.stderr.strip()
            return {"valid": False, "issues": [errors]}

    except FileNotFoundError:
        return None
    except Exception:
        return None
    finally:
        try:
            os.unlink(tmp_path)
        except Exception:
            pass

    return None


def _check_with_ollama(code: str, file_path: str, original_content: str, description: str) -> dict | None:
    """Ollama (qwen2.5-coder) ile kod dogrulama. None = Ollama calismiyorsa."""
    import json as _json

    ext = file_path.rsplit(".", 1)[-1] if "." in file_path else ""
    lang_map = {"go": "Go", "php": "PHP", "py": "Python", "js": "JavaScript",
                "ts": "TypeScript", "java": "Java", "cs": "C#", "rb": "Ruby"}
    lang = lang_map.get(ext, ext.upper())

    prompt = (
        f"Check this {lang} code for syntax errors only. File: {file_path}\n"
        f"Respond in JSON: {{\"valid\":true/false,\"issues\":[\"issue1\"],\"fixed_code\":\"only if invalid\"}}\n"
        f"If valid, return {{\"valid\":true,\"issues\":[],\"fixed_code\":\"\"}}\n\n"
        f"```\n{code[:6000]}\n```"
    )

    try:
        import requests
        resp = requests.post(
            "http://localhost:11434/api/generate",
            json={"model": "qwen2.5-coder:7b", "prompt": prompt, "stream": False},
            timeout=30,
        )
        if resp.status_code != 200:
            return None
        text = resp.json().get("response", "")

        # JSON parse
        m = re.search(r'\{.*\}', text, re.DOTALL)
        if not m:
            return None
        result = _json.loads(m.group(0))
        return {
            "valid": result.get("valid", True),
            "issues": result.get("issues", []),
            "fixed_code": result.get("fixed_code", ""),
        }
    except Exception:
        return None


def _fix_with_ollama(code: str, file_path: str, issues: list[str], original_content: str) -> str | None:
    """Ollama ile hatali kodu duzelt. None = basarisiz veya cok kisa donus.

    ONEMLI: LLM sadece degisen bolumu donerse dosya kisalir. Min length check
    ile yarim donusleri reddet."""
    issues_text = "\n".join(f"- {i}" for i in issues[:5])
    original_length = len(code)

    prompt = (
        f"Sen bir {file_path.split('.')[-1] if '.' in file_path else 'kod'} linter'isin. "
        f"Asagidaki kodda syntax hatalari var, duzelt.\n\n"
        f"⚠️ KRITIK KURALLAR:\n"
        f"1. TUM dosyayi dondur — bastan sona her satir. Orijinal {original_length} karakterse "
        f"cevabin da ~{original_length} karakter civari olmali.\n"
        f"2. Sadece syntax hatasini duzelt, baska degisiklik YAPMA.\n"
        f"3. Cevabi ``` ile sarmala, icinde SADECE kod olmali. Aciklama/'Thought:' YAZMA.\n"
        f"4. Orijinal dosyadaki tum fonksiyon, class, import, comment'i koru.\n\n"
        f"HATALAR:\n{issues_text}\n\n"
        f"HATALI KOD:\n```\n{code[:12000]}\n```\n\n"
        f"DUZELTILMIS TAM DOSYA (tum kod bastan sona):"
    )

    try:
        import requests
        resp = requests.post(
            "http://localhost:11434/api/generate",
            json={
                "model": "qwen2.5-coder:7b",
                "prompt": prompt,
                "stream": False,
                "options": {"num_predict": 8192, "temperature": 0.1},
            },
            timeout=120,
        )
        if resp.status_code != 200:
            return None
        text = resp.json().get("response", "")
        # Kod blogunu cikar
        code_match = re.search(r'```(?:\w+)?\s*\n(.*?)\n```', text, re.DOTALL)
        if code_match:
            result = code_match.group(1)
        elif text.strip():
            result = text.strip()
        else:
            return None

        # Cok kisa donusleri reddet — muhtemelen sadece degisen kisim
        if len(result) < max(50, original_length * 0.5):
            _log(
                f"    Ollama duzeltme cok kisa ({len(result)}/{original_length} char), "
                f"reddedildi"
            )
            return None
        return result
    except Exception as e:
        _log(f"    Ollama fix hatasi: {e}")
        return None


def _resolve_repo_name(repo_name: str, known_repos: list[str], client: AzureDevOpsClient, work_item_id: str) -> str:
    """Repo adini dogrula, bulunamazsa work item'dan cikar."""
    from agile_sdlc_crew.pipeline import find_repo_name

    if repo_name and repo_name in known_repos:
        return repo_name

    if repo_name:
        matched = find_repo_name(repo_name, known_repos)
        if matched:
            return matched
        _log(f"  Repo '{repo_name}' bilinen repolarda yok, work item'dan denenecek")

    # Work item description'dan _git/ URL'i ara
    try:
        wi = client.get_work_item(int(work_item_id))
        desc = ""
        fields = wi.get("fields", {})
        if fields:
            desc = fields.get("System.Description", "") or ""
        if not desc:
            desc = wi.get("aciklama", "") or ""
        git_url_match = re.search(r'_git/([A-Za-z0-9._-]+)', desc)
        if git_url_match:
            candidate = git_url_match.group(1).strip("/")
            if candidate in known_repos:
                _log(f"  Work item URL'den repo bulundu: '{candidate}'")
                return candidate
            matched = find_repo_name(candidate, known_repos)
            if matched:
                _log(f"  Work item URL'den repo eslesti: '{candidate}' -> '{matched}'")
                return matched
    except Exception:
        pass

    raise ValueError("Repo adi belirlenemedi")


def _enrich_plan_with_agent(
    plan: dict,
    agile_crew,
    client: AzureDevOpsClient,
    repo_name: str,
    work_item_id: str,
    requirements_text: str,
    tracker,
    hal=None,
    repo_mgr=None,
) -> dict:
    """HAL'in eksik biraktigi alanlari tamamlar. HAL varsa HAL ile, yoksa agent ile.

    Eksik durumlar:
    - Degisiklik listesi bos
    - Dosya yolu var ama current_code/new_code yok
    """
    changes = plan.get("changes", [])

    # 1. Hic degisiklik yoksa
    if not changes:
        if hal:
            # HAL ile tekrar dene - daha spesifik sor
            _log("  HAL plan bos, ayni sohbette tekrar deneniyor...")
            retry = hal.followup(
                f"#{work_item_id} icin {repo_name} reposunda degisecek dosyalari, "
                f"mevcut kodu ve yeni kodu goster."
            )
            retry_parsed = hal.parse_analysis_response(retry)
            for hc in retry_parsed.get("changes", []):
                plan["changes"].append({
                    "file_path": hc["path"],
                    "change_type": hc.get("change_type", "edit"),
                    "description": hc.get("description", ""),
                    "current_code": hc.get("current_code", ""),
                    "new_code": hc.get("code", ""),
                })
            if not plan["changes"]:
                _log("  HAL 2. deneme de bos, architect agent deneniyor...")
                try:
                    analysis_crew = agile_crew.create_analysis_crew()
                    result = analysis_crew.kickoff(inputs={
                        "work_item_id": work_item_id,
                        "target_repo": repo_name,
                    })
                    agent_plan = _parse_architect_output(result.raw or "")
                    plan["changes"] = agent_plan.get("changes", [])
                    _log(f"  Architect agent: {len(plan['changes'])} dosya")
                except Exception as e:
                    _log(f"  Architect agent basarisiz: {e}")
            else:
                _log(f"  HAL 2. deneme: {len(plan['changes'])} dosya")
        else:
            _log("  Plan bos, architect agent ile tamamlaniyor...")
            try:
                analysis_crew = agile_crew.create_analysis_crew()
                result = analysis_crew.kickoff(inputs={
                    "work_item_id": work_item_id,
                    "target_repo": repo_name,
                })
                agent_plan = _parse_architect_output(result.raw or "")
                plan["changes"] = agent_plan.get("changes", [])
                plan["summary"] = plan.get("summary") or agent_plan.get("summary", "")
                _log(f"  Architect agent: {len(plan['changes'])} dosya")
            except Exception as e:
                _log(f"  Architect agent basarisiz: {e}")
        return plan

    # 2. Degisiklik var ama kod eksik -> dosyayi repodan oku, agent ile tamamla
    enriched = []
    for ch in changes:
        file_path = ch.get("file_path", "")
        current_code = ch.get("current_code", "")
        new_code = ch.get("new_code", "")
        description = ch.get("description", "")

        # current_code ve new_code varsa -> tamam, dokunma
        if current_code and new_code:
            enriched.append(ch)
            continue

        # Dosyayi repodan oku (local oncelikli)
        if file_path and not new_code:
            _log(f"  Kod eksik: {file_path}, repodan okunup agent ile tamamlaniyor...")
            full_content = ""
            try:
                if repo_mgr:
                    full_content = repo_mgr.get_file_content(repo_name, file_path, "main")
                else:
                    full_content = client.get_file_content(repo_name, file_path, "main")
            except Exception:
                full_content = ""

            if full_content:
                # Developer agent ile kodu olustur
                code_crew = agile_crew.create_code_crew()
                code_result = code_crew.kickoff(inputs={
                    "work_item_id": work_item_id,
                    "target_repo": repo_name,
                    "target_file": file_path,
                    "change_description": description or requirements_text[:2000],
                    "current_code": full_content[:6000],
                    "new_code": f"[Degisiklik: {description}]",
                    "start_marker": "",
                    "end_marker": "",
                })
                raw_code = _extract_code_from_output(code_result.raw or "")
                if raw_code.strip():
                    ch["new_code"] = raw_code
                    ch["current_code"] = full_content
                    _log(f"    Agent kod uretti: {len(raw_code)} karakter")
                else:
                    _log(f"    Agent bos dondurdu, HAL ciktisi korunuyor")

        enriched.append(ch)

    plan["changes"] = enriched
    return plan


def _md_to_html(md: str) -> str:
    """Basit Markdown → HTML donusumu (Azure DevOps yorumlari icin)."""
    import html as _html
    lines = md.split("\n")
    result = []
    in_list = False
    in_code = False
    in_table = False      # pipe tablo (| a | b |) — ilk satir baslik, |---| atlanir
    table_header_done = False
    for line in lines:
        # Code block
        if line.strip().startswith("```"):
            if in_table:
                result.append("</table>")
                in_table = False
            if in_code:
                result.append("</pre>")
                in_code = False
            else:
                result.append("<pre>")
                in_code = True
            continue
        if in_code:
            result.append(_html.escape(line))
            continue
        stripped = line.strip()
        # Pipe tablo satiri: '| a | b |' (job #191 WI yorumunda duz metin kalmisti)
        if stripped.startswith("|") and stripped.endswith("|") and len(stripped) > 1:
            cells = [c.strip() for c in stripped[1:-1].split("|")]
            if all(re.fullmatch(r":?-{3,}:?", c) for c in cells if c) and any(cells):
                continue  # ayirici satir
            if in_list:
                result.append("</ul>")
                in_list = False
            if not in_table:
                result.append("<table>")
                in_table = True
                table_header_done = False
            tag = "th" if not table_header_done else "td"
            result.append("<tr>" + "".join(f"<{tag}>{_format_inline(c)}</{tag}>" for c in cells) + "</tr>")
            table_header_done = True
            continue
        if in_table:
            result.append("</table>")
            in_table = False
        # Liste kapat
        if in_list and not stripped.startswith("- ") and not stripped.startswith("* "):
            result.append("</ul>")
            in_list = False
        if not stripped:
            result.append("<br>")
            continue
        # Headings (#### → h5, ### → h4, ## → h3, # → h2)
        if stripped.startswith("#### "):
            result.append(f"<h5>{_html.escape(stripped[5:])}</h5>")
            continue
        if stripped.startswith("### "):
            result.append(f"<h4>{_html.escape(stripped[4:])}</h4>")
            continue
        if stripped.startswith("## "):
            result.append(f"<h3>{_html.escape(stripped[3:])}</h3>")
            continue
        if stripped.startswith("# "):
            result.append(f"<h2>{_html.escape(stripped[2:])}</h2>")
            continue
        # Horizontal rule
        if stripped == "---":
            result.append("<hr>")
            continue
        # List items
        if stripped.startswith("- ") or stripped.startswith("* "):
            if not in_list:
                result.append("<ul>")
                in_list = True
            item = stripped[2:]
            # Checkbox
            if item.startswith("[ ] "):
                item = "☐ " + item[4:]
            elif item.startswith("[x] ") or item.startswith("[X] "):
                item = "☑ " + item[4:]
            result.append(f"<li>{_format_inline(item)}</li>")
            continue
        # Normal paragraf
        result.append(f"<p>{_format_inline(stripped)}</p>")
    if in_list:
        result.append("</ul>")
    if in_table:
        result.append("</table>")
    if in_code:
        result.append("</pre>")
    return "\n".join(result)


_INLINE_SAFE_TAG_RE = re.compile(
    r"&lt;(/?)(details|summary|br|hr|b|i|em|strong|u|sub|sup|small|code|pre|p|ul|ol|li|h[1-6]|table|tr|th|td)"
    r"\s*(/?)&gt;", re.I)


def _escape_inline(text: str) -> str:
    """Satır içi metni HTML'e güvenli kıl: `<`, `>` ve çıplak `&` kaçırılır; yalnız kendi şablonlarımızın
    kullandığı ÖZNİTELİKSİZ birkaç etiket geri açılır.

    İş kalemi yorumu HTML olarak gönderilir ve bu metnin içinde LLM çıktısı vardır (inceleyicinin sorun /
    düzeltme / özet metni) — o çıktı da PR yazarının kodundan ve açıklamasından etkilenir. Kaçırılmazsa
    `<img src=…>` ya da `<a href=…>` iş kalemine aynen girer; ayrıca `Collection<Order>` gibi teknik metin
    etiket sanılıp görünmez olur. Etiketler SİLİNMEZ, kaçırılır: metin okunur kalır."""
    text = re.sub(r"&(?!#?\w{1,10};)", "&amp;", text)
    text = text.replace("<", "&lt;").replace(">", "&gt;")
    return _INLINE_SAFE_TAG_RE.sub(r"<\1\2\3>", text)


def _format_inline(text: str) -> str:
    """Inline markdown: bold, italic, code, link. Girdi önce HTML'e karşı kaçırılır (`_escape_inline`)."""
    text = _escape_inline(text)

    def _link(m):
        # Yalnız http(s) hedefi bağlantı olur: `javascript:` / `data:` hedefi düz metin kalır.
        url = m.group(2).strip()
        if re.match(r"https?://", url, re.I):
            return f'<a href="{url.replace(chr(34), "&quot;")}">{m.group(1)}</a>'
        return f"{m.group(1)} ({url})"
    # Links: [text](url)
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', _link, text)
    # Inline code: `code`
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    # Bold: **text** veya __text__
    text = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'__([^_]+)__', r'<strong>\1</strong>', text)
    # Italic: *text* veya _text_
    text = re.sub(r'\*([^*]+)\*', r'<em>\1</em>', text)
    return text


def _add_wi_comment(client: AzureDevOpsClient, work_item_id: str, text: str):
    """Is kalemine HTML formatlı yorum ekler. Hata olursa sessizce gecer."""
    try:
        html_text = _md_to_html(text)
        client.add_comment(int(work_item_id), html_text)
    except Exception as e:
        _log(f"  Yorum eklenemedi: {e}")


def _get_work_item_title(client: AzureDevOpsClient, work_item_id: str, fallback: str = "Gelistirme") -> str:
    """Work item basligini al."""
    try:
        wi = client.get_work_item(int(work_item_id))
        return (
            wi.get("fields", {}).get("System.Title", "")
            or wi.get("baslik", "")
            or fallback
        )
    except Exception:
        return fallback


# ── Ana Pipeline ──────────────────────────────────

def run_pipeline(
    work_item_id: str,
    use_hal: bool = False,
    tracker: StatusTracker | None = None,
    job_id: int | None = None,
    *,
    kickoff_only: bool = False,
    kickoff_feedback: str = "",
):
    """11 adimli tam pipeline. CLI veya server'dan cagrilabilir.

    Orkestrasyon AgileSDLCFlow (CrewAI Flow) tarafindan yapilir.
    Bu fonksiyon geriye uyumlu ince bir wrapper'dir.

    kickoff_only=True ise step0 sonrasi pipeline durur (debug akisi). Bu
    durumda dondurulen deger None'dir; kickoff ciktisi job_steps tablosunda
    ve /tmp/crew_kickoff/job_<id>.json icinde bulunur.
    """
    from agile_sdlc_crew import db as _db
    from agile_sdlc_crew.flow import AgileSDLCFlow, _KickoffOnlyStop

    if tracker is None:
        tracker = StatusTracker()

    flow = AgileSDLCFlow()
    flow._tracker = tracker

    try:
        from agile_sdlc_crew.llm.resolver import job_llm_scope
        with job_llm_scope():  # iş kapsamlı model seçimi (kalite işleri)
            flow.kickoff(inputs={
                "work_item_id": str(work_item_id),
                "use_hal": use_hal,
                "job_id": job_id,
                "kickoff_only": bool(kickoff_only),
                "kickoff_feedback": kickoff_feedback or "",
            })
        tracker.finish()

        _log(f"\n{'='*60}")
        if kickoff_only:
            _log("  KICKOFF-ONLY TAMAMLANDI (incelemeyi bekliyor)")
        else:
            _log("  PIPELINE TAMAMLANDI!")
            _log(f"  PR #{flow.state.pr_id}: {flow.state.pr_url}")
        _log(f"{'='*60}")
        return None if kickoff_only else flow.state.pr_url

    except _KickoffOnlyStop as _stop:
        # Beklenen erken durdurma: kickoff-only modunda step0 sonrasi cikilir;
        # spike (faz 5) icin arastirma raporu yazildi, kod adimlari atlandi.
        tracker.finish()
        if type(_stop).__name__ == "_SpikeStop":
            _log("  Spike: araştırma raporu WI'a yazıldı, kod adımları atlandı — iş tamamlandı")
        else:
            _log("  Kickoff-only stop: pipeline beklendigi gibi durduruldu")
        return None

    except Exception as e:
        tracker.finish()
        # WI yasam dongusu (CREW_WI_LIFECYCLE): needs_info/needs_human → Blocked,
        # diger hata → PR yoksa baslangic durumuna geri al. Hata yutar.
        try:
            flow.wi_lifecycle_on_exception(e)
        except Exception:
            pass
        # NeedsHumanReview 'basarisiz' DEGIL: flow durumu zaten 'needs_human'
        # yazdi ve PR'i acik birakti. Job #188'de bu genel except onu fail_job
        # ile EZDI → DB 'failed' gosterdi (server.py'deki ayrim buraya kadar
        # gelemiyordu; #185'in needs_human olmasi elle duzeltmeydi).
        from agile_sdlc_crew.flow import NeedsHumanReview as _NHR
        if job_id and not isinstance(e, _NHR):
            try:
                _db.fail_job(job_id, str(e))
            except Exception:
                pass
        _log(f"\nHata: {e}")
        raise


# ── CLI Entry Points ──────────────────────────────────

def run():
    """CLI'dan pipeline calistir."""
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    use_hal = "--hal" in sys.argv

    if args:
        work_item_id = args[0]
    else:
        work_item_id = input("Azure DevOps Work Item ID: ").strip()

    if not work_item_id:
        _log("Hata: Work Item ID girilmedi.")
        sys.exit(1)

    tracker = StatusTracker()
    server = start_dashboard_server(port=DASHBOARD_PORT)
    _log(f"\n{'='*60}")
    _log(f"  DASHBOARD: http://localhost:{DASHBOARD_PORT}")
    _log(f"{'='*60}\n")
    try:
        webbrowser.open(f"http://localhost:{DASHBOARD_PORT}")
    except Exception:
        pass

    try:
        result = run_pipeline(work_item_id, use_hal=use_hal, tracker=tracker)
        return result
    finally:
        server.shutdown()


def serve():
    """Always-on server baslat."""
    from agile_sdlc_crew.server import main as server_main
    server_main()


def train():
    inputs = {"work_item_id": "0", "target_repo": ""}
    try:
        AgileSDLCCrew().create_analysis_crew().train(
            n_iterations=int(sys.argv[1]) if len(sys.argv) > 1 else 1,
            filename=sys.argv[2] if len(sys.argv) > 2 else "training_data.pkl",
            inputs=inputs,
        )
    except Exception as e:
        raise Exception(f"Egitim hatasi: {e}")


def replay():
    try:
        AgileSDLCCrew().create_analysis_crew().replay(
            task_id=sys.argv[1] if len(sys.argv) > 1 else ""
        )
    except Exception as e:
        raise Exception(f"Replay hatasi: {e}")


def test():
    inputs = {"work_item_id": "0", "target_repo": ""}
    try:
        AgileSDLCCrew().create_analysis_crew().test(
            n_iterations=int(sys.argv[1]) if len(sys.argv) > 1 else 1,
            eval_llm=sys.argv[2] if len(sys.argv) > 2 else None,
            inputs=inputs,
        )
    except Exception as e:
        raise Exception(f"Test hatasi: {e}")


if __name__ == "__main__":
    run()
