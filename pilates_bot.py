#!/usr/bin/env python3
"""
ONS Pilates boş yer takip botu
------------------------------
Randevu sayfasına giriş yapar, dersleri okur. "Haber Ver" (0 boş / dolu) durumundaki
bir derste yer açıldığında telefonuna ntfy ile anlık bildirim gönderir.

Bildirim kanalı: Telegram (TELEGRAM_TOKEN + TELEGRAM_CHAT_ID) ve/veya ntfy (NTFY_TOPIC).

Kullanım:
    python pilates_bot.py                 # bir kez kontrol et (GitHub Actions bunu çalıştırır)
    python pilates_bot.py --loop 180      # kendi bilgisayarında: 3 dakikada bir kontrol et
    python pilates_bot.py --dump          # sayfada bulduğu dersleri listele (ayar için)
    python pilates_bot.py --test-notify   # telefona deneme bildirimi gönder

Ayarlar (ortam değişkeni / GitHub Secrets):
    ONS_AD_SOYAD         : girişte yazdığın ad soyad (ör. TUANA YÜCESAN)
    ONS_DOGUM_TARIHI     : doğum tarihin, GG/AA/YYYY (ör. 01/02/2000)
    NTFY_TOPIC           : ntfy uygulamasında abone olduğun, tahmin edilmesi zor bir konu adı
    WATCH                : (isteğe bağlı) sadece bu dersleri izle. ';' ile ayrılmış girişler;
                           her girişteki kelimelerin hepsi ders metninde geçmeli.
                           Örn: "Salı 19:00;Perşembe 19:00"  veya  "15.12.2026"
"""
import argparse
import html
import json
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright

BASE = "https://onspilates.com/takip/onlineIslemler/"
RANDEVU_URL = os.getenv("RANDEVU_URL", BASE + "index.php?g=randevu")
LOGIN_URL = os.getenv("LOGIN_URL", "")  # boşsa otomatik bulunur
USER = os.getenv("ONS_AD_SOYAD", "").strip()
PASS = os.getenv("ONS_DOGUM_TARIHI", "").strip()
TG_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TG_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
WATCH = os.getenv("WATCH", "")
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
SESSION_FILE = Path(os.getenv("SESSION_FILE", "session.json"))  # açık oturum (çerezler)
DEBUG_DIR = Path(os.getenv("DEBUG_DIR", "debug"))
# İsteğe bağlı: otomatik bulma çalışmazsa elle CSS seçici verilebilir
USER_SELECTOR = os.getenv("USER_SELECTOR", "")
PASS_SELECTOR = os.getenv("PASS_SELECTOR", "")
SUBMIT_SELECTOR = os.getenv("SUBMIT_SELECTOR", "")
CHROME_PATH = os.getenv("CHROME_PATH", "")  # yerel test için sistem Chrome'u

LOGGED_OUT_PATTERNS = re.compile(r"tekrar giri[şs]|oturum(unuz)?\s+(sona|kapan|sonland)|giri[şs] yap[ıi]n", re.I)

# Sayfadaki ders kartlarını bulan JavaScript.
# Mantık: "Haber Ver / Randevu Al" gibi butonları ve "X boş" yazılarını bulur,
# sonra içinde saat (19:00 gibi) geçen en yakın üst kutuyu "ders" sayar.
EXTRACT_JS = r"""
() => {
  const ACTION = /(haber\s*ver|randevu\s*al|randevu\s*[iİı]ptal|rezervasyon|rezerve|kat[ıi]l|kaydol|bekleme)/i;
  const FREE = /\b\d+\s*bo[şs]\b|bo[şs]\s*(yer|kontenjan)?\s*[:=]?\s*\d+|^\s*\d+\s*ki[şs]i\s*$/i;
  const TIME = /\b([01]?\d|2[0-3])[:.][0-5]\d\b/;
  const CLICKABLE = 'button, a, input[type=button], input[type=submit], [onclick], [role=button]';
  const label = el => ((el.innerText || el.value || el.title || el.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim();

  const seeds = [];
  document.querySelectorAll(CLICKABLE).forEach(el => { if (ACTION.test(label(el))) seeds.push(el); });
  document.querySelectorAll('body *').forEach(el => {
    if (el.childElementCount === 0 && FREE.test(el.textContent || '')) seeds.push(el);
  });

  const cards = new Set();
  for (const el of seeds) {
    let node = el;
    while (node && node !== document.body) {
      const t = node.innerText || '';
      if (TIME.test(t)) break;
      node = node.parentElement;
    }
    if (!node || node === document.body) continue;
    if ((node.innerText || '').length > 700) continue;  // tüm liste olmasın
    cards.add(node);
  }
  // İç içe kartlarda en içtekini tut
  const list = [...cards].filter(c => ![...cards].some(o => o !== c && c.contains(o)));
  return list.map(card => ({
    text: (card.innerText || '').replace(/\s+/g, ' ').trim(),
    actions: [...card.querySelectorAll(CLICKABLE)].map(label).filter(Boolean),
    disabled: [...card.querySelectorAll(CLICKABLE)].some(b => b.disabled || /disabled|pasif/i.test(b.className || '')),
  }));
}
"""


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- bildirim
def notify(title, message, priority=5, tags=("tada",)):
    sent = False
    if TG_TOKEN and TG_CHAT_ID:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", json={
            "chat_id": TG_CHAT_ID,
            "text": f"<b>{html.escape(title, quote=False)}</b>\n\n{html.escape(message, quote=False)}",
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[{"text": "Randevu sayfasını aç", "url": RANDEVU_URL}]]},
        }, timeout=15)
        if not r.ok:
            log("Telegram hatası:", r.status_code, r.text[:200])
        r.raise_for_status()
        sent = True
    if NTFY_TOPIC:
        r = requests.post(NTFY_SERVER, json={
            "topic": NTFY_TOPIC, "title": title, "message": message,
            "priority": priority, "tags": list(tags), "click": RANDEVU_URL,
        }, timeout=15)
        r.raise_for_status()
        sent = True
    if sent:
        log("Bildirim gönderildi:", title)
    else:
        log("Bildirim kanalı ayarlı değil, atlanıyor:", title, message)


