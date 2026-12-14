"""Pipeline davranis ayarlari — dashboard tarafindan yonetilen toggle'lar.

LLM secimi (llm/), embedding (embed/), provider (providers/) gibi paketlerden
sonra geriye kalan pipeline davranisi knob'lari (kickoff toggle, cost limit,
context budget, vs.) bu modulun schema + yaml store + helper'i ile yonetilir.

Cozumleme onceligi:
    1. config/pipeline_config.yaml (dashboard tarafindan yazilir)
    2. env (CREW_*) — geriye uyumluluk
    3. SCHEMA default

Yeni knob ekleme: SCHEMA listesine bir entry ekle ve call site'tan
`pipeline_config.get("CREW_X")` ile oku — env okumayi asagidaki helper yapar.
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

log = logging.getLogger("pipeline")

_CONFIG_FILE = Path(__file__).resolve().parent / "config" / "pipeline_config.yaml"


# Knob schemas. UI bu listeden form uretir.
# type: "bool" | "int" | "float" | "str"
# bool: env'de "1"/"true"/"yes" -> True
SCHEMA: list[dict] = [
    # ── Pipeline davranis toggle'lari ──
    {
        "key": "CREW_KICKOFF_MEETING",
        "label": "Kickoff Toplantısı",
        "type": "bool",
        "default": True,
        "desc": "Her is basinda 4 ajanin katildigi kickoff adimi. Kapatirsan ilgili adim atlanir.",
    },
    {
        "key": "CREW_SM_REVIEW",
        "label": "Scrum Master İncelemesi",
        "type": "bool",
        "default": False,
        "desc": "Her adim sonrasi SM kalite kontrolu. Ek LLM cagrisi yapar — maliyeti artirir.",
    },
    {
        "key": "CREW_STRUCTURED_REVIEW",
        "label": "Yapısal Review Madde Takibi",
        "type": "bool",
        "default": True,
        "desc": "Reviewer'in REVIEW_ISSUES_JSON madde listesini parse edip developer'a "
                "dogrudan aktarma + verify_review_task ile madde-madde kapanma dogrulamasi "
                "(yakinsayan dongu). Sadece blocker/major maddeler bloklar; minor → oneri "
                "(yorum, RED sebebi degil). Reviewer JSON uretemezse eski davranisa (ham "
                "review_text → _amend_plan → tum plan dosyalarini yeniden yaz) doner.",
    },
    {
        "key": "CREW_ANALYZE_WI_MEDIA",
        "label": "WI Görsel/Link Analizi",
        "type": "bool",
        "default": True,
        "desc": "Work item description'daki gorseller ve linkler analiz edilsin mi?",
    },
    {
        "key": "CREW_TASK_GUARDRAILS",
        "label": "Task Guardrails",
        "type": "bool",
        "default": False,
        "desc": "Architect (JSON) ve Developer (kod) ciktilarini CrewAI guardrail ile dogrula; basarisizsa agent otomatik retry eder.",
    },
    {
        "key": "CREW_KNOWLEDGE_RAG",
        "label": "Knowledge RAG",
        "type": "bool",
        "default": False,
        "desc": "Domain knowledge'i backstory yerine CrewAI Knowledge/RAG ile ver. OLCULDU (job #182, 2026-07-29): FAYDASIZ, ACMA. knowledge/*.md dosyalari 2.8-4.5 KB, chunk_size=4000 -> her biri 1-2 chunk; results_limit=5 + score_threshold=0.6 ile retrieval her sorguda DOKUMANIN TAMAMINI donuyor (kapsam %100-104). Cop sorgu ve gercek sorgu birebir ayni sonucu veriyor. Karsiliginda CrewAI her gorev icin _get_knowledge_search_query ile TUM task prompt'unu (~20k token) modele yollayip arama cumlesi uretiyor: job #182'de 23 ekstra cagri = 5.62 USD = toplam maliyetin %37'si. Kapaliyken ayni dokumanlar backstory'ye giriyor (~0.31 USD, sistem prompt prefix'inde daha iyi cache'lenir). Chunk ayarini duzeltmek de kurtarmaz: embedder (multilingual-e5-large) ayirt edici degil - bos string 0.77, anlamsiz metin 0.81, ilgili sorgu 0.85 skor aliyor.",
    },
    {
        "key": "CREW_REPO_HISTORY_SUGGEST",
        "label": "Geçmiş-İş Repo Önerisi",
        "type": "bool",
        "default": False,
        "desc": "Başarılı geçmiş işleri (içerik+dosya yolu→repo) vector indekse al; yeni işte repo kararına advisory öneri olarak kickoff/discover/technical-design'a besle. Architect son kararı verir.",
    },
    {
        "key": "CREW_REPO_HISTORY_MIN_SCORE",
        "label": "Repo Önerisi Min. Skor",
        "type": "float",
        "default": 0.1,
        "min": 0.0,
        "desc": "Geçmiş-iş repo önerisinin kabul edileceği minimum benzerlik skoru. Altındaki öneriler yok sayılır.",
    },
    {
        "key": "CREW_AZ_BACKFILL_WORKERS",
        "label": "Azure Backfill Worker Sayısı",
        "type": "int",
        "default": 8,
        "min": 1,
        "desc": "Azure DevOps backfill sırasında PR/WI çekmek için eşzamanlı thread sayısı.",
    },
    {
        "key": "CREW_AZ_BACKFILL_LIMIT",
        "label": "Azure Backfill Maks. WI",
        "type": "int",
        "default": 0,
        "min": 0,
        "desc": "Taranacak maksimum done work item sayısı (güncelden geriye). 0 = limitsiz (tümü).",
    },
    {
        "key": "CREW_AZ_DONE_STATES",
        "label": "Azure 'Done' Durumları",
        "type": "str",
        "default": "Done",
        "desc": "Backfill'de 'tamamlanmış' sayılan WI durumları (virgülle ayrılmış). Sadece Done okunur; ek durum gerekirse 'Done,Closed' gibi genişlet.",
    },

    # ── Maliyet kontrolu ──
    {
        "key": "CREW_MAX_JOB_COST",
        "label": "Maks. Iş Maliyeti (USD)",
        "type": "float",
        "default": 5.0,
        "min": 0.5,
        "desc": "Kumulatif LLM maliyeti bu degeri asarsa pipeline durur, WI'ya yorum atilir.",
    },
    {
        "key": "CREW_PRICE_INPUT_USD_PER_M",
        "label": "Input Token Fiyatı (USD / 1M)",
        "type": "float",
        "default": 3.0,
        "desc": "Maliyet hesabi icin. Default: Sonnet.",
    },
    {
        "key": "CREW_PRICE_OUTPUT_USD_PER_M",
        "label": "Output Token Fiyatı (USD / 1M)",
        "type": "float",
        "default": 15.0,
        "desc": "Maliyet hesabi icin. Default: Sonnet.",
    },

    # ── Iterasyon ve retry limitleri ──
    {
        "key": "CREW_ARCHITECT_MAX_ITER",
        "label": "Architect Max Iter",
        "type": "int",
        "default": 10,
        "min": 1,
        "desc": "Mimar ajanin maksimum iterasyon sayisi.",
    },
    {
        "key": "CREW_REVIEW_MAX_RETRIES",
        "label": "Review Max Retry",
        "type": "int",
        "default": 1,
        "min": 0,
        "desc": "Code review reddedince kac kez yeniden gelistirme dongusu calisir. Her retry pahali (developer+reviewer yeniden calisir); 1 onerilir.",
    },
    {
        "key": "CREW_TECH_DESIGN_MAX_ATTEMPTS",
        "label": "Teknik Tasarim Max Deneme",
        "type": "int",
        "default": 2,
        "min": 1,
        "desc": "Architect tool'suz plan uretimi (Faz B) parse tutmazsa kac kez yeniden dener. 2 onerilir: 1. deneme format hatasiysa 2. genelde duzeltir; 3+ nadiren yardim eder, sadece Opus cagrisi yakar (refuzal zaten erken kesilir).",
    },

    # ── Context bütçeleri ──
    {
        "key": "CREW_SUMMARIZE_FORWARD",
        "label": "Ozet-Ileri Besleme",
        "type": "bool",
        "default": False,
        "desc": "Acikken: cok adima tasinan buyuk metinler (requirements) her prompt'ta HAM yerine bir kez Haiku ile ozetlenip tekrar kullanilir → tekrarlanan input token azalir. KAPALI (default): sadece truncate. Bilgi kaybi riski var → bir WI ile dogrula.",
    },
    {
        "key": "CREW_DEV_CONTEXT_BUDGET",
        "label": "Developer Context Bütçesi",
        "type": "int",
        "default": 12000,
        "min": 1000,
        "desc": "Developer ajana verilen toplam mevcut kod context limiti (karakter).",
    },
    {
        "key": "CREW_DEV_CONTEXT_PER_FILE",
        "label": "Developer Per-File Context",
        "type": "int",
        "default": 2000,
        "min": 200,
        "desc": "Developer ajana verilen tek dosya basina context limiti (karakter).",
    },
    {
        "key": "CREW_MIN_WI_CONTENT_CHARS",
        "label": "Min. WI İçerik Eşiği",
        "type": "int",
        "default": 100,
        "min": 0,
        "desc": "Plain text WI icerigi bu kadarin altindaysa pipeline baslamaz.",
    },

    # ── Claude CLI subprocess ──
    {
        "key": "CREW_CLAUDE_CLI_TIMEOUT",
        "label": "Claude CLI Timeout (sn) — toplam ömür",
        "type": "int",
        "default": 300,
        "min": 30,
        "desc": "Claude CLI subprocess TOPLAM-ömür hard timeout'u. Aşılınca tüm process-group SIGKILL. Karmasik kod uretiminde Opus 60-180s alabilir.",
    },
    {
        "key": "CREW_CLAUDE_CLI_IDLE_TIMEOUT",
        "label": "Claude CLI Idle Timeout (sn)",
        "type": "int",
        "default": 90,
        "min": 0,
        "desc": "Event-arası sessizlik hard timeout'u. claude -p ağında sessizce (HİÇ stream event üretmeden) takılırsa bu kadar saniye içinde SIGKILL (toplam-ömür beklemeden). job 169'da 283s tam sessiz stall yaşandı; bu onu ~idle_s içinde keser. 0 = kapalı (sadece toplam-ömür).",
    },

    # ── Resume kontrolu ──
    {
        "key": "CREW_ENABLE_RESUME",
        "label": "Cache'ten Resume",
        "type": "bool",
        "default": True,
        "desc": "Onceki job'dan tamamlanan adimlar cache'ten okunarak atlanir — build/review'de olen bir isi PAHALI ADIMLARI TEKRAR KOSMADAN devam ettirmek icin. Kapsam: requirements, kickoff, technical_design, create_branch, implement, create_pr, review, test_planning, uat. Resume edilen adim YAN ETKI URETMEZ: push etmez, branch/PR yaratmaz. Review yalnizca ONAY ile bittiyse resume edilir (red edilmis review resume edilmez). State cikarilamazsa (plan JSON bozuk, PR id yok) adim normal kosar. Vendor/yeni context ile tamamen taze calistirmak icin kapat.",
    },

    # ── Repo deps (vendor/) ──
    {
        "key": "CREW_INSTALL_DEPS",
        "label": "Repo Deps Install",
        "type": "bool",
        "default": False,
        "desc": "Hedef repo'da composer install / go mod vendor / npm install calistir. vendor/node_modules klasoru olusur, agent'lar 3rd-party kodu da inceleyebilir. UYARI: ilk install yavas (5-15dk).",
    },
    {
        "key": "CREW_VENDOR_INDEX",
        "label": "Vendor Vector Index",
        "type": "bool",
        "default": False,
        "desc": "vendor/node_modules altindaki 3rd-party paketleri (composer.json/package.json'daki require listesinden) vector DB'ye index'le. Semantic search Butterfly/Laravel framework kodunda da arar. Per-paket max 300 chunk; CREW_VENDOR_INCLUDE env ile ek path eklenir.",
    },
    {
        "key": "CREW_CLI_REPO_TOOLS",
        "label": "Architect Repo Araclari (claude -p --add-dir)",
        "type": "bool",
        "default": False,
        "desc": "Teknik tasarimda architect'e klonlanmis hedef repoyu --add-dir ile, Read/Grep/Glob'u --allowedTools ile ver. Architect gercek kodu kesfeder (mevcut servisi bulup 'modify' yapar; yeni dosya halusine etmez). UYARI: agent ekstra tur/sure harcayabilir.",
    },
    {
        "key": "CREW_CLI_CALL_MAX_USD",
        "label": "Çağrı-başı Maks $ (repo-tool keşif cap)",
        "type": "float",
        "default": 0.0,
        "min": 0.0,
        "desc": "Repo araçlı (--add-dir) claude çağrılarına çağrı-başı dolar cap'i (claude --max-budget-usd). Architect/implement otonom derin keşfe dalıp tek çağrıda 27-tur/$1.6 şişebiliyor; bu onu sınırlar. 0 = limitsiz.",
    },
    {
        "key": "CREW_CLI_EFFORT",
        "label": "claude -p Efor Seviyesi (baseline)",
        "type": "str",
        "default": "low",
        "desc": "Pipeline claude -p çağrılarına --effort ile zorlanan BASELINE efor (low/medium/high/xhigh/max). Kullanıcının global ~/.claude/settings.json effortLevel (high/xhigh) ayarını DEVRALMASIN — otomatik pipeline'da düşük efor yeterli, yüksek efor her çağrıyı çok yavaşlatır. NOT: haiku efor desteklemez → yalnız efor-destekli modellerde eklenir. Boş = ekleme (global ayarı devral).",
    },
    {
        "key": "CREW_CLI_EFFORT_ARCHITECT",
        "label": "Mimar Efor Seviyesi",
        "type": "str",
        "default": "high",
        "desc": "Yazılım mimarı (software_architect) çağrıları için efor — planı o ürettiği için en kritik agent, baseline'dan YÜKSEK olur (low/medium/high/xhigh/max). Diğer agent'lar CREW_CLI_EFFORT (baseline) kullanır. Hard timeout (CREW_CLAUDE_CLI_TIMEOUT) yüksek efordaki takılmaları yine keser. Boş = baseline kullan.",
    },
    {
        "key": "CREW_CLI_DISABLE_ADVISOR",
        "label": "claude -p Advisor Kapat",
        "type": "bool",
        "default": True,
        "desc": "Pipeline claude -p çağrılarında global advisorModel'i (--settings ile) boşaltıp advisor'ı kapat. Otomatik çağrıların her birinde ekstra danışman modeline (fable vb.) gitmesi = fazladan gecikme/maliyet.",
    },
    {
        "key": "CREW_PLAN_GATE",
        "label": "Plan Completeness Gate",
        "type": "bool",
        "default": False,
        "desc": "Teknik tasarım sonrası, her FR/AC'nin plandaki bir değişikliğe karşılık geldiğini ucuz (haiku) denetçiyle doğrula; boşluk varsa architect'i geri bildirimle bir kez yeniden çalıştırıp planı genişlet. Eksik-kapsam planların implement'e ulaşmasını engeller.",
    },
    {
        "key": "CREW_VARIABLE_ENVELOPE",
        "label": "Değişken Bütçe Zarfı (S/M/L)",
        "type": "bool",
        "default": False,
        "desc": "İş bütçesini ve review retry sayısını WI karmaşıklığına göre belirle: FR+TR+AC sayısı, plan dosya sayısı, keşif gerekip gerekmediği. S=$5/1 retry, M=$10/2, L=$18/3. İki aşamada hesaplanır (analiz sonrası kaba, plan sonrası kesin) ve YALNIZCA YÜKSELİR — aşağı düzeltme, halihazırda harcanmış bütçenin altında bir tavan üretip işi anında öldürebilir. Kapalıysa CREW_MAX_JOB_COST ve CREW_REVIEW_MAX_RETRIES sabitleri geçerli. Job #179 L sınıfına giriyordu ve M zarfında ($10) boğuldu.",
    },
    {
        "key": "CREW_CONTRACT_GATE",
        "label": "Dosyalar-Arası Sözleşme Kapısı",
        "type": "bool",
        "default": False,
        "desc": "Push öncesi arity kontrolü (LLM yok): eklenen metot çağrısının argüman sayısı repodaki imzayla uyuşuyor mu. php -l bu sınıfı GÖREMEZ çünkü geçici dosyada izole çalışır — job #179'da Allocator.php luggageSuffix'e 4. argüman geçti, imza 3 parametreliydi, PHP fazlasını sessizce yuttu, linter PASS verdi, reviewer da kaçırdı ve düzenleme tamamen no-op oldu. İhlalde push iptal edilir ve WI'ya yazılır. Sadece PHP; diğer dillerde atlanır.",
    },
    {
        "key": "CREW_CONTRACT_FIX_RETRY",
        "label": "Sözleşme İhlalinde Developer Düzeltme Turu",
        "type": "bool",
        "default": True,
        "desc": "Sözleşme kapısı bir dosyayı reddettiğinde dosyayı sessizce atlamak yerine developer'a TEK düzeltme çağrısı yap (kapının somut bulgusuyla: satır, metot, parametre sayısı). Job #186'da bulgu yalnızca WI yorumuna yazıldı, dosya atlandı, 1/2 push → %70 eşiği → iş $4.89'da öldü; ~$0.3'lük tek çağrı kurtarırdı. Yalnızca kapı reddettiğinde ve tek kez koşar, bütçe zarfına dahildir. Kapalıysa eski davranış (atla, WI'ya yaz).",
    },
    {
        "key": "CREW_WI_COMMENTS",
        "label": "WI Yorumlarını Oku (insan yönlendirmesi)",
        "type": "bool",
        "default": True,
        "desc": "Pipeline WI'ı bugüne kadar yalnızca alanlardan okuyordu (Başlık/Açıklama/Kabul Kriterleri); yorumlar Azure'da AYRI bir endpoint ve hiç çağrılmıyordu. Oysa ekip eksikleri çoğunlukla yorumda cevaplıyor. Ölçüldü: WI #73061 hazırlık kapısından 5/100 ile döndü, ardından 11 insan yorumu tam da eksik kriterleri yazdı ('noktanın lokasyonu shipment_cod_allowed'da değilse kapıda ödeme gösterilmeyecek', 'evet, tüm kargolar için geçerli'), iş 10 gün sonra yeniden koşturuldu ve YİNE 5/100 verdi; WI #73732'de çalışan bir curl komutu ve 'Dalli'yi de dahil edebiliriz' kapsam kararı aynı şekilde görülmedi. Açıkken bot olmayan yorumlar kronolojik olarak BA context'ine ve karar veren adımlara (kickoff, teknik tasarım, implement, review, test, UAT) girer; hazırlık kapısının içerik uzunluğuna da sayılır. Kapatmak eski davranışa döner.",
    },
    {
        "key": "CREW_KICKOFF_GUIDANCE_IN_STEPS",
        "label": "Kickoff kılavuzu adımlarda",
        "type": "bool",
        "default": True,
        "desc": "Kickoff kılavuzundaki kurallar (Retro → 'Kılavuza ekle', kickoff feedback'i) iş analizi ve teknik tasarım bağlamının sonuna da eklenir. Eskiden yalnız kickoff toplantısı okuyordu; toplantı kapalıyken eklenen kurallar hiçbir işe ulaşmıyordu.",
    },
    {
        "key": "CREW_READINESS_GATE",
        "label": "Hazırlık Kapısı (WI detay yeterliliği)",
        "type": "bool",
        "default": True,
        "desc": "İki aşamalı: (1) BA çıktısındaki readiness skoru (0-100, 'geliştirici kimseye sormadan uygulayabilir mi?') deterministik cezalarla düzeltilir (AC alanı boş −15, açık soru başına −3, en çok −15); eşiğin altındaysa iş `needs_info`'ya alınır, eksik detaylar WI'a Türkçe yorum olarak yazılır. (2) BA geçirdi ama mimar keşifte 'INSUFFICIENT' dedi ya da amend sonrası plan kapsamı eşiğin altındaysa yine `needs_info`; mimarın teşhisi yoruma girer. İş silinmez, ↻ ile tekrar kuyruğa alınır. Job #190 (WI 73061): 4 repoya yayılan, veri kaynağı tanımsız iş için kör plan + implement'e ($10+) girilecekti; teşhis ($1.5) WI'a hiç yazılmadı.",
    },
    {
        "key": "CREW_READINESS_MIN_SCORE",
        "label": "Hazırlık Skoru Eşiği (0-100)",
        "type": "int",
        "default": 60,
        "desc": "Aşama 1 eşiği. BA skoru (cezalar sonrası) bunun altındaysa iş başlamadan `needs_info`. 60: 'çoğu şey belli, birkaç boşluk var' sınırı; 73061 gibi veri kaynağı/repo belirsiz işler 40'ın altında kalır.",
    },
    {
        "key": "CREW_READINESS_MIN_COVERAGE",
        "label": "Plan Kapsam Eşiği (%)",
        "type": "int",
        "default": 50,
        "desc": "Aşama 2 eşiği. Plan kapıları (amend dahil) sonrasında planın kapsadığı gereksinim yüzdesi bunun altındaysa `needs_info`. 73061'de 4/25 = %16 idi.",
    },
    # ── Scrum islevleri — Faz 1: WI yasam dongusu + Definition of Done ──
    {
        "key": "CREW_WI_LIFECYCLE",
        "label": "WI Yaşam Döngüsü (board durum geçişleri)",
        "type": "bool",
        "default": False,
        "desc": "Pipeline iş kaydının System.State alanını takımın süreciyle senkron taşır: iş kuyruğa alındı → In Progress (Active; önceki durum jobs.wi_state_before'a yazılır, kuyruktan silinirse ya da sunucu restart'ında yarım kalırsa oraya dönülür), iş sorunsuz bitti → Code Review, sorun olursa (hata, needs_info, needs_human) → başlangıç durumu (Backlog/To Do) — PR açık olsa bile. PR açıldığında Code Review'a geçilmez: review/build/test turları hâlâ başarısız olabilir, yarım iş incelemeye alınmaz. Durum adları sabit değil: tipin süreç durum listesinden tercih sırasıyla seçilir; süreçte yoksa geçiş yapılmaz. GÜVENLİK: yalnızca Proposed (Backlog/To Do) + In Progress/Code Review/Blocked'taki WI'lara dokunur — QA, UAT, Preprod, Ready for Production, Done'daki (insanın ilerlettiği) WI asla geri çekilmez. QA'ya ve Done'a hiç taşınmaz (insanın kararı). Bugüne kadar hiç yazılmıyordu: 73121'i (job #189 PR + review + build yeşil) insanlar elle 'Ready for Production'a taşıdı. Takımın board'una yazdığı için varsayılan KAPALI; dry-run ve kickoff-only'de her zaman kapalı.",
    },
    {
        "key": "CREW_WI_ASSIGN_IF_EMPTY",
        "label": "Atanmamış WI'ı Pipeline Kullanıcısına Ata",
        "type": "bool",
        "default": False,
        "desc": "WI Yaşam Döngüsü açıkken, iş alındığında System.AssignedTo BOŞSA PAT sahibine (connectionData.authenticatedUser) atar. Dolu atama asla değiştirilmez; PR açıldıktan sonra da devralınmaz. Kapalıysa atama hiç yapılmaz.",
    },
    {
        "key": "CREW_DOD_CHECKLIST",
        "label": "Definition of Done Tablosu",
        "type": "bool",
        "default": True,
        "desc": "Tamamlanma raporuna deterministik DoD tablosu ekler: kod incelemesi onaylandı (REVIEW_DECISION: APPROVE), açık review maddesi yok, PR test build'i yeşil, UAT kabul etti (Overall ACCEPTED ve 0 FAIL), test dosyası dahil (CREW_REQUIRE_TESTS ise zorunlu), PR bağlı. ✅ geçti · ❌ kaldı · ⚪ doğrulanamadı (ör. repoda PR-test pipeline'ı yok). LLM çağrısı yok, yalnızca yorum — risk yok. Job #189 `completed` bitmişti ama UAT raporu REJECTED (AC2 FAIL) idi; terminal sözleşme bunu göstermiyordu.",
    },
    {
        "key": "CREW_DOD_ENFORCE",
        "label": "DoD Geçilemezse needs_human",
        "type": "bool",
        "default": False,
        "desc": "DoD'da zorunlu bir madde açıkça ❌ ise iş `completed` yerine `needs_human` olur (PR açık kalır, WI Yaşam Döngüsü açıksa başlangıç durumuna döner). ⚪ doğrulanamayan maddeler bloklamaz. Varsayılan kapalı: UAT ajanı yalnızca PR diff'ini görüyor — #189'daki AC2 FAIL, reviewer R1 gibi yanlış pozitif olabilir (ru_RU anahtarları repoda zaten vardı). Önce birkaç koşuda tabloyu izleyin, sonra açın.",
    },
    # ── Scrum islevleri — Faz 2: tahminleme + alt is kayitlari ──
    {
        "key": "CREW_ESTIMATE",
        "label": "Story Point Tahmini",
        "type": "bool",
        "default": True,
        "desc": "BA çıktısındaki `estimate` bloğu (Fibonacci SP + güven + gerekçe) ile yapısal sinyaller (FR/TR/AC sayısı, plan dosya sayısı, keşif) birleştirilir: nihai = max(BA, yapısal), yalnızca yükselir (zarf gibi). İki aşama: requirements (kaba) → plan (kesin). Sonuç loglanır, `jobs.estimate_sp`'ye yazılır ve tamamlanma yorumunda 'Takım tahmini 2 SP · Pipeline tahmini 5 SP · Gerçekleşen 17 dk · $3.96' satırı olur (retrospektif verisi: takım ile pipeline tahmini yan yana). Azure'a YAZMAZ — yazma için CREW_WI_WRITE_ESTIMATE. LLM çağrısı yok.",
    },
    {
        "key": "CREW_WI_WRITE_ESTIMATE",
        "label": "Tahmini WI'a Yaz (StoryPoints)",
        "type": "bool",
        "default": False,
        "desc": "Plan kesinleştiğinde nihai SP'yi WI'a yazar — sırayla Custom.StoryPoints (org'un gerçek alanı: son 45 günde 153 Task'ın 150'sinde dolu; board, sprint raporu ve velocity bunu okur) → Microsoft.VSTS.Scheduling.StoryPoints → Effort. YALNIZCA alan boşsa — insan tahmini asla ezilmez (73121'de takım 2 SP, 73061'de 3 SP girmişti; bunlara dokunulmaz, tamamlanma yorumunda 'Takım tahmini 2 SP · Pipeline tahmini 5 SP' yan yana yazılır). Board'a yazdığı için varsayılan kapalı; dry-run/kickoff-only'de kapalı.",
    },
    {
        "key": "CREW_WI_CHILD_TASKS",
        "label": "Plandan Alt İş Kaydı (child Task) Aç",
        "type": "bool",
        "default": False,
        "desc": "WI bir PARENT tipiyse (User Story, Bug, Feature, Epic, Improvement) teknik plan kesinleştiğinde her plan değişikliği için `crew-generated` etiketli bir child Task açar (başlık '[repo] Düzenle Dosya.php — açıklama', alan/iterasyon parent'tan); step6'da dosya push edildikçe ilgili Task Done'a çekilir. WI zaten Task ise (takımın olağan durumu) hiçbir şey yapmaz. Parent'ta üretilmiş child varsa yeniden açmaz (retry/resume idempotent). Board'a yazdığı için varsayılan kapalı.",
    },
    {
        "key": "CREW_WI_CHILD_TASKS_MAX",
        "label": "En Çok Alt İş Kaydı",
        "type": "int",
        "default": 8,
        "min": 1,
        "desc": "Plan değişikliği bu sayıyı aşarsa child'lar dosya yerine dizine (ilk iki seviye) göre gruplanır; en çok bu kadar child açılır.",
    },
    # ── Scrum islevleri — Faz 3: retrospektif ──
    {
        "key": "CREW_RETRO",
        "label": "Retrospektif Raporu (dashboard 🔁)",
        "type": "bool",
        "default": True,
        "desc": "Board'daki 🔁 Retro butonu ve /api/retro: seçili sprintin (ya da son N günün) pipeline işlerinden deterministik öğrenme raporu — sonuç dağılımı ve nedenleri, kırılan adımlar, review ilk-tur onayı / düzeltme turu, PR build, UAT kabul/red, teslim edilen SP ve SP başına dk/$, tekrar koşan WI'lar, en pahalı işler. Veriye bağlı eşiklerden kılavuz-kuralı önerileri üretir; kurallar yalnızca insan 'Kılavuza ekle' dediğinde kickoff kılavuzuna girer. LLM çağrısı yok, salt okunur.",
    },
    {
        "key": "CREW_COST_ANALYTICS",
        "label": "Maliyet Analizi (dashboard Maliyet sekmesi)",
        "type": "bool",
        "default": True,
        "desc": "Maliyet sekmesi ve /api/costs: llm_calls tablosundan adım / model sınıfı / ajan / iş kırılımı, token dağılımı ve eşiğe bağlı bulgular (harcama yoğunlaşması, iş başına çağrı sayısı yüksek adımlar, önbellek okuma-yazma oranı, ortalamayı katlayan işler). Veri zaten yazılıyor — bu sadece okuyor: LLM çağrısı yok, yazma yok, maliyeti sıfır.",
    },
    # ── Kalite işi alımı (New Relic + SonarQube) ──
    {
        "key": "CREW_QUALITY_INTAKE",
        "label": "Kalite İşi Alımı (Genel bakış · Kalite kartı)",
        "type": "bool",
        "default": False,
        "desc": "New Relic / SonarQube bulgularını skor + SP bütçesine göre seçip sprintte User Story + child Task açar ve her Task'ı pipeline kuyruğuna alır (needs_human olanlar hariç). Board'a yazar ve maliyetli iş başlatır — bu yüzden varsayılan kapalı. /api/quality/preview yazmadan aynı seçimi gösterir.",
    },
    {
        "key": "NEW_RELIC_REGION",
        "label": "Kalite · New Relic bölgesi",
        "type": "str",
        "default": "eu",
        "desc": "eu → api.eu.newrelic.com, us → api.newrelic.com. Bu hesap EU'da; yanlış bölge 'not authorized for account region' döner.",
    },
    {
        "key": "CREW_QUALITY_NR_LOOKBACK_DAYS",
        "label": "Kalite · NR geriye bakış (gün)",
        "type": "int",
        "default": 7,
        "min": 1,
        "desc": "New Relic hata sayıları ve error rate bu kadar günden hesaplanır.",
    },
    {
        "key": "CREW_QUALITY_NR_MIN_ERRORS",
        "label": "Kalite · NR minimum hata",
        "type": "int",
        "default": 100,
        "min": 1,
        "desc": "Geriye bakış süresinde bundan az hata üreten gruplar aday olmaz.",
    },
    {
        "key": "CREW_QUALITY_SONAR_PACK_SP",
        "label": "Kalite · Sonar paket SP tavanı",
        "type": "int",
        "default": 3,
        "min": 1,
        "desc": "Aynı repo + kuraldaki Sonar maddeleri en fazla bu SP'lik Task'larda paketlenir.",
    },
    {
        "key": "CREW_QUALITY_SONAR_PACK_FILES",
        "label": "Kalite · Sonar paket dosya tavanı",
        "type": "int",
        "default": 5,
        "min": 1,
        "desc": "Bir Sonar Task'ı en fazla bu kadar dosyaya dokunur (dar plan = güvenilir geliştirici).",
    },
    {
        "key": "CREW_ENV_CONVENTIONS",
        "label": "Kalite · ortam değişkeni kuralı bağlamı",
        "type": "bool",
        "default": True,
        "desc": "Sabit kodlu kimlik bilgisi (Sonar S6437/S2068/secrets) işlerinde mimar, geliştirici ve reviewer bağlamına repodaki mevcut ortam değişkeni adları (.env.example + getenv/$_ENV kullanımları, yalnız adlar) ve 'yeni ad uydurma' kuralı eklenir. PR 45061: yalın akışta mimar yalnız parola satırını gördü ve ORKESTRA_RO_DB_PASSWORD'ü uydurdu; repo DB_ORKESTRA_PROD_PASS kullanıyordu. Birkaç KB, yalnız bu işlerde.",
    },
    {
        "key": "CREW_REPO_DOCS",
        "label": "Repo belgeleri · tasarım, geliştirme ve inceleme bağlamı",
        "type": "bool",
        "default": True,
        "desc": "Hedef reponun kendi Markdown belgeleri teknik tasarım, geliştirme ve pipeline incelemesi adımlarına referans veri olarak girer: kökteki CLAUDE.md / AGENTS.md / copilot talimatları ve planın dokunduğu dizinlerin kural dosyaları önce; README, CONTRIBUTING ve docs/ altından yalnız işle örtüşen ya da kural / test / mimari başlıklı bölümler. Alınmayan belgeler adıyla listelenir. LLM yok, en çok ~12K karakter (context_budget REPO_DOCS). Önceden yalnız insan PR incelemesi reponun kural dosyasını okuyordu; kodu yazan adımlar okumuyordu. Kapatınca adımlar eski bağlamla koşar.",
    },
    {
        "key": "CREW_QUALITY_SONAR_SKIP_LANGS",
        "label": "Kalite · Sonar hariç kural dilleri",
        "type": "str",
        "default": "css",
        "desc": "Kural anahtarı bu dil önekiyle başlayan Sonar bulguları alınmaz (virgülle; 'css' CSS/SCSS/LESS'i kapsar). #239/#240: SCSS işlerinde LLM doğrulaması geçerli '&__x' seçicilerine hata verdi, 35 bin satırlık style.css'te geliştirici dosyayı 5 satıra indirdi — iki iş de push kapısında düştü, $6.2 harcandı. Boş = hiçbiri hariç değil.",
    },
    {
        "key": "CREW_QUALITY_SONAR_PATH_EXCLUDE",
        "label": "Kalite · Sonar hariç yollar",
        "type": "str",
        "default": "app/Themes,public,webroot,vendor,node_modules,*.min.js,*.bundle.js",
        "desc": "Dosya yolu bu önekle başlayan ya da bu glob'a uyan Sonar bulguları alınmaz (virgülle). Tema kopyaları, derlenmiş/üçüncü taraf dosyalar öneri üretmesin. Boş = hiçbiri hariç değil.",
    },
    {
        "key": "CREW_QUALITY_HUMAN_MAX",
        "label": "Kalite · alım başına en çok insan işi",
        "type": "int",
        "default": 5,
        "min": 0,
        "desc": "İnsan işi gerektiren önemli maddeler (secret rotasyonu, altyapı hatası) ayrı listelenir ve SP bütçesinden / Task tavanından DÜŞMEZ; skora göre en çok bu kadarı needs-human Task olarak açılır, kuyruğa alınmaz. (Eskiden bütçenin %30'unu kaplıyordu: 30 SP'lik Sonar alımında 8 Task'ın 7'si insan işiydi.)",
    },
    {
        "key": "CREW_QUALITY_MAX_TASKS",
        "label": "Kalite · alım başına en çok Task",
        "type": "int",
        "default": 8,
        "min": 1,
        "desc": "Her Task bir pipeline işi demek — maliyet tavanı.",
    },
    {
        "key": "CREW_QUALITY_SKIP_READINESS",
        "label": "Kalite · hazırlık kapısı muafiyeti",
        "type": "bool",
        "default": True,
        "desc": "tempo-quality etiketli işler BA hazırlık kapısını (1. aşama) atlar: kanıt üretim logundan gelir, beklenen davranış Task açıklamasında ve Acceptance Criteria alanında sabittir. Kapalıyken ilk canlı alımın 3 işi de 30-43/100 ile needs_info'ya düştü. Mimarın keşif kapısı, review ve build kapıları etkilenmez. Yalnızca kalite alımının açtığı işleri etkiler.",
    },
    # ── Teknik borç (Teknik borç sekmesi) ──
    {
        "key": "CREW_TECHDEBT",
        "label": "Teknik Borç (Teknik borç sekmesi)",
        "type": "bool",
        "default": False,
        "desc": "Teknik borç sekmesinin liste / elle giriş / kuyruk bölümleri ve /api/techdebt uçları. Elle girilen madde sonraki sprintteki tek 'Teknik borç — <sprint>' story'sinin altında tech-debt etiketli Task olarak açılır (kayıt kaynağı Azure); listedeki takımın tech-debt etiketli işleri seçilip pipeline kuyruğuna alınır, needs-human olanlar alınmaz. Sunucuda kimlik doğrulama yok: board'a yazar ve iş başlatır — varsayılan kapalı.",
    },
    {
        "key": "CREW_TECHDEBT_MAX_QUEUE",
        "label": "Teknik borç · istek başı en çok iş",
        "type": "int",
        "default": 5,
        "min": 1,
        "desc": "Teknik borç listesinden tek seferde kuyruğa alınabilecek en çok WI. Her biri bir pipeline işi — maliyet tavanı.",
    },
    {
        "key": "CREW_TECHDEBT_PHP_MODERN",
        "label": "Teknik borç · PHP modernleştirme",
        "type": "bool",
        "default": False,
        "desc": "Teknik borç sekmesindeki 'Modernleştirme (PHP)' kartı ve /api/techdebt/modern uçları. Repo FLODevOps imajındaki hedef PHP sürümüne göre token tabanlı taranır (LLM yok); hedef sürümün sunduğu ama kodun kullanmadığı yapılar (str_contains, match, ?->, promotion, tipli property, enum, DTO, property hooks…) ayrıntı / avantaj / risk / önce-sonra ile listelenir; seçilenler 'Teknik borç — <sprint>' story'si altında Task olur. Mekanik kurallar pipeline kuyruğuna girer, yapısal (mimari) olanlar needs-human açılır. CREW_TECHDEBT de açık olmalı. Board'a yazar ve iş başlatır — varsayılan kapalı.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE",
        "label": "Teknik borç · sürüm yükseltme",
        "type": "bool",
        "default": False,
        "desc": "Modernleştirme kartındaki 'Sürüm yükseltme' görünümü ve /api/techdebt/upgrade uçları: repoyu seçilen hedef dil sürümüne göre tarar (kırılır / davranış değişir / kullanımdan kalkar), sürüm sabitleme yerlerini ve engelleri listeler, seçilen hazırlık işlerini Task olarak açar. CREW_TECHDEBT ve CREW_TECHDEBT_PHP_MODERN de açık olmalı. Board'a yazar ve iş başlatır — varsayılan kapalı.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_AUTO",
        "label": "Yükseltme · otomatik ilerletme",
        "type": "bool",
        "default": False,
        "desc": "TÜM aktif yükseltme izlemelerini (elle başlatılmış eskiler dahil) insan tıklamadan ilerletir. Karttan başlatılan izlemeler bu anahtardan bağımsız otomatiktir (bkz. 'başlatınca uçtan uca otomatik'). Bu anahtar her turda okunur; ancak yoklayıcı yalnız sunucu başlarken CREW_TECHDEBT, CREW_TECHDEBT_PHP_MODERN ve CREW_TECHDEBT_UPGRADE açıksa başlar — o üç anahtardaki değişiklik sunucu yeniden başlatılınca etkin olur.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_AUTO_ON_START",
        "label": "Yükseltme · başlatınca uçtan uca otomatik",
        "type": "bool",
        "default": True,
        "desc": "Açıkken 'Yükseltmeyi başlat' (ve imaj güvenliği 'Gidermeyi başlat'ın açtığı izleme) işi otomatik işaretler ve ilk turu hemen koşar: geçişe engel her durumun işi açılır (otomatikler kuyruğa girer, insan işleri needs-human açılır), yayınlanmamış taban imaj için şablon PR'ı açılır, hazır olan sürüm adımı (test hattı → üretim → kod) atılır; sonrasını yoklayıcı sürdürür. Tavan (MAX_OPEN) bu işlerde uygulanmaz. Kullanıcı kararı 2026-11-26.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_CACHE",
        "label": "Yükseltme · tarama önbelleği",
        "type": "bool",
        "default": True,
        "desc": "Repo yükseltme taraması diskte tutulur: taze sonuç hemen döner, süresi dolan sonuç eskisiyle hemen gösterilip arka planda yenilenir (ısıtıcı açılmamış kayıtları da yeniler). 'Yeniden tara' ve yazan eylemler önbelleği atlar / siler.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_CACHE_H",
        "label": "Yükseltme · önbellek süresi (saat)",
        "type": "int",
        "default": 6,
        "min": 1,
        "desc": "Yükseltme taraması önbelleğinin kaç saat taze sayılacağı. Süre dolunca sonuç kendiliğinden yeniden kurulur.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_BUMP",
        "label": "Yükseltme · sürüm adımı PR açsın",
        "type": "bool",
        "default": True,
        "desc": "Kapalıysa sürüm adımı hiç PR açmaz; yapılacak değişiklikler DevOps isteği olarak yazılır.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_PATCH",
        "label": "Yükseltme · yama sürümü Docker Hub'dan çözülsün",
        "type": "bool",
        "default": False,
        "desc": "Üç parçalı (yama sürümlü) etiketleri ve genel imajları Docker Hub'dan doğrulayıp otomatik yazar; kapalıyken bu satırlar elle düzenlenir.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_IMAGE",
        "label": "Yükseltme · taban imaj şablonu PR'ı açsın",
        "type": "bool",
        "default": False,
        "desc": "Yayınlanmamış taban imaj için base-images reposuna şablon PR'ı açar (imajı üretmez; DevOps yayınlar).",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_NODE",
        "label": "Yükseltme · Node.js sürümü de izlensin",
        "type": "bool",
        "default": False,
        "desc": "Node.js çalışma zamanı sürümünü (Next.js çerçeve sürümünden ayrı) izlenen dillere ekler: saf JS repoları Sürüm yükseltme listesinde görünür, desteği biten Node imajı için 'Gidermeyi başlat' izleme açar. Hedef majördür (ör. 24.0 = Node 24.x); hedef sürümün aracıyla doğrulama yoktur, yalnız katalog ve bağımlılık engelleri.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN",
        "label": "Teknik borç · taban imaj güvenliği",
        "type": "bool",
        "default": False,
        "desc": "Üretim servislerinin dayandığı taban imajları tarar (düzeltmesi yayınlanmış CRITICAL/HIGH açık, geride kalmış yama sürümü, desteği bitmiş sürüm). Yayınlanmış imaj değil, dayandığı resmî imaj taranır; sonuç alt sınırdır. CREW_TECHDEBT de açık olmalı; tarayıcı için Trivy ya da Docker gerekir — varsayılan kapalı. DİKKAT: bu ayar açıkken karttaki 'Gidermeyi başlat' düğmesi, CREW_TECHDEBT_IMAGE_VULN_FIX kapalı olsa bile base-images ve bölge repolarında (anatolia / global / russia) taslak PR açabilir ve yükseltme izleme işi başlatabilir (PR'lar CREW_TECHDEBT_UPGRADE_BUMP'a, izleme CREW_TECHDEBT_UPGRADE'e tabidir). taban-dizin şablonu CREW_TECHDEBT_UPGRADE_IMAGE'i, imaj-yama CREW_TECHDEBT_UPGRADE_PATCH'i gerektirmez.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_SCAN_H",
        "label": "Taban imaj güvenliği · tarama sıklığı (saat)",
        "type": "int",
        "default": 24,
        "min": 1,
        "desc": "İmaj başına tarama sonucunun önbellekte tutulduğu süre; dolunca imaj yeniden taranır.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_TASK",
        "label": "Taban imaj güvenliği · kritik imaj için iş açsın",
        "type": "bool",
        "default": False,
        "desc": "Kritik seviyedeki her imaj için board'a bir needs-human Task açar (açık iş varken ikincisi açılmaz). Board'a yazar — varsayılan kapalı.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_NOTIFY",
        "label": "Taban imaj güvenliği · Telegram bildirimi",
        "type": "bool",
        "default": False,
        "desc": "Kritik imaj için günlük özetin Telegram ayarıyla bir mesaj gönderir; aynı imaj ve aynı işaret kümesi için tekrar göndermez.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_FIX",
        "label": "Taban imaj güvenliği · uyarıyla birlikte gidermeyi başlatsın",
        "type": "bool",
        "default": False,
        "desc": "Uyarı üretildiği turda gidermeyi de başlatır (yama PR'ı, taban dizin şablonu, sürüm yükseltme izlemesi). Başka ekiplerin repolarına taslak PR yazar — varsayılan kapalı. Kapalıyken giderme karttaki düğmeyle elle başlatılır.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_PROMOTE",
        "label": "Taban imaj güvenliği · taşıma ve etiket PR'ları",
        "type": "bool",
        "default": False,
        "desc": "Düzeltme base-images'ın ilk dalında hazırsa sıradaki dala taslak taşıma PR'ı açar (staging → preprod → production; dalın tamamını taşır) ve üretim dalında imaj etiketi yükselince bölge repolarındaki FROM satırlarına taslak etiket PR'ı açar. DevOps repolarına yazar — varsayılan kapalı; CREW_TECHDEBT_UPGRADE_BUMP de açık olmalı. Kapalıyken bu iki eylem hiç planlanmaz.",
    },
    {
        "key": "CREW_TECHDEBT_IMAGE_VULN_MAX_TASKS",
        "label": "Taban imaj güvenliği · tur başına en çok yeni iş",
        "type": "int",
        "default": 3,
        "min": 1,
        "desc": "Bir uyarı turunda açılacak en çok yeni Task sayısı. Sıra: destek bitmiş imajlar, sonra düzeltmeli kritik sayısı, sonra kullanan servis sayısı; açık işi olan imaj sayıya girmez. Kalanlar kartta 'sırada' görünür, sonraki turda açılır.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_POLL_MIN",
        "label": "Yükseltme · izleme sıklığı (dk)",
        "type": "int",
        "default": 30,
        "min": 1,
        "desc": "Aktif yükseltme izlemelerinin kaç dakikada bir kontrol edileceği.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_MAX_OPEN",
        "label": "Yükseltme · repo başına en çok açık iş",
        "type": "int",
        "default": 3,
        "min": 1,
        "desc": "Bir repo için eşzamanlı açık yükseltme işi / PR sayısı tavanı. İkinci kullanımı: taban imaj gidermesinde (CREW_TECHDEBT_IMAGE_VULN) bir çağrıda / yoklayıcı turunda başlatılacak YENİ yükseltme izleme işi sayısı bütçesi; aşan repolar 'sırada' kalır.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_SPRINT",
        "label": "Yükseltme · hedef sprint",
        "type": "str",
        "default": "next",
        "desc": "Otomatik alınan yükseltme işlerinin sprinti: next (varsayılan) = takımın bir sonraki sprinti, current = aktif sprint.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_CI_WAIT_H",
        "label": "Yükseltme · yeni sürümle build bekleme (saat)",
        "type": "int",
        "default": 72,
        "min": 1,
        "desc": "Yeni sürümle ilk build'in gelmesi için beklenen süre; dolunca izleme Task'ına not düşülür.",
    },
    {
        "key": "CREW_TECHDEBT_PATH_EXCLUDE",
        "label": "Teknik borç · taramada hariç yollar",
        "type": "str",
        "default": "vendor,node_modules,app/Themes,tmp,webroot,public,storage,cache,Test,tests",
        "desc": "PHP modernleştirme taramasında atlanan dizinler (virgülle; 'app/Themes' gibi yol öneki ya da 'vendor' gibi dizin adı). Üçüncü taraf kod ve tema kopyaları öneri üretmesin.",
    },
    {
        "key": "CREW_TECHDEBT_SCAN_TTL_H",
        "label": "Teknik borç · tarama önbelleği (saat)",
        "type": "int",
        "default": 24,
        "min": 1,
        "desc": "Tarama sonucu repo HEAD sha'sı + katalog sürümüyle önbelleklenir; bu süre dolunca ya da sha değişince yeniden taranır. Hedef PHP sürümü (FLODevOps Dockerfile) de aynı süreyle saklanır.",
    },
    {
        "key": "CREW_TECHDEBT_FRESHEN",
        "label": "Teknik borç · taramadan önce klonu güncelle",
        "type": "bool",
        "default": True,
        "desc": "Tarama her zaman origin'in varsayılan dalının ucunu okur. Açıkken klon varsayılan dalda ve temizse yerinde ileri sarılır (yalnız fast-forward, en sık 5 dakikada bir) ve yerinde taranır; klon başka daldaysa, izlenen dosyada değişiklik varsa ya da o repoda koşan iş varsa klona dokunulmaz, origin ucunun geçici bir kopyası taranır (kart 'origin/main ucundan tarandı' der). Yalnız origin'e ulaşılamazsa 'sonuçlar eski olabilir' uyarısı çıkar. Kapalıyken çalışma ağacı olduğu gibi taranır. Neden: 2026-11-03'te core işleri, klon 4,5 ay eski bir dalda dururken açıldı; 5 dosya hiç işe girmedi.",
    },
    {
        "key": "CREW_TECHDEBT_RECTOR",
        "label": "Teknik borç · PHP mekanik kurallarını Rector uygulasın",
        "type": "bool",
        "default": True,
        "desc": "Açıkken katalogda Rector sınıfı olan otomatik PHP kuralları (list() → [], ?? , str_contains, match, promotion…) LLM pipeline'ına değil araç düzeltmesine (modern_fix) gider: Rector yalnız o kural × o dosyalarda çalışır, php -l doğrular, PR açılır, LLM yalnız bir kez inceler. Rector kurulu değilse (~/.crew_tools/rector, CREW_RECTOR_BIN yalnız .env'den) kurallar pipeline'a döner. Ölçüm: #249 (64 dosya) pipeline'da $5.40'a 9 dosyada kaldı.",
    },
    {
        "key": "CREW_MODERN_FIX_REVIEW_PROFILE",
        "label": "Araç düzeltmesi · inceleme modeli (profil)",
        "type": "str",
        "default": "reviewer_cli",
        "desc": "Araç düzeltmesi (modern_fix: Rector / Go modernize / ruff) PR'ının tek LLM incelemesinin profili (config/llm_profiles.yaml). Kodu araç yazdığı için varsayılan Sonnet (reviewer_cli); boş = reviewer'ın normal modeli (Opus).",
    },
    {
        "key": "CREW_MODERN_FIX_LLM_LEFTOVERS",
        "label": "Araç düzeltmesi · aracın kaçırdığı yerleri LLM düzeltsin",
        "type": "bool",
        "default": True,
        "desc": "Araçtan (Rector) sonra kapsam dosyaları yeniden taranır; satır-yerel kuralın kalan her yeri ±6 satırlık pencerede LLM'e (CREW_MODERN_FIX_DEV_PROFILE) düzelttirilir, php -l'den geçmeyen dosya geri alınır. Aracı olmayan satır-yerel kurallar (?->, deprecated fonksiyonlar…) tamamen bu yolla düzeltilir. #264: Rector zincirleme atamayı atladı, satır elle düzeltilmek zorunda kaldı.",
    },
    {
        "key": "CREW_MODERN_FIX_KEEP_LAYOUT",
        "label": "Araç düzeltmesi · ilgisiz boş satır değişikliklerini geri al",
        "type": "bool",
        "default": True,
        "desc": "Araç + LLM penceresinden sonra her PHP dosyası main'deki hâliyle karşılaştırılır: dönüşümün dokunmadığı satır aralarında silinen boş satırlar geri konur, eklenenler kaldırılır, yalnız satır sonu boşluğu değişen satır eski hâline döner (girintiye dokunulmaz). Sonuç php -l'den geçmezse dosya olduğu gibi kalır. #305 / PR #48283: pencere yanıtları imza satırlarının yanındaki boş satırları sildi, inceleme 7 dosyada bunu major saydı ve iş insana düştü.",
    },
    {
        "key": "CREW_MODERN_FIX_DEV_PROFILE",
        "label": "Araç düzeltmesi · pencere düzeltme modeli (profil)",
        "type": "str",
        "default": "developer_cli",
        "desc": "Kalan yer ve inceleme maddesi pencere düzeltmesinin profili (config/llm_profiles.yaml). Varsayılan developer_cli = Sonnet; boş = geliştiricinin normal modeli.",
    },
    {
        "key": "CREW_MODERN_FIX_REVIEW_ROUNDS",
        "label": "Araç düzeltmesi · inceleme düzeltme turu",
        "type": "int",
        "default": 1,
        "min": 0,
        "desc": "İnceleme bloklayan (blocker/major) madde bulursa maddenin satırı çevresinde LLM penceresiyle düzeltme + yeniden inceleme turu sayısı. Turlar bitince madde kalırsa iş needs_human olur (PR açık, WI Code Review'a GEÇMEZ).",
    },
    {
        "key": "CREW_MODERN_FIX_DROP_RISKY",
        "label": "Araç düzeltmesi · riskli dosyayı PR'dan çıkar",
        "type": "bool",
        "default": True,
        "desc": "Blok/sınıf düzeyindeki kuralda (constructor promotion, switch→match) inceleme bir dosyada davranış riski bulursa o dosya elle düzeltilmez, PR'dan çıkarılır (main hâline döner), kalan dosyalar yeniden incelenir; PR'a ve WI'a gerekçesiyle not düşülür. #269: kısmi promotion SOAP istek sınıflarında property sırasını değiştirdi.",
    },
    {
        "key": "CREW_MODERN_FIX_BUILD_GATE",
        "label": "Araç düzeltmesi · PR build kapısı",
        "type": "bool",
        "default": True,
        "desc": "İnceleme onayladıktan sonra PR'ın CI build'i (testler) beklenir; kırmızıysa hata yığınında adı geçen değişen dosyalar PR'dan çıkarılıp build yeniden beklenir, suçlu bulunamazsa iş needs_human olur. Yeşil olmadan WI Code Review'a geçmez. #45729: testler kırmızıyken Code Review'a geçmişti.",
    },
    {
        "key": "CREW_MODERN_FIX_BUILD_WAIT_MIN",
        "label": "Araç düzeltmesi · build bekleme süresi (dk)",
        "type": "int",
        "default": 30,
        "min": 1,
        "desc": "PR build'inin bitmesi için en fazla beklenen süre (her tur için). Süre dolarsa iş needs_human olur.",
    },
    {
        "key": "CREW_QUALITY_NR_INFER",
        "label": "Kalite · New Relic uygulamasının reposunu hatalarından bul",
        "type": "bool",
        "default": True,
        "desc": "FLODevOps build dosyalarında tanımı olmayan NR uygulaması (ör. checkout-be.<marka>) için repo, hatalarının işlem adlarından (Api/V1/Basket::retrieveCardLoyalty → *Api/V1/Basket.php içinde function retrieveCardLoyalty) ve mesajlardaki dosya yollarından yerel klonlarda aranır. En az 2 kanıt ve ikinci adayın 2 katı gerekir; belirsizse eşlenmez. Sonuç 24 saat önbelleklenir.",
    },
    {
        "key": "CREW_TECHDEBT_MODERN_MAX_TAKE",
        "label": "Teknik borç · modernleştirmede istek başı en çok iş",
        "type": "int",
        "default": 8,
        "min": 1,
        "desc": "'İş olarak aç' tek seferde en çok bu kadar grup açar (mekanik olanların her biri bir pipeline işi — maliyet tavanı).",
    },
    {
        "key": "CREW_QUALITY_TARGET_SPRINT",
        "label": "Kalite · hedef sprint",
        "type": "str",
        "default": "next",
        "desc": "Kalite alımının story + Task'ları hangi sprintte açılır: next (varsayılan) = takımın bir sonraki sprinti, aktif sprinte dokunulmaz; isteyen işi elle aktif sprinte çeker. current = aktif sprint. story_id verilirse o story'nin sprinti kullanılır.",
    },
    {
        "key": "CREW_QUALITY_LEAN_FLOW",
        "label": "Kalite · yalın akış",
        "type": "bool",
        "default": True,
        "desc": "tempo-quality etiketli işlerde repo keşfi (repo Task açıklamasında yazılı), test planlama ve UAT atlanır. Ölçüm (#228, #230): bu üç adım iş başına ~$2.1 (toplamın %40'ı) — tek satırlık null/isset düzeltmesinde test planı ve UAT raporu karar üretmiyor; PR'daki birim testi + yeşil build + review kapısı kalıyor. Normal pipeline işleri etkilenmez.",
    },
    {
        "key": "CREW_DEVOPS_REQUESTS",
        "label": "DevOps altyapı isteği",
        "type": "bool",
        "default": True,
        "desc": "Kod değişikliği tek başına yetmeyen işlerde DevOps takımına ayrı Task: (1) pipeline PR'ı repoda daha önce okunmayan bir ortam değişkeni ekliyorsa (getenv/os.Getenv/env()/process.env, sabite konmuş adlar dahil) — değişken adları, okunduğu satır, FLODevOps production servisleri, externalSecrets adı ve imajlarla; (2) teknik borçta kural bir PHP eklentisi gerektiriyor ve repoda kullanıldığına dair kanıt yoksa. Task DevOps alanında aktif sprintte açılır, kaynak işe Predecessor olarak bağlanır, akışı durdurmaz; PR ve WI'ye 'DevOps #N tamamlanmadan birleştirilmemeli' notu düşülür. Aynı istek iki kez açılmaz. Kullanıcı kararı (2026-10-30); takımın elle açtığı 'ENV tanımlamaları' (#77061) aynı ihtiyacı karşılıyordu.",
    },
    {
        "key": "CREW_DEVOPS_TEAM",
        "label": "DevOps takımı",
        "type": "str",
        "default": "DevOps",
        "desc": "DevOps isteklerinin açılacağı Azure takımı (alan + aktif sprint bu takımdan okunur).",
    },
    {
        "key": "CREW_PRE_PR_VERIFY",
        "label": "PR öncesi derleme/lint doğrulaması",
        "type": "bool",
        "default": True,
        "desc": "Implement bitince, PR açılmadan önce branch'in son hâli yerel klona bindirilip reponun dilinin doğrulayıcısı çalışır: Go `go build ./...` + değişen paketlerde `go vet`, PHP `php -l`, Python `compile()` (süreç içi), JS `node --check`, TS (yerel tsc varsa) `tsc --noEmit`, JSON/YAML ayrıştırma. Hata varsa tek hedefli developer çağrısı (dosyalar yerinde düzenlenir, tek commit), sonra bir kez daha doğrulama; yine geçmezse PR açılır, CI gösterir. Ölçüm (#248): eksik Go import'u `go build` ile 3 saniyede yakalanırdı; CI'a gitti ve build-fix turları $4.4 tuttu. LLM'siz, yerel araçla; araç yoksa o dil atlanır.",
    },
    {
        "key": "CREW_QUALITY_DIRECT_FLOW",
        "label": "Kalite · doğrudan akış",
        "type": "bool",
        "default": True,
        "desc": "tempo-quality işlerinde Task dosyayı ve satırı zaten söylüyor: BA analizi LLM'siz Task'tan üretilir, mimar repo keşfi (Faz A) ve araçlı amend yapılmaz — kanıttaki dosyaların ilgili satırları ve veri/yapılandırma dosyalarını okuyan kod Python'da toplanıp tek tool'suz plan çağrısına verilir; zarf S (bütçe $5, 1 review düzeltme turu). Ölçüm (#244, $6.68): BA + keşif + amend $1.54, keşfin tek yararlı bulgusu bir grep'ti; 3 tur hakkı boş döngüyü $3.19'a taşıdı. Normal pipeline işleri etkilenmez.",
    },
    {
        "key": "CREW_QUALITY_LEAN_MODELS",
        "label": "Kalite · ucuz modeller",
        "type": "bool",
        "default": True,
        "desc": "tempo-quality etiketli işlerde mimar Opus yerine Sonnet, tamamlanma raporu Haiku ile koşar (yalnız o iş için; dashboard model ayarları değişmez). Reviewer ve geliştirici Opus'ta kalır — tek kalite kapısı review. Ölçüm (#228, #230): mimar planı iş başına ~$1.5 Opus; yeri zaten Sonnet'li keşif buluyor.",
    },
    {
        "key": "CREW_QUALITY_REOPEN_GRACE_DAYS",
        "label": "Kalite · yeniden açma bekleme (gün)",
        "type": "int",
        "default": 3,
        "min": 0,
        "desc": "Done olmuş kalite işinin hatası kapanıştan bu kadar gün sonra hâlâ görülüyorsa yeni Task açılır. Canceled işler hiç yeniden açılmaz.",
    },
    # ── Scrum islevleri — Faz 4: sprint planlama + gunluk ozet ──
    {
        "key": "CREW_SPRINT_PLANNING",
        "label": "Sprint Planlama (dashboard 🗓️)",
        "type": "bool",
        "default": True,
        "desc": "Board'daki 🗓️ Planla butonu ve /api/sprint-plan: seçili sprintin WI'larından pipeline aday listesi — durumu Proposed (Backlog/To Do) olan, tipi pipeline'ın işlediği (Task/Bug/User Story/PBI), açık ya da tamamlanmış işi olmayan WI'lar; öncelik ↑ ve SP ↑ sırası; kapasite (kullanıcı ya da takımın son 3 sprint velocity'si) kadar ön-işaretli; retrospektif ortalamalarıyla tahmini $ ve dk. 'Kuyruğa al' insan onayıyla seçilenleri toplu kuyruğa ekler (açık işi olan atlanır). Plan salt okunur; kuyruk yazımı yalnızca butonla.",
    },
    {
        "key": "CREW_DAILY_ENABLED",
        "label": "Günlük Özet Zamanlayıcısı",
        "type": "bool",
        "default": False,
        "desc": "Açıkken sunucu her gün CREW_DAILY_TIME (env, varsayılan 09:00) saatinde günlük özeti (son 24 saat: biten/koşan/kuyruk/insan bekleyen işler, maliyet) üretir, CREW_DAILY_DIR'e (varsayılan /tmp/crew_daily) yazar ve CREW_DAILY_TELEGRAM_TOKEN + CREW_DAILY_TELEGRAM_CHAT_ID (env) tanımlıysa Telegram'a gönderir. Kapalıyken de dashboard ☀️ butonu ve /api/daily anlık özet verir. Dışa gönderim yaptığı için varsayılan kapalı.",
    },
    # ── Scrum islevleri — Faz 5: is tipine gore akis + Product Owner ──
    {
        "key": "CREW_TYPE_FLOW",
        "label": "İş Tipine Göre Akış (Bug / Story / Spike)",
        "type": "bool",
        "default": True,
        "desc": "WI tipi + etiket + başlıktan akış türü belirlenir ve adım context'ine tip kılavuzu eklenir. Bug: reproduce-first, plan regresyon testi içermeli, minimal fix, reviewer testsiz düzeltmeyi reddeder, DoD'da test zorunlu. User Story: her değişiklik bir AC'ye izlenir, dikey dilim. Spike (YALNIZCA açık işaret: tip Spike/Research, etiket spike|poc|research|araştırma, ya da başlık '[Spike] …'): kod üretilmez — mimar bir kez keşif yapar, Türkçe araştırma raporu WI'a yazılır, kod/PR adımları 'atlandı', iş completed. Task: değişiklik yok. Kapalıyken herkes aynı akışı koşar (eski davranış).",
    },
    {
        "key": "CREW_PO_ASSESSMENT",
        "label": "Product Owner Değerlendirmesi",
        "type": "bool",
        "default": False,
        "desc": "İş analizi bitip hazırlık kapısı geçildikten sonra PO ajanı TEK LLM çağrısıyla iş değeri (1-10), aciliyet (1-10), öncelik (P1-P4), GO/HOLD ve kapsam kararlarını (Türkçe) üretir. Çıktı WI yorumuna ve kickoff/teknik tasarım context'ine girer. Danışma niteliğinde — HOLD pipeline'ı durdurmaz (loglanır). Ek LLM maliyeti (~$0.1-0.3) olduğu için varsayılan kapalı; spike işlerde çalışmaz.",
    },
    # ── PR inceleme katkisi (insan PR'lari) ──
    {
        "key": "CREW_PR_REVIEW",
        "label": "PR İnceleme Katkısı (🔍 İncele)",
        "type": "bool",
        "default": True,
        "desc": "Board'da başlanmış işlerin (In Progress / Code Review / QA…) kartındaki 🔍 İncele butonu ve POST /api/pr-review: WI'a bağlı aktif PR bulunur, değişen dosyalar context'e alınır, code_reviewer TEK çağrıyla inceler; karar + madde tablosu PR'a genel yorum, blocker/major maddeler dosya/satır yorumu, özet WI yorumu olarak yazılır. Kod değiştirmez, push etmez, oy vermez, WI durumuna dokunmaz — danışma. Pipeline sahiplik kuralı (başlanmış WI'a dokunma) korunur; katkı yalnızca review sürecine. İnsan butona basınca çalışır, otomatik tetiklenmez; iş listesinde 🔍 rozetiyle görünür, maliyeti llm_calls'a yazılır.",
    },
    {
        "key": "CREW_PR_REVIEW_DISCUSSION",
        "label": "PR İnceleme · önceki tartışmayı gör",
        "type": "bool",
        "default": True,
        "desc": "İnceleyici PR'daki mevcut thread'leri (insan yorumları, çözülmüş kararlar, önceki Tempo bulgularına verilen yanıtlar) ve WI yorumlarını görür; tartışılıp karara bağlanmış konuyu yeniden açmaz. #45843: sözlü güncellenen gereksinim yalnız PR thread'indeydi, iki major yorum tekrar açıldı.",
    },
    {
        "key": "CREW_PR_REVIEW_FULL_SCOPE",
        "label": "PR İnceleme · tüm dosyalar",
        "type": "bool",
        "default": True,
        "desc": "İnceleyici değişen dosyaların HEPSİNİ görür (önce kaynak kod, sonra testler, en son doküman; toplam bütçe CREW_CTX_PR_FILES). Yeni dosyalar baştan kırpılmaz. Sığmayan dosya adıyla 'incelenmedi' diye yazılır. Kapalıysa eski davranış: Azure sırasıyla ilk 12 dosya. #45776: 34 dosyanın 22'si hiç girmedi, hata o dosyalardaydı.",
    },
    {
        "key": "CREW_PR_REVIEW_REPO_RULES",
        "label": "PR İnceleme · repo kuralları",
        "type": "bool",
        "default": True,
        "desc": "Hedef reponun kendi CLAUDE.md / AGENTS.md dosyası (hedef daldaki güncel hâli, ilgili bölümler) inceleyiciye girer. #46052: üç bulgu doğrudan channel reposunun kurallarından çıkıyordu.",
    },
    {
        "key": "CREW_PR_REVIEW_BASE_CONTRACTS",
        "label": "PR İnceleme · ana dal sözleşmeleri",
        "type": "bool",
        "default": True,
        "desc": "PR'ın extends/implements ettiği ama değiştirmediği sınıflar hedef daldaki güncel hâliyle inceleyiciye girer; PR açıldıktan sonra değişmişlerse fark gösterilir (şimdilik PHP). #46052: stage sözleşmesi main'de değişmişti, PR eski sözleşmeyle yazıldı, Azure 'çakışma yok' dedi.",
    },
    {
        "key": "CREW_PR_REVIEW_TRACKED",
        "label": "PR İnceleme · bulgu takibi",
        "type": "bool",
        "default": True,
        "desc": "Her bulgu parmak izi taşır (tempo-finding). Yeniden incelemede aynı bulgu tekrar yazılmaz, düzelen bulgunun thread'i 'çözüldü' diye kapanır, geri gelen yeniden açılır; tek özet thread'i yerinde güncellenir ve son incelenen commit'i tutar. Kapalıysa eski davranış (her koşuda yeni özet + satır yorumları).",
    },
    {
        "key": "CREW_PR_REVIEW_INCREMENTAL",
        "label": "PR İnceleme · artımlı",
        "type": "bool",
        "default": True,
        "desc": "PR daha önce incelendiyse yalnız son incelenen commit'ten beri değişen dosyalar bağlama girer (daha ucuz, daha az gürültü). Bulgu takibi açık olmalı.",
    },
    {
        "key": "CREW_PR_REVIEW_AUTO_RERUN",
        "label": "PR İnceleme · push'ta yeniden incele",
        "type": "bool",
        "default": True,
        "desc": "Tempo'nun daha önce yorum yazdığı açık PR'a yeni push gelince, push'lar durulduktan sonra (bekleme süresi) artımlı inceleme kendiliğinden koşar. PR başına günlük sınır ve tek seferde tek inceleme maliyeti sınırlar.",
    },
    {
        "key": "CREW_PR_REVIEW_POLL_MIN",
        "label": "PR İnceleme · yoklama aralığı (dk)",
        "type": "int",
        "default": 5,
        "min": 1,
        "desc": "Yeni push için PR'lara kaç dakikada bir bakılır.",
    },
    {
        "key": "CREW_PR_REVIEW_AUTO_DEBOUNCE_MIN",
        "label": "PR İnceleme · push bekleme (dk)",
        "type": "int",
        "default": 15,
        "min": 0,
        "desc": "Son push'tan bu kadar dakika geçmeden yeniden inceleme başlamaz (#46052'de 3,5 saatte 11 push vardı).",
    },
    {
        "key": "CREW_PR_REVIEW_AUTO_MAX_PER_DAY",
        "label": "PR İnceleme · PR başına günlük sınır",
        "type": "int",
        "default": 4,
        "min": 1,
        "desc": "Bir PR son 24 saatte en çok bu kadar incelenir (elle ve otomatik toplam).",
    },
    {
        "key": "CREW_PR_REVIEW_REPO_TOOLS",
        "label": "PR İnceleme · repo araçları",
        "type": "bool",
        "default": True,
        "desc": "PR'ın birleşmiş hâli (hedef dal + PR, refs/pull/N/merge) geçici bir worktree'ye çıkarılır; inceleyici salt-okunur Read/Grep/Glob ile çağıranlara, üst sınıflara, testlere bakabilir. Sonuç boş dönerse araçsız bir kez daha koşar.",
    },
    {
        "key": "CREW_PR_REVIEW_TOOLS_MAX_USD",
        "label": "PR İnceleme · araçlı çağrı $ sınırı",
        "type": "float",
        "default": 3.0,
        "min": 0.0,
        "desc": "Repo araçlı inceleme çağrısının $ sınırı (CREW_CLI_CALL_MAX_USD yerine; 0 = sınırsız). Sınıra takılan çağrı boş döner ve araçsız yeniden koşulur — 1.5'lik genel sınır büyük bağlamlı incelemeyi boşa harcatırdı.",
    },
    {
        "key": "CREW_PR_REVIEW_QUESTIONS",
        "label": "PR İnceleme · yorum = soru",
        "type": "bool",
        "default": True,
        "desc": "Yalnız iş kaleminin yorumuna dayanan bulgu (basis=interpretation) bloklamaz; özette 'Yazara sorular' altında soru olarak durur. #45776: statü enum'u major açıldı, yazar reddetti.",
    },
    {
        "key": "CREW_PR_REVIEW_OTHER_BOT",
        "label": "PR İnceleme · öteki aracı değerlendir",
        "type": "bool",
        "default": True,
        "desc": "PR'da başka bir otomatik inceleme aracı varsa her bulgusu değerlendirilir: hatalı, güncelliğini yitirmiş, yanlışlıkla kapatılmış, kendi önerisiyle çelişen ve kısmen doğru olanlar özette ve o bulgunun thread'inde yazılır; kaçırdıkları ayrıca listelenir; doğru bulguları tekrar yazılmaz.",
    },
    {
        "key": "CREW_PR_REVIEW_BUILD",
        "label": "PR İnceleme · build sonucu",
        "type": "bool",
        "default": True,
        "desc": "PR'ın CI build sonucu (kırmızıysa hata özeti) inceleyiciye girer; PR'ın neden olduğu kırmızı build blocker sayılır. Build PR'ın eski bir hâline aitse belirtilir. #46052: build kırmızıydı, inceleme bundan söz etmedi.",
    },
    {
        "key": "CREW_TECHDEBT_UPGRADE_DEPS",
        "label": "Sürüm yükseltme · bağımlılıkları otomatik yükselt",
        "type": "bool",
        "default": True,
        "desc": "Geçişi engelleyen bir composer bağımlılığının şimdiki VE hedef PHP sürümünü birlikte destekleyen, aynı ana sürümde bir sürümü yayınlanmışsa kart 'Bağımlılık PR'ını aç' düğmesi gösterir; otomatik izlenen yükseltmede PR kendiliğinden açılır. Tek taslak PR, yalnız composer.lock değişir; composer geçici bir dizinde üretim sürümünün PHP'siyle, eklenti ve betikler kapalı, özel depolara erişmeden koşar. Ana sürüm değişiyorsa, uyumlu sürüm yoksa ya da composer.json kısıtı izin vermiyorsa otomatik yapılmaz. Asıl doğrulama PR build'idir.",
    },
    {
        "key": "CREW_PR_REVIEW_APPROVE_NOTE",
        "label": "PR İnceleme · onay notu",
        "type": "bool",
        "default": True,
        "desc": "İnceleme bloklayan bulgu olmadan onayla biterse PR'a tek bir özet yorumu yazılır: yapılan kontroller (kapsam, iş kalemi uyumu, build, ekip kuralları, ana dal sözleşmeleri), kabul kriteri dökümü ve değerlendirme. Thread kapalı açılır (işlem gerektirmez); iş kalemine yazılmaz. Kapalıyken onaylanan PR'a hiçbir şey yazılmaz. İş #295: inceleme onayladı, PR'da iz kalmadı — 'bir şey yapılmadı gibi' göründü.",
    },
    {
        "key": "CREW_PR_REVIEW_NOTE_MINORS",
        "label": "PR İnceleme · bloklamayan notlar özette",
        "type": "bool",
        "default": True,
        "desc": "Bloklamayan (minor) maddeler özet yorumunun sonunda 'Bloklamayan notlar' başlığıyla yer, açıklama ve öneriyle listelenir. Ayrı thread açtırmaz, özeti 'çözülecek' yapmaz, tek başına özet yazdırmaz. Kapalıyken minor maddeler yalnız iş kaydında kalır. Neden: değerlendirme metni 'kalan maddelerin hepsi minor' diye bunlara atıf yapıyor ama yerini ve nasıl yapılacağını söylemiyordu.",
    },
    # ── Scrum islevleri — Faz 6: backlog refinement ──
    {
        "key": "CREW_BACKLOG_REFINEMENT",
        "label": "Backlog Refinement (dashboard sekmesi)",
        "type": "bool",
        "default": True,
        "desc": "Refinement sekmesi ve GET /api/refinement: takımın backlog'undaki (Proposed durum: Backlog/To Do/New) User Story/Bug/Task işleri pipeline'a GİRMEDEN, LLM'siz Definition of Ready kontrolünden geçer — açıklama var/yeterli mi, kabul kriteri (Bug'da repro adımı) var mı, SP ve öncelik girilmiş mi, Task/Bug'ın ebeveyni var mı, SP>8 (bölünmeli), başlık kısa mı, iş bayat mı. Her eksik ceza; skor 0-100; eşik CREW_REFINEMENT_MIN_SCORE. SP yoksa yapısal öneri (AC sayısından). Kapsam: seçili sprint ya da tüm backlog. Salt okunur; yazma ve LLM ayrı knob'larla.",
    },
    {
        "key": "CREW_REFINEMENT_MIN_SCORE",
        "label": "Refinement Hazır Eşiği (0-100)",
        "type": "int",
        "default": 70,
        "min": 0,
        "desc": "Bu skorun altındaki iş 'eksik' sayılır. Cezalar: açıklama yok −30 / kısa −15, AC (veya Bug'da repro) yok −25, SP yok −10, SP>8 −10, ebeveyn yok −10, öncelik yok −5, başlık kısa −5, bayat −5.",
    },
    {
        "key": "CREW_REFINEMENT_STALE_DAYS",
        "label": "Refinement Bayatlama Süresi (gün)",
        "type": "int",
        "default": 30,
        "min": 0,
        "desc": "Oluşturulduktan sonra bu kadar gün geçmiş ve hâlâ Proposed durumda olan iş 'bayat' işaretlenir (−5). 0 = kapalı.",
    },
    {
        "key": "CREW_REFINEMENT_WRITE",
        "label": "Refinement Yazma Eylemleri",
        "type": "bool",
        "default": False,
        "desc": "Refinement sekmesindeki satır başına butonlar WI'a YAZAR: eksikleri Türkçe yorum olarak yaz ('*Tempo — Backlog Refinement*' imzası), boşsa önerilen SP'yi yaz (insan tahmini asla ezilmez; Custom.StoryPoints → StoryPoints → Effort), 'needs-refinement' etiketi ekle/kaldır. Her eylem insan tıklamasıyla, tek WI için; otomatik/toplu yazma yok. Durum değişmez, kuyruğa alınmaz.",
    },
    {
        "key": "CREW_REFINEMENT_LLM",
        "label": "Refinement Soru Üretimi (İş Analisti, LLM)",
        "type": "bool",
        "default": False,
        "desc": "Satır başına 'Soru üret': İş Analisti ajanı (tool'suz, tek çağrı, ~$0.1) netleştirme soruları + taslak kabul kriterleri üretir; sonuç sekmede gösterilir, CREW_REFINEMENT_WRITE açıksa WI yorumu olarak da yazılır. Maliyet job_kind='refinement' işine yazılır (retro/plan/günlük sorguları bu işleri saymaz). Toplu üretim yok.",
    },
    # ── Yaslandirma (aging): "is kac gundur bu durumda?" ──
    {
        "key": "CREW_AGING",
        "label": "Yaşlandırma Göstergesi (takılan işler)",
        "type": "bool",
        "default": True,
        "desc": "Board kartlarında, Genel bakış 'Takılan işler' kartında ve Refinement tablosunda işin ŞU ANKİ durumda kaç gündür beklediğini gösterir (Microsoft.VSTS.Common.StateChangeDate; yoksa ChangedDate → CreatedDate). Eşiği aşan kart sarı/kırmızı kenar + gün rozeti alır, kolon başlığında sayaç çıkar, kolon içinde en takılanlar üste sıralanır. Tamamlanmış işler (Done/Closed/Resolved/Ready for Production/Removed/Canceled) hiç yaşlanmaz. Salt görsel — WI'a yazmaz, iş kuyruğa almaz, LLM çağırmaz.",
    },
    {
        "key": "CREW_AGING_BACKLOG_WARN_DAYS",
        "label": "Yaşlandırma · Backlog uyarı (gün)",
        "type": "int",
        "default": 14,
        "min": 1,
        "desc": "New / Backlog / Proposed durumundaki iş bu kadar gün kıpırdamazsa sarı işaretlenir.",
    },
    {
        "key": "CREW_AGING_BACKLOG_CRIT_DAYS",
        "label": "Yaşlandırma · Backlog kritik (gün)",
        "type": "int",
        "default": 45,
        "min": 1,
        "desc": "Backlog'da bu kadar bekleyen iş kırmızı işaretlenir; Refinement skorunda 'bayat' (−5) yerine 'çok bayat' (−15) cezası uygulanır.",
    },
    {
        "key": "CREW_AGING_TODO_WARN_DAYS",
        "label": "Yaşlandırma · Yapılacak uyarı (gün)",
        "type": "int",
        "default": 3,
        "min": 1,
        "desc": "To Do / Committed / Ready durumundaki iş için sarı eşik. Tanınmayan özel durumlar da bu kovada izlenir.",
    },
    {
        "key": "CREW_AGING_TODO_CRIT_DAYS",
        "label": "Yaşlandırma · Yapılacak kritik (gün)",
        "type": "int",
        "default": 7,
        "min": 1,
        "desc": "To Do / Committed / Ready durumundaki iş için kırmızı eşik.",
    },
    {
        "key": "CREW_AGING_PROGRESS_WARN_DAYS",
        "label": "Yaşlandırma · Devam eden uyarı (gün)",
        "type": "int",
        "default": 2,
        "min": 1,
        "desc": "In Progress / Active / Code Review / QA / Testing / UAT / Preprod Check durumundaki iş için sarı eşik. Resolved ve Ready for Production tamamlanmış sayılır, yaşlanmaz.",
    },
    {
        "key": "CREW_AGING_PROGRESS_CRIT_DAYS",
        "label": "Yaşlandırma · Devam eden kritik (gün)",
        "type": "int",
        "default": 4,
        "min": 1,
        "desc": "In Progress / Code Review / QA / UAT durumundaki iş için kırmızı eşik — sprint içinde takılan işin en hızlı görünmesi gereken kova.",
    },
    {
        "key": "CREW_AGING_BLOCKED_WARN_DAYS",
        "label": "Yaşlandırma · Engelli uyarı (gün)",
        "type": "int",
        "default": 1,
        "min": 1,
        "desc": "Blocked / On Hold / Waiting durumundaki iş için sarı eşik.",
    },
    {
        "key": "CREW_AGING_BLOCKED_CRIT_DAYS",
        "label": "Yaşlandırma · Engelli kritik (gün)",
        "type": "int",
        "default": 3,
        "min": 1,
        "desc": "Blocked / On Hold / Waiting durumundaki iş için kırmızı eşik.",
    },
    {
        "key": "CREW_REFINEMENT_SPRINT_TYPES",
        "label": "Refinement Sprint Kapsamı (iş tipleri)",
        "type": "str",
        "default": "Task,Bug,Improvement",
        "desc": "Refinement sekmesi 'Seçili sprint' kapsamındayken HANGİ iş tipleri kontrol edilir (virgülle ayrık). Varsayılan ebeveyn tipleri (User Story / Product Backlog Item) eler: sprintte refine edilen şey çocuk işlerdir ve board'un kendi sorgusu da 'WorkItemType <> User Story' diyor — ikisi aynı kapsamı gösterir. Ebeveyn story'ler 'Tüm backlog' kapsamında kontrol edilmeye devam eder (orada tip filtresi yoktur). Boş bırakılırsa varsayılana döner.",
    },
    # ── CrewAI Agent Skills ──
    {
        "key": "CREW_AGENT_SKILLS",
        "label": "Ajan Becerileri (CrewAI Skills)",
        "type": "bool",
        "default": True,
        "desc": "CrewAI'ın native Agent Skills desteğini kullan: `src/agile_sdlc_crew/skills/<ad>/SKILL.md` dizinleri ajanlara `skills=[...]` ile bağlanır. Rol başına bir skill (SM, BA, mimar, geliştirici, inceleyici, QA, UAT, PO) artı mimar+geliştirici+inceleyicinin paylaştığı `engineering-standards` (dilin güncel kullanımı, SOLID, güvenlik, SonarQube Clean-as-You-Code). Repoya uyan dil referansı tasarım, geliştirme ve inceleme bağlamına otomatik eklenir — hatayı incelemede değil yazarken yakalamak için. `knowledge/` mekanizmasının yerini ALMAZ, onunla birlikte çalışır. Kapatılırsa ajanlar skill'siz, eski davranışla koşar.",
    },
    {
        "key": "CREW_FRESHEN_ALL_REPOS",
        "label": "Tüm Klonları Tazele (paralel fetch)",
        "type": "bool",
        "default": False,
        "desc": "initialize'da TÜM klonların origin/main'ini paralel fetch et. Ölçülen sorun: 66 klonun ~20'si (%30) remote'un gerisindeydi; özellikle `core` 42 gün geride — yani grep kanıtı, repo özetleri, vector store ve mimarın --add-dir keşfi eksik kod görüyordu. Son eklenen bir mekanizma klonlarda hiç görünmediği için mimar 'yok, yazmam lazım' deyip paralel uygulama üretiyor (WI 69381). Maliyeti süre: seri 1-8 dakika, 12 işçili paralel havuzla ~10-40s.",
    },
    {
        "key": "CREW_ISSUE_GATE",
        "label": "İtiraz Kapısı (Katman 0)",
        "type": "bool",
        "default": False,
        "desc": "Reviewer itirazlarını LLM'siz deterministik kurala göre bloklayıcı/düşürülen olarak ayır. Bir itiraz ancak blocker/major VE (geçerli requirement_ids VEYA doğrulanmış repo emsali) ise bloklar; kanıtı (evidence file/line/quote) doğrulanamayan itiraz düşer. Düşürülenler kaybolmaz — PR yorumu olur ama job'ı öldürmez. Reviewer'ın verdiği veri olarak ele alınır, hüküm olarak değil: job #179'un iki yanlış blokörü (uydurma convention, ürün kararı) bu filtreden geçemezdi.",
    },
    {
        "key": "CREW_PLAN_PATH_GATE",
        "label": "Plan Yol/Entegrasyon Gate",
        "type": "bool",
        "default": False,
        "desc": "Teknik tasarım sonrası plandaki dosya yollarını GERÇEK repo klonuyla karşılaştır (LLM çağrısı yok): (a) yeni dosyanın üst dizini repoda yoksa uydurma yol, (b) plan hiçbir mevcut kaynak dosyasını değiştirmiyorsa entegrasyon/çağrı noktası yok. Sorun varsa architect'i somut geri bildirimle bir kez yeniden çalıştırır. Uydurma yollu ve çağrılmayan-kod planlarının implement'e ulaşıp review'da kalıcı RED almasını engeller.",
    },
    {
        "key": "CREW_REVIEW_RETRY_REPLAN",
        "label": "Review Retry Yapısal Re-plan",
        "type": "bool",
        "default": False,
        "desc": "Review retry'da maddeyi sadece anchor'landığı dosyaya göre değil, required_fix metninde geçen dosyalara ve planın yapısal geçerliliğine göre de sınıflandır. Başka bir dosyaya dokunmayı gerektiren maddeler (ör. 'çağrı noktası ekle') architect re-plan'ına gider ve re-plan'ın eklediği dosyalar implement listesine alınır. Aksi halde bu maddeler tek-dosya düzenlemesiyle asla kapanmaz ve retry döngüsü yakınsamaz.",
    },
    {
        "key": "CREW_PR_BUILD_GATE",
        "label": "PR Build/Test Gate",
        "type": "bool",
        "default": False,
        "desc": "PR olusunca Azure DevOps'un PR-test pipeline'ini (refs/pull/{id}/merge) poll et; testler patlarsa developer fix dongusune gir, build yesil olana kadar gate yap. Repoda PR-test pipeline'i yoksa atlanir. UYARI: build suresi kadar bekler.",
    },
    {
        "key": "CREW_REQUIRE_TESTS",
        "label": "Test Yazma Zorunlulugu",
        "type": "bool",
        "default": False,
        "desc": "Repoda test altyapisi varsa (PR-test pipeline veya phpunit.xml/*Test/tests/ dizini), developer degisen davranis icin test ekler/gunceller; reviewer test eksikse CHANGES_REQUIRED verir.",
    },
    {
        "key": "CREW_PR_BUILD_MAX_RETRIES",
        "label": "PR Build Fix Max Retry",
        "type": "int",
        "default": 2,
        "min": 0,
        "desc": "PR build (test) basarisiz olunca kac kez otomatik duzeltme+yeniden-build dongusu calisir.",
    },
    {
        "key": "CREW_BUILD_FIX_MAX_FILES",
        "label": "Build Fix Max Dosya",
        "type": "int",
        "default": 6,
        "min": 1,
        "desc": "Build-fix dongusunde tek turda en fazla kac dosya duzeltilir. Job #183'te sinir yoktu ve 11 dosyaya cikti (cogu degisiklikle ilgisiz, zaten kirmizi testler) — 21 cagri / $11.66 harcandi, 4 cagri >%50-kucultme kapisinda copa gitti. Kirpilan dosyalar loglanir (sessiz kesme yok).",
    },
    {
        "key": "CREW_PR_BUILD_POLL_TIMEOUT",
        "label": "PR Build Poll Timeout (sn)",
        "type": "int",
        "default": 2400,
        "min": 60,
        "desc": "PR build'inin tamamlanmasi icin beklenecek azami sure (saniye). SUITE SURESINDEN UZUN OLMALI. Eski default 1200 (20 dk) idi ve orkestra-test ~22 dakika suruyor: gate HER kosumda timeout'a dusuyordu. Job #185'te 2 DAKIKA farkla kacirdik — timeout 11:13'te dustu, build 11:14'te `failed` bitti, pipeline kirmizi PR'i basarili raporladi. Asilirsa gate GECMEZ: is needs_human olur (bkz. CREW_PR_BUILD_TIMEOUT_GRACE).",
    },
    {
        "key": "CREW_PR_BUILD_TIMEOUT_GRACE",
        "label": "Build Timeout Ek Sure (sn)",
        "type": "int",
        "default": 300,
        "min": 0,
        "desc": "Poll timeout dolduktan sonra 'son sans' olarak beklenecek ek sure. Job #185'te build, timeout'tan 2 dakika sonra bitti — bu ek pencere o vakayi tamamen cozer. 0 = kapali. Bu sure de yetmezse gate GECMEZ, is needs_human olur ve PR'a 'testler teyit edilmedi' yorumu yazilir.",
    },
    {
        "key": "CREW_PR_BUILD_POLL_INTERVAL",
        "label": "PR Build Poll Interval (sn)",
        "type": "int",
        "default": 30,
        "min": 5,
        "desc": "PR build durumunun kac saniyede bir sorgulanacagi.",
    },
]

_SCHEMA_BY_KEY: dict[str, dict] = {f["key"]: f for f in SCHEMA}


@lru_cache(maxsize=1)
def load_config() -> dict:
    if not _CONFIG_FILE.exists():
        return {}
    try:
        return yaml.safe_load(_CONFIG_FILE.read_text(encoding="utf-8")) or {}
    except Exception as e:
        log.warning(f"  pipeline_config.yaml okuma hatasi: {e}")
        return {}


def reset_cache() -> None:
    load_config.cache_clear()


def _coerce(value: Any, kind: str) -> Any:
    if value is None or value == "":
        return None
    if kind == "bool":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind == "int":
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if kind == "float":
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return value


def get(key: str) -> Any:
    """Knob degerini cozumlenmis (typed) olarak dondur. yaml > env > default."""
    field = _SCHEMA_BY_KEY.get(key)
    if not field:
        raise KeyError(f"Bilinmeyen pipeline knob: {key}")

    cfg = load_config()
    if key in cfg:
        coerced = _coerce(cfg[key], field["type"])
        if coerced is not None:
            return coerced

    env_val = os.environ.get(key)
    if env_val is not None and env_val != "":
        coerced = _coerce(env_val, field["type"])
        if coerced is not None:
            return coerced

    return field["default"]


def get_source(key: str) -> str:
    """Bir knob'un degeri nereden geliyor? 'dashboard' | 'env' | 'default'."""
    field = _SCHEMA_BY_KEY.get(key)
    if not field:
        return "unknown"
    cfg = load_config()
    if key in cfg and _coerce(cfg[key], field["type"]) is not None:
        return "dashboard"
    if os.environ.get(key) not in (None, ""):
        return "env"
    return "default"