def telegram_chat_id():
    """Bota /start yazdıktan sonra chat id'ni bulur."""
    r = requests.get(f"https://api.telegram.org/bot{TG_TOKEN}/getUpdates", timeout=15)
    r.raise_for_status()
    chats = {}
    for u in r.json().get("result", []):
        msg = u.get("message") or u.get("edited_message") or {}
        c = msg.get("chat")
        if c:
            chats[c["id"]] = c.get("first_name") or c.get("title") or ""
    if not chats:
        print("Mesaj bulunamadı. Telegram'da botuna /start yaz, sonra tekrar çalıştır.")
    for cid, name in chats.items():
        print(f"TELEGRAM_CHAT_ID = {cid}   ({name})")


# ---------------------------------------------------------------- durum
def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- ders çözümleme
# Kontenjan sütunu: "4 kişi" = boş yer sayısı. "7 KİŞİLİK SALON" ile karışmasın diye
# 'kişi'den sonra harf gelmemeli.
KISI_RE = re.compile(r"(\d+)\s*(?:kişi|kisi|Kişi|KİŞİ|KISI)(?![^\W\d_])")
BUTTON_RE = re.compile(
    r"(?:as[ıi]l|yedek)?\s*randevu\s*(?:al|iptal\s*et)|haber\s*verme|haber\s*ver"
    r"|rezervasyon\w*|rezerve|kat[ıi]l|kaydol|bekleme\s*listesi", re.I)


def free_count(text):
    m = (KISI_RE.search(text)
         or re.search(r"(\d+)\s*bo[şs]\b", text, re.I)
         or re.search(r"bo[şs]\s*(?:yer|kontenjan)?\s*[:=]?\s*(\d+)", text, re.I))
    return int(m.group(1)) if m else None


def classify(lesson):
    """'open' (yer var), 'full' (dolu / haber ver), 'booked' (randevun var) ya da 'unknown'."""
    text = lesson["text"]
    blob = text + " " + " ".join(lesson.get("actions", []))
    free = free_count(text)
    if re.search(r"iptal", blob, re.I):
        return "booked", free  # zaten randevun var
    if re.search(r"haber\s*ver|yedek|bekleme|dolu", blob, re.I):
        return "full", 0
    if free is not None:
        return ("open" if free > 0 else "full"), free
    if re.search(r"randevu\s*al|rezerv|kat[ıi]l|kaydol", blob, re.I):
        return "open", None
    return "unknown", None


def make_key(text):
    """Değişen kısımları (boş yer sayısı, buton yazısı) çıkarıp dersin sabit kimliğini üretir.
    Ör: '14.12.26 - Pazartesi 11:30 7 KİŞİLİK SALON SİNEM'"""
    k = KISI_RE.sub(" ", text)
    k = re.sub(r"\d+\s*/\s*\d+", " ", k)
    k = re.sub(r"\d+\s*bo[şs]\b|bo[şs]\s*(yer|kontenjan)?\s*[:=]?\s*\d+", " ", k, flags=re.I)
    k = BUTTON_RE.sub(" ", k)
    return re.sub(r"\s+", " ", k).strip()


def pretty(text, free=None):
    return make_key(text)[:120] + (f" — {free} boş yer" if free else "")


def tr_fold(s):
    return s.replace("İ", "i").replace("I", "ı").lower().replace("ı", "i").replace("ş", "s") \
            .replace("ğ", "g").replace("ü", "u").replace("ö", "o").replace("ç", "c")


def matches_watch(text):
    if not WATCH.strip():
        return True
    t = tr_fold(text)
    for entry in WATCH.split(";"):
        tokens = [tr_fold(x) for x in entry.split() if x.strip()]
        if tokens and all(tok in t for tok in tokens):
            return True
    return False


# ---------------------------------------------------------------- tarayıcı
def save_debug(page, name):
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{name}.png"), full_page=True)
        (DEBUG_DIR / f"{name}.html").write_text(page.content(), encoding="utf-8")
    except Exception as e:
        log("debug kaydedilemedi:", e)


TEXT_INPUTS = ("input:visible:not([type=hidden]):not([type=checkbox]):not([type=radio])"
               ":not([type=submit]):not([type=button]):not([type=image])")


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def settle(page, ms=8000):
    """Sayfanın sakinleşmesini kısa süre bekler; arka planda sürekli yükleme varsa takılmaz."""
    try:
        page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:
        pass


def goto(page, url, timeout=40000, attempts=3):
    """Sayfayı açar. Yavaş/takılan dış dosyaları beklemez; sayfanın metni gelince devam eder."""
    for attempt in range(attempts):
        try:
            page.goto(url, wait_until="commit", timeout=timeout)
            page.wait_for_function("document.body && document.body.innerText.trim().length > 20",
                                   timeout=25000)
            break
        except Exception:
            if attempt == attempts - 1:
                raise
            log(f"Sayfa geç açıldı, tekrar deneniyor ({attempt + 1}/{attempts}):", url)
            page.wait_for_timeout(5000)
    settle(page, 5000)


TRACKERS = ("google-analytics", "googletagmanager", "doubleclick", "facebook", "hotjar",
            "yandex", "clarity.ms", "tawk.to", "jivosite")


def block_extras(route):
    """Resim, yazı tipi ve takip kodlarını yükleme: hem hızlanır hem takılma riski azalır."""
    req = route.request
    if req.resource_type in ("image", "font", "media") or any(t in req.url for t in TRACKERS):
        return route.abort()
    return route.continue_()


def is_unreachable(err):
    return "cevap vermedi" in err or "Timeout" in err or "ERR_" in err


def short_error(e):
    return str(e).split("\n")[0][:200]


def body_text(page):
    try:
        return page.inner_text("body", timeout=3000)
    except Exception:
        return ""


def has_login_form(page):
    """Üye Paneli: Ad-Soyad + Doğum Tarihi + Giriş."""
    if page.locator("input[type=password]").count():
        return True
    return bool(re.search(r"do[ğg]um\s*tarih", body_text(page), re.I)) and page.locator(TEXT_INPUTS).count() >= 2


def looks_logged_out(page):
    if has_login_form(page):
        return True
    body = body_text(page)
    return bool(LOGGED_OUT_PATTERNS.search(body)) or len(body.strip()) < 40


def find_login_form(page):
    """Giriş formu olan sayfaya ulaşmaya çalışır."""
    if has_login_form(page):
        return True
    link = page.locator("a").filter(has_text=re.compile(r"giri[şs]|t[ıi]kla|login", re.I))
    if link.count():
        link.first.click()
        settle(page)
        if has_login_form(page):
            return True
    candidates = [LOGIN_URL] if LOGIN_URL else []
    candidates += [BASE, BASE + "index.php", BASE + "giris.php", BASE + "login.php",
                   "https://onspilates.com/takip/", "https://onspilates.com/takip/index.php"]
    for url in candidates:
        try:
            goto(page, url, timeout=20000)
        except Exception:
            continue
        if has_login_form(page):
            return True
    return False


def field_after_label(page, pattern):
    """Etiket metni (ör. 'Doğum Tarihi') ile eşleşen alanı bulur."""
    lab = page.locator("label").filter(has_text=re.compile(pattern, re.I))
    if lab.count():
        for_id = lab.first.get_attribute("for")
        if for_id and page.locator(f"[id='{for_id}']").count():
            return page.locator(f"[id='{for_id}']").first
        # etiketten sonra gelen ilk metin alanı
        nxt = lab.first.locator("xpath=following::input[not(@type='hidden')][1]")
        if nxt.count():
            return nxt.first
    by_ph = page.get_by_placeholder(re.compile(pattern, re.I))
    if by_ph.count():
        return by_ph.first
    return None


def set_value(loc, value):
    """Normal yazmayı dener; tarih seçici (readonly) varsa değeri doğrudan yerleştirir."""
    try:
        loc.click()
        loc.fill(value)
    except Exception:
        pass
    if (loc.input_value() or "").strip() != value:
        loc.evaluate("""(el, v) => {
            el.removeAttribute('readonly'); el.value = v;
            ['input', 'change', 'blur'].forEach(t => el.dispatchEvent(new Event(t, {bubbles: true})));
        }""", value)
    try:
        loc.press("Escape")  # açılan takvim penceresini kapat
    except Exception:
        pass


def login(page, quick=False):
    # Kayıtlı oturumla denerken uzun bekleme: takılırsa hemen temiz girişe geç
    goto(page, RANDEVU_URL, timeout=25000 if quick else 40000, attempts=1 if quick else 3)
    if not looks_logged_out(page):
        log("Önceki oturum açık, yeniden giriş yapılmadı.")
        return True
    log("Giriş yapılıyor.")
    if not find_login_form(page):
        save_debug(page, "giris_bulunamadi")
        raise RuntimeError("Giriş formu bulunamadı (LOGIN_URL ayarlanmalı).")

    inputs = page.locator(TEXT_INPUTS)
    if USER_SELECTOR:
        name_in = page.locator(USER_SELECTOR).first
    else:
        name_in = field_after_label(page, r"ad.?soyad|ad[ıi]n[ıi]z|isim") or inputs.nth(0)
    if PASS_SELECTOR:
        date_in = page.locator(PASS_SELECTOR).first
    else:
        date_in = field_after_label(page, r"do[ğg]um") or inputs.nth(1)
    set_value(name_in, USER)
    set_value(date_in, PASS)

    if SUBMIT_SELECTOR:
        btn = page.locator(SUBMIT_SELECTOR)
    else:
        btn = page.locator("button, input[type=submit], input[type=button], a").filter(
            has_text=re.compile(r"giri[şs]", re.I))
        if not btn.count():
            btn = page.locator("input[type=submit][value*='Giri'], button[type=submit]")
    if btn.count():
        btn.first.click()
    else:
        date_in.press("Enter")
    settle(page, 15000)
    page.wait_for_timeout(1500)

    goto(page, RANDEVU_URL)
    if looks_logged_out(page):
        save_debug(page, "giris_basarisiz")
        raise RuntimeError("Giriş başarısız: ad soyad / doğum tarihi kabul edilmedi.")
    return True


USE_SESSION = os.getenv("USE_SESSION", "1") != "0"