def all_values() -> list[dict]:
    """Schema + degerleri + kaynak — UI icin."""
    out = []
    for f in SCHEMA:
        out.append({
            **f,
            "value": get(f["key"]),
            "source": get_source(f["key"]),
            "env_present": os.environ.get(f["key"]) not in (None, ""),
        })
    return out


def save(values: dict) -> dict:
    """Dashboard'dan gelen degerleri yaml'a yaz.

    Bilinmeyen key'ler reddedilir; bos/None degerler yaml'dan silinir
    (resolver bir sonraki katmana duser).
    """
    if not isinstance(values, dict):
        raise ValueError("values bir dict olmali")
    unknown = set(values.keys()) - set(_SCHEMA_BY_KEY.keys())
    if unknown:
        raise ValueError(f"Bilinmeyen knob'lar: {sorted(unknown)}")

    doc = dict(load_config() or {})
    for k, v in values.items():
        field = _SCHEMA_BY_KEY[k]
        if v is None or v == "":
            doc.pop(k, None)
            continue
        coerced = _coerce(v, field["type"])
        if coerced is None:
            raise ValueError(f"Gecersiz deger: {k}={v!r} (tip: {field['type']})")
        # Min check
        if "min" in field and isinstance(coerced, (int, float)) and coerced < field["min"]:
            raise ValueError(f"{k} en az {field['min']} olmali (alindi: {coerced})")
        doc[k] = coerced

    _CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(_CONFIG_FILE, "w", encoding="utf-8") as fh:
        fh.write(
            "# Dashboard tarafindan yonetilir — pipeline davranis toggle'lari.\n"
            "# Cozumleme onceligi: BU DOSYA > env (CREW_*) > schema default\n\n"
        )
        yaml.safe_dump(doc, fh, allow_unicode=True, sort_keys=True, default_flow_style=False)
    reset_cache()
    return doc