def read_lessons(after=None):
    """Dersleri okur. 'after(page, lessons)' verilirse tarayıcı kapanmadan önce çalışır
    (otomatik rezervasyon için)."""
    with sync_playwright() as p:
        kw = {"headless": True}
        if CHROME_PATH:
            kw["executable_path"] = CHROME_PATH
        browser = p.chromium.launch(**kw)
        try:
            use_session = USE_SESSION and SESSION_FILE.exists()
            while True:
                opts = {"storage_state": str(SESSION_FILE)} if use_session else {}
                ctx = browser.new_context(user_agent=UA, locale="tr-TR", timezone_id="Europe/Istanbul",
                                          viewport={"width": 1280, "height": 900}, **opts)
                ctx.route("**/*", block_extras)
                page = ctx.new_page()
                try:
                    login(page, quick=use_session)
                    break
                except Exception as e:
                    ctx.close()
                    if use_session:
                        # Kayıtlı oturum sunucuda kilitli kalmış olabilir: bırak, temiz giriş yap
                        log("Kayıtlı oturumla sayfa açılmadı, temiz girişle tekrar deneniyor:", short_error(e))
                        SESSION_FILE.unlink(missing_ok=True)
                        use_session = False
                        continue
                    if "Timeout" in str(e):
                        raise RuntimeError("Site cevap vermedi (zaman aşımı). Site yavaş olabilir ya da "
                                           "GitHub sunucularından gelen bağlantıyı engelliyor olabilir.") from e
                    raise

            page.wait_for_timeout(2000)  # AJAX ile yüklenen takvim için
            lessons = page.evaluate(EXTRACT_JS)
            save_debug(page, "randevu")
            if after:
                try:
                    after(page, lessons)
                except Exception as e:
                    log("HATA (rezervasyon adımı):", e)
                    notify("Pilates botu", f"Rezervasyon adımında sorun: {short_error(e)}",
                           priority=3, tags=("warning",))
            if USE_SESSION:
                try:
                    ctx.storage_state(path=str(SESSION_FILE))
                except Exception as e:
                    log("oturum kaydedilemedi:", e)
            return lessons
        finally:
            browser.close()


# ---------------------------------------------------------------- otomatik rezervasyon
# Hedefler GitHub'da HEDEF adlı repo değişkeninde durur: "14.12.26 10:30;18.12.26 19:00"
GH_PAT = os.getenv("GH_PAT", "")
GH_REPO = os.getenv("GITHUB_REPOSITORY", "")
LESSON_DATE_RE = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b")
BOOK_BTN_RE = re.compile(r"as[ıi]l\s*randevu\s*al", re.I)


def lesson_dt(text):
    """Ders metninden ('14.12.26', '10:30') çıkarır."""
    d, t = LESSON_DATE_RE.search(text), LESSON_TIME_RE.search(text)
    if not (d and t):
        return None
    y = int(d[3]) % 100
    return f"{int(d[1]):02d}.{int(d[2]):02d}.{y:02d}", f"{int(t[1]):02d}:{int(t[2]):02d}"


def target_date(key):
    dd, mm, yy = map(int, key.split()[0].split("."))
    return date(2000 + yy, mm, dd)


def gh(method, path, **kw):
    return requests.request(method, f"https://api.github.com/repos/{GH_REPO}{path}", timeout=15,
                            headers={"Authorization": f"Bearer {GH_PAT}",
                                     "Accept": "application/vnd.github+json",
                                     "X-GitHub-Api-Version": "2022-11-28"}, **kw)


def get_targets():
    if GH_PAT and GH_REPO:
        r = gh("GET", "/actions/variables/HEDEF")
        if r.status_code == 404:
            return []
        r.raise_for_status()
        value = r.json().get("value", "")
    else:
        value = os.getenv("HEDEF", "")
    return [x.strip() for x in value.split(";") if x.strip() and x.strip() != "-"]


def save_targets(targets):
    if not (GH_PAT and GH_REPO):
        raise RuntimeError("GH_PAT secret'ı eklenmemiş, hedefler kaydedilemiyor.")
    targets = sorted(set(targets), key=lambda k: (target_date(k), k.split()[1]))
    if not targets:
        r = gh("DELETE", "/actions/variables/HEDEF")
        if r.status_code not in (204, 404):
            r.raise_for_status()
        return
    body = {"name": "HEDEF", "value": ";".join(targets)}
    r = gh("PATCH", "/actions/variables/HEDEF", json=body)
    if r.status_code == 404:
        r = gh("POST", "/actions/variables", json=body)
    r.raise_for_status()


def find_lesson(lessons, key):
    d, t = key.split()
    for l in lessons:
        if lesson_dt(l["text"]) == (d, t):
            return l
    return None


def try_book(page, key, lessons):
    """Tek bir hedef için rezervasyon dener. Dönüş: (sonuç, açıklama)."""
    d, t = key.split()
    lesson = find_lesson(lessons, key)
    if not lesson:
        return "notfound", ""
    status, free = classify(lesson)
    if status == "booked":
        return "already", ""
    if status != "open":
        return "full", ""

    btn = page.locator(f"button[derstarih^='{d}'][derssaat='{t}']").filter(has_text=BOOK_BTN_RE)
    if not btn.count():  # yedek yol: satırdan bul
        btn = (page.locator("tr").filter(has_text=d).filter(has_text=t)
               .locator("button, a, input[type=button]").filter(has_text=BOOK_BTN_RE))
    if not btn.count():
        return "nobutton", ""

    seen, mismatch = [], []

    def on_dialog(dlg):
        seen.append(dlg.message.replace("\n", " ").strip())
        if dlg.type == "confirm":
            # Sadece onay penceresi doğru dersi söylüyorsa Tamam'a bas
            if d in dlg.message and t in dlg.message:
                dlg.accept()
            else:
                log("Onay penceresi beklenen dersi göstermiyor, iptal edildi:", dlg.message)
                mismatch.append(dlg.message)
                dlg.dismiss()
        else:
            dlg.accept()

    page.on("dialog", on_dialog)
    try:
        log("Rezervasyon deneniyor:", key)
        btn.first.click()
        page.wait_for_timeout(3000)
        settle(page, 10000)
    finally:
        page.remove_listener("dialog", on_dialog)

    if mismatch:
        return "mismatch", " ".join(mismatch[0].split())

    # Doğrula: sayfayı yeniden aç, o satırda artık 'İptal Et' olmalı
    goto(page, RANDEVU_URL)
    page.wait_for_timeout(1500)
    fresh = page.evaluate(EXTRACT_JS)
    after = find_lesson(fresh, key)
    if after and classify(after)[0] == "booked":
        return "booked", " | ".join(seen)
    return "failed", " | ".join(seen) or "onay penceresi çıkmadı"


def process_targets(page, lessons):
    """Hedeflerden yer açılanlara rezervasyon yapar; biten/geçen hedefleri listeden çıkarır."""
    try:
        targets = get_targets()
    except Exception as e:
        log("Hedefler okunamadı:", e)
        return
    if not targets:
        return
    keep, changed = [], False
    for key in targets:
        try:
            past = target_date(key) < date.today()
        except Exception:
            changed = True  # bozuk kayıt
            continue
        if past:
            notify("Pilates: hedef süresi geçti ⌛", f"{key} için yer açılmadı, listeden çıkardım.",
                   priority=3, tags=("hourglass",))
            changed = True
            continue
        result, info = try_book(page, key, lessons)
        lesson = find_lesson(lessons, key)
        name = make_key(lesson["text"]) if lesson else key
        if result == "booked":
            notify("Rezervasyon yapıldı ✅",
                   f"{name}\n\nGidemeyeceksen randevu sayfasından iptal edebilirsin.", tags=("white_check_mark",))
            changed = True
            if info:
                log("Site mesajı:", info)
        elif result == "already":
            notify("Pilates", f"{name} için zaten randevun var, hedeften çıkardım.", priority=3)
            changed = True
        elif result == "mismatch":
            notify("Rezervasyon yapılmadı ⚠️",
                   f"{name} için Randevu Al'a bastım ama sitenin onay penceresi başka bir ders gösterdi:\n"
                   f"\"{info[:200]}\"\nGüvenlik için İptal'e bastım, rezervasyon yapılmadı. "
                   "Hedefi listeden çıkardım; sayfadan kendin bakabilirsin.", priority=5, tags=("warning",))
            changed = True
        elif result == "failed":
            notify("Rezervasyon doğrulanamadı ⚠️",
                   f"{name} için Randevu Al'a bastım ama randevu görünmüyor.\nSite: {info[:200]}\n"
                   "Lütfen sayfadan kontrol et. Bu hedefi listeden çıkardım, istersen tekrar ekle.",
                   priority=5, tags=("warning",))
            changed = True
        else:  # full / notfound / nobutton: beklemeye devam
            if result == "nobutton":
                log("Hedef açık görünüyor ama buton bulunamadı:", key)
            keep.append(key)
    if changed:
        save_targets(keep)


def command_of(question):
    t = tr_fold(question).strip()
    is_rez = re.match(r"^/?(rez|rezervasyon|otomatik|hedef|ayir)", t)
    if is_rez and re.search(r"\b(iptal|sil|kaldir|vazgec|cikar)", t):
        return "remove"
    if re.match(r"^/?(hedefler|hedeflerim|rezlerim|takiptekiler)\b", t) or t in ("hedef", "rez", "/rez"):
        return "list"
    if is_rez:
        return "add"
    return "query"


def strip_command(question):
    return re.sub(r"^\s*/?\S+\s*", "", question, count=1)


def handle_list():
    targets = get_targets()
    if not targets:
        send_chunks("Rezervasyon hedefleri", "Hiç hedef yok. Eklemek için: rez 14.12 10:30")
    else:
        send_chunks("Rezervasyon hedefleri 🎯",
                    "Yer açılınca bu derslere rezervasyon yapacağım:\n" + "\n".join(f"• {k}" for k in targets)
                    + "\n\nSilmek için: rez iptal (hepsi) ya da rez iptal 14.12 10:30")


def handle_remove(question):
    targets = get_targets()
    q = parse_query(strip_command(question))
    if not (q["days"] or q["dates"] or q["times"] or q["hours"]):
        removed, keep = targets, []
    else:
        removed = [k for k in targets if lesson_matches(k, q)]
        keep = [k for k in targets if k not in removed]
    save_targets(keep)
    if removed:
        send_chunks("Rezervasyon hedefleri", "Çıkardım:\n" + "\n".join(f"• {k}" for k in removed))
    else:
        send_chunks("Rezervasyon hedefleri", "Bu tarif ettiğin bir hedef bulamadım. 'hedefler' yazıp listeye bakabilirsin.")


def handle_add(question, lessons):
    """'rez 14.12 10:30' -> o tarih ve saatteki dersi hedefe ekler. Gün adı değil, tarih gerekir."""
    q = parse_query(strip_command(question))
    if not (q["date_objs"] and q["times"]):
        send_chunks("Rezervasyon",
                    "Tarih ve saat birlikte lazım, ör: rez 14.12 10:30\n"
                    "Birden fazla için: rez 14.12 10:30, 18.12 19:00")
        return False
    # Mesajdaki her tarih-saat çiftini sırayla eşle (rez 14.12 10:30, 18.12 19:00)
    pairs = []
    for m in re.finditer(r"(\d{1,2})[./](\d{1,2})(?:[./]\d{2,4})?\D{0,12}?([01]?\d|2[0-3])[:.]([0-5]\d)", question):
        try:
            d = date(date.today().year, int(m[2]), int(m[1]))
        except ValueError:
            continue
        if d < date.today() - timedelta(days=1):
            d = d.replace(year=d.year + 1)
        pairs.append(f"{d.day:02d}.{d.month:02d}.{d.year % 100:02d} {int(m[3]):02d}:{int(m[4]):02d}")
    if not pairs:
        send_chunks("Rezervasyon", "Tarih ve saati anlayamadım. Şöyle yaz: rez 14.12 10:30")
        return False
    targets = get_targets()
    save_targets(targets + pairs)
    lines = []
    for k in pairs:
        l = find_lesson(lessons, k)
        if not l:
            note = "henüz listede yok, açılınca bakacağım"
        else:
            note = {"open": "şu an yer var, hemen deniyorum",
                    "full": "şu an dolu, yer açılınca alacağım",
                    "booked": "zaten randevun var"}.get(classify(l)[0], "durumu belirsiz, izliyorum")
        lines.append(f"• {make_key(l['text']) if l else k} — {note}")
    send_chunks("Rezervasyon hedefi kaydedildi 🎯", "\n".join(lines))
    return True


# ---------------------------------------------------------------- Telegram'dan gelen sorular
DAYS = ["pazartesi", "sali", "carsamba", "persembe", "cuma", "cumartesi", "pazar"]
DATE_RE = re.compile(r"\b(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?\b")


def lesson_index(text):
    """Ders metnine tarihinden hesaplanan gün adını ve 'gg.aa' biçimini ekler."""
    t = tr_fold(text)
    m = DATE_RE.search(text)
    if m:
        d, mo = int(m[1]), int(m[2])
        y = int(m[3]) if m[3] else date.today().year
        if y < 100:
            y += 2000
        try:
            t += f" {DAYS[date(y, mo, d).weekday()]} {d}.{mo}"
        except ValueError:
            pass
    return t


DAY_LABEL = {"pazartesi": "Pazartesi", "sali": "Salı", "carsamba": "Çarşamba", "persembe": "Perşembe",
             "cuma": "Cuma", "cumartesi": "Cumartesi", "pazar": "Pazar"}
LESSON_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def parse_query(msg):
    """'salı 19:00', 'salı ve perşembe akşam', 'yarın 10:30', '15.12 saat 19' gibi mesajlardan
    gün / tarih / saat filtresi çıkarır. Gün ve saatler birlikte uygulanır."""
    t = tr_fold(msg)
    q = {"days": set(), "dates": set(), "times": set(), "hours": set(), "periods": set()}
    for w in re.findall(r"[a-z]+", t):
        hit = [d for d in DAYS if w.startswith(d)]
        if hit:
            q["days"].add(max(hit, key=len))  # 'pazartesi' 'pazar' sanılmasın
        if w.startswith("bugun"):
            q["dates"].add(date.today())
        if w.startswith("yarin"):
            q["dates"].add(date.today() + timedelta(days=1))
        if w.startswith("sabah"):
            q["periods"].add("sabah")
        if w.startswith("ogle"):
            q["periods"].add("öğle")
        if w.startswith("aksam"):
            q["periods"].add("akşam")
    for m in DATE_RE.finditer(msg):
        try:
            d = date(date.today().year, int(m[2]), int(m[1]))
        except ValueError:
            continue
        if d < date.today() - timedelta(days=1):
            d = d.replace(year=d.year + 1)  # Aralık'ta "05.01" yazınca gelecek yıl
        q["dates"].add(d)
    # Saatler: 19:00, 10.30 (geçerli tarih gibi görünmeyenler), "saat 19", "19'da"
    for m in re.finditer(r"(?<![\d.:])([01]?\d|2[0-3])([:.])([0-5]\d)(?![\d.])", msg):
        h, sep, mi = int(m[1]), m[2], int(m[3])
        if sep == "." and 1 <= mi <= 12:
            continue  # 15.12 gibi: bu bir tarih
        q["times"].add((h, mi))
    for m in re.finditer(r"saat\s*(\d{1,2})(?![\d:.])|(?<![\d.:])(\d{1,2})\s*['’]?\s*(?:da|de|ta|te)\b", t):
        h = int(m[1] or m[2])
        if 0 <= h <= 23:
            q["hours"].add(h)
    q["date_objs"] = set(q["dates"])
    q["dates"] = {f"{d.day}.{d.month}" for d in q["dates"]}
    return q


def query_label(q):
    parts = [DAY_LABEL[d] for d in DAYS if d in q["days"]]
    parts += sorted(q["dates"], key=lambda x: tuple(map(int, x.split(".")))[::-1])
    parts += [f"{h:02d}:{m:02d}" for h, m in sorted(q["times"])]
    parts += [f"saat {h}" for h in sorted(q["hours"])]
    parts += sorted(q["periods"])
    return ", ".join(parts)


def lesson_matches(text, q):
    if q["days"] or q["dates"]:
        idx = lesson_index(text)
        day_ok = (any(re.search(rf"\b{d}\b", idx) for d in q["days"])
                  or any(re.search(rf"(?<![\d.]){re.escape(x)}\b", idx) for x in q["dates"]))
        if not day_ok:
            return False
    if q["times"] or q["hours"] or q["periods"]:
        m = LESSON_TIME_RE.search(text)
        if not m:
            return False
        h, mi = int(m[1]), int(m[2])
        return ((h, mi) in q["times"] or h in q["hours"]
                or ("sabah" in q["periods"] and h < 12)
                or ("öğle" in q["periods"] and 12 <= h < 15)
                or ("akşam" in q["periods"] and h >= 17))
    return True


def answer_request(msg, lessons):
    q = parse_query(msg)
    label = query_label(q)
    rows = [(l["text"], *classify(l)) for l in lessons]
    sel = [r for r in rows if lesson_matches(r[0], q)]
    open_rows = [r for r in sel if r[1] == "open"]
    full_rows = [r for r in sel if r[1] == "full"]
    scope = f"{label} için" if label else "Şu an"
    if not sel:
        body = (f"{scope} hiç ders görünmüyor. "
                "O gün/saatte ders yok ya da sistem henüz açılmamış olabilir.")
    else:
        if open_rows:
            lines = [f"{scope} {len(open_rows)} derste boş yer var:"]
            lines += [f"• {pretty(text, free)}" for text, _, free in open_rows]
        else:
            lines = [f"{scope} boş yer yok."]
        if full_rows:
            if label:  # filtre varsa dolu olanları da tek tek göster
                lines.append("\nDolu olanlar (yer açılınca haber vereceğim):")
                lines += [f"• {make_key(text)[:120]}" for text, _, _ in full_rows[:15]]
            else:
                lines.append(f"\n{len(full_rows)} ders dolu, yer açılınca haber vereceğim.")
        body = "\n".join(lines)
    booked = [r for r in sel if r[1] == "booked"]
    if booked:
        body += "\n\nRandevun olanlar:\n" + "\n".join(f"• {make_key(t)[:120]}" for t, _, _ in booked)
    send_chunks("Boş yerler 📋", body)


def send_chunks(title, body, limit=3500):
    chunk, parts = "", []
    for line in body.split("\n"):
        if len(chunk) + len(line) + 1 > limit:
            parts.append(chunk)
            chunk = ""
        chunk += line + "\n"
    parts.append(chunk)
    for i, part in enumerate(parts):
        notify(title if i == 0 else f"{title} ({i + 1})", part.strip(), priority=3, tags=("clipboard",))


# ---------------------------------------------------------------- ana akış
def check(dump=False, summary=False):
    state = load_state()
    questions = []
    try:
        lessons = read_lessons(after=process_targets)
    except Exception as e:
        log("HATA:", e)
        err = short_error(e)
        retry_run = os.getenv("TEKRAR", "") == "true"
        if is_unreachable(err) and not retry_run and GH_PAT and GH_REPO:
            # Bu GitHub sunucusu engelli olabilir: kontrolü hemen başka bir sunucuda bir kez daha başlat
            try:
                r = gh("POST", "/actions/workflows/pilates.yml/dispatches",
                       json={"ref": "main", "inputs": {"zamanli": "true", "tekrar": "true"}})
                r.raise_for_status()
                log("Kontrol başka bir sunucuda tekrar başlatıldı.")
            except Exception as e2:
                log("Tekrar başlatılamadı:", e2)
        # Sayaç sadece ilk denemede artar: "3 kontrol" = ikinci deneme de düşen 3 kontrol
        fails = state.get("fail_count", 0) + (0 if retry_run else 1)
        state["fail_count"] = fails
        if is_unreachable(err):
            # Site bazı GitHub sunucularına cevap vermiyor; tek tük düşen kontrol için rahatsız etme.
            # 3 kontrol üst üste düşerse bir kez haber ver.
            if fails >= 3 and not state.get("warned"):
                notify("Pilates botu: siteye ulaşamıyorum",
                       "Son 3 kontrolde site cevap vermedi. Denemeye devam ediyorum, düzelince haber vereceğim.",
                       priority=3, tags=("warning",))
                state["warned"] = True
            state["error"] = err
            save_state(state)
            return 0  # GitHub 'başarısız' e-postası gelmesin
        if state.get("error") != err:  # aynı hatayı tekrar tekrar bildirme
            notify("Pilates botu: sorun var", err, priority=3, tags=("warning",))
            state["warned"] = True
        state["error"] = err
        save_state(state)
        return 1

    if state.pop("warned", False):
        notify("Pilates botu: düzeldi ✅", "Siteye tekrar ulaşabiliyorum, kontroller normal devam ediyor.",
               priority=3, tags=("white_check_mark",))
    state["fail_count"] = 0
    state.pop("error", None)
    if dump:
        for l in lessons:
            st, free = classify(l)
            print(f"[{st:7}] boş={free} | {l['text'][:150]} | butonlar={l['actions']}")

    if not lessons:
        log("Sayfada ders bulunamadı (sistem kapalı olabilir).")
        if summary or questions or not state.get("empty_warned"):
            notify("Pilates botu: ders bulunamadı",
                   "Giriş yapıldı ama randevu sayfasında ders okunamadı. "
                   "Sistem şu an kapalı olabilir ya da sayfa düzeni farklı.", priority=3, tags=("warning",))
            state["empty_warned"] = True
        save_state(state)
        return 0
    state.pop("empty_warned", None)

    prev = state.get("lessons", {})
    current, alerts = {}, []
    for l in lessons:
        key = make_key(l["text"])
        status, free = classify(l)
        current[key] = {"status": status, "free": free}
        old = prev.get(key, {}).get("status")
        if status != "open" or not matches_watch(l["text"]):
            continue
        # Dolu iken açılan ders -> bildir. WATCH ile izlenen ders ilk kez açık görünürse -> bildir.
        if old == "full" or (WATCH.strip() and old != "open"):
            alerts.append((l["text"], free))

    for text, free in alerts:
        notify("Pilates: yer açıldı! 🎉", pretty(text, free))

    for q in questions:
        answer_request(q, lessons)
    if summary or (not prev and not questions):
        send_summary(lessons, first_run=not prev and not summary)

    counts = {s: sum(1 for v in current.values() if v["status"] == s) for s in ("open", "full", "booked", "unknown")}
    log(f"{len(current)} ders | açık={counts['open']} dolu={counts['full']} "
        f"randevun={counts['booked']} bilinmeyen={counts['unknown']} | bildirim={len(alerts)}")
    state["lessons"] = current
    state["last_check"] = datetime.now().isoformat(timespec="seconds")
    save_state(state)
    return 0


def answer_only(question):
    """Telegram'dan gelen mesajı işler: soru, ya da rez / hedefler / rez iptal komutları."""
    cmd = command_of(question)
    try:
        if cmd == "list":
            handle_list()
            return 0
        if cmd == "remove":
            handle_remove(question)
            return 0
    except Exception as e:
        notify("Pilates botu", f"Hedefler güncellenemedi: {short_error(e)}", priority=3, tags=("warning",))
        return 1

    def after(page, lessons):
        if not lessons:
            send_chunks("Boş yerler 📋", "Randevu sayfasında hiç ders görünmüyor (sistem şu an kapalı olabilir).")
            return
        if cmd == "add":
            handle_add(question, lessons)
        else:
            answer_request(question, lessons)
        process_targets(page, lessons)

    try:
        read_lessons(after)
    except Exception as e:
        log("HATA:", e)
        err = short_error(e)
        if is_unreachable(err) and os.getenv("TEKRAR", "") != "true" and GH_PAT and GH_REPO:
            # Bu GitHub sunucusu engelli olabilir: botu başka bir sunucuda bir kez daha başlat
            try:
                r = gh("POST", "/actions/workflows/pilates.yml/dispatches",
                       json={"ref": "main", "inputs": {"soru": question, "tekrar": "true"}})
                r.raise_for_status()
                notify("Pilates botu", "Site bu sefer cevap vermedi, başka bir sunucudan tekrar deniyorum ⏳",
                       priority=3, tags=("hourglass",))
                return 0
            except Exception as e2:
                log("Tekrar başlatılamadı:", e2)
        notify("Pilates botu", f"Şu an siteye bakamadım: {err}\nBirkaç dakika sonra tekrar yazabilirsin.",
               priority=3, tags=("warning",))
        return 0 if is_unreachable(err) else 1
    log("Mesaj işlendi.")
    return 0


def send_summary(lessons, first_run=False):
    rows = [(l["text"], *classify(l)) for l in lessons]
    open_rows = [r for r in rows if r[1] == "open"]
    full_rows = [r for r in rows if r[1] == "full"]
    lines = [f"Toplam {len(rows)} ders: {len(open_rows)} boş yerli, {len(full_rows)} dolu."]
    if open_rows:
        lines.append("\nBoş yer olanlar:")
        for text, _, free in open_rows:
            lines.append(f"• {pretty(text, free)}")
    if full_rows:
        lines.append("\nDolu (yer açılınca haber vereceğim):")
        for text, _, _ in full_rows[:30]:
            lines.append(f"• {make_key(text)[:120]}")
    title = "Pilates botu başladı 👀" if first_run else "Pilates: şu anki durum"
    if first_run:
        lines.append("\nİstediğin zaman bana 'boş yerler', 'salı', 'yarın' ya da '15.12' yaz, listeleyeyim.")
    send_chunks(title, "\n".join(lines))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=int, default=0, help="Saniye cinsinden tekrar aralığı (0 = tek sefer)")
    ap.add_argument("--dump", action="store_true", help="Bulunan dersleri yazdır")
    ap.add_argument("--test-notify", action="store_true", help="Deneme bildirimi gönder")
    ap.add_argument("--soru", default=None, help="Telegram'dan gelen soruya cevap ver")
    ap.add_argument("--summary", action="store_true", help="Şu anki durumu Telegram'a gönder")
    ap.add_argument("--chat-id", action="store_true", help="Telegram chat id'ni bul")
    args = ap.parse_args()

    if args.chat_id:
        telegram_chat_id()
        return 0
    if args.test_notify:
        notify("Pilates botu çalışıyor ✅", "Bu bir deneme bildirimi.", priority=3, tags=("white_check_mark",))
        return 0
    if not (USER and PASS):
        print("ONS_AD_SOYAD ve ONS_DOGUM_TARIHI ayarlanmalı.", file=sys.stderr)
        return 2
    if args.soru is not None:
        return answer_only(args.soru)
    if not args.loop:
        return check(args.dump, args.summary)
    while True:
        check(args.dump)
        time.sleep(args.loop + random.randint(0, 30))


if __name__ == "__main__":
    sys.exit(main())
