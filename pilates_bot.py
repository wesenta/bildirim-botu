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


def goto(page, url, timeout=45000):
    for attempt in range(2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            break
        except Exception:
            if attempt:
                raise
            log("Sayfa geç açıldı, tekrar deneniyor:", url)
    settle(page)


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


def login(page):
    goto(page, RANDEVU_URL)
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


def read_lessons():
    with sync_playwright() as p:
        kw = {"headless": True}
        if CHROME_PATH:
            kw["executable_path"] = CHROME_PATH
        browser = p.chromium.launch(**kw)
        session = {}
        if SESSION_FILE.exists():
            session["storage_state"] = str(SESSION_FILE)  # önceki oturumla devam et
        ctx = browser.new_context(user_agent=UA, locale="tr-TR", timezone_id="Europe/Istanbul",
                                  viewport={"width": 1280, "height": 900}, **session)
        page = ctx.new_page()
        try:
            login(page)
            page.wait_for_timeout(2000)  # AJAX ile yüklenen takvim için
            lessons = page.evaluate(EXTRACT_JS)
            save_debug(page, "randevu")
            try:
                ctx.storage_state(path=str(SESSION_FILE))
            except Exception as e:
                log("oturum kaydedilemedi:", e)
            return lessons
        finally:
            browser.close()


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


def parse_query(msg):
    """'salı ve perşembe boş mu', 'yarın', '15.12' gibi mesajlardan gün/tarih filtresi çıkarır."""
    t = tr_fold(msg)
    days, dates = set(), set()
    for w in re.findall(r"[a-z]+", t):
        hit = [d for d in DAYS if w.startswith(d)]
        if hit:
            days.add(max(hit, key=len))  # 'pazartesi' 'pazar' sanılmasın
        if w.startswith("bugun"):
            dates.add(date.today())
        if w.startswith("yarin"):
            dates.add(date.today() + timedelta(days=1))
    for m in DATE_RE.finditer(msg):
        try:
            dates.add(date(date.today().year, int(m[2]), int(m[1])))
        except ValueError:
            pass
    return days, {f"{d.day}.{d.month}" for d in dates}


def answer_request(msg, lessons):
    days, dates = parse_query(msg)
    rows = [(l["text"], *classify(l)) for l in lessons]
    def wanted(text):
        if not days and not dates:
            return True
        idx = lesson_index(text)
        return any(re.search(rf"\b{d}\b", idx) for d in days) or any(re.search(rf"(?<![\d.]){re.escape(x)}\b", idx) for x in dates)
    sel = [r for r in rows if wanted(r[0])]
    open_rows = [r for r in sel if r[1] == "open"]
    full_n = sum(1 for r in sel if r[1] == "full")
    scope = "Seçtiğin günlerde" if (days or dates) else "Şu an"
    if not sel:
        body = f"{scope} hiç ders görünmüyor (sistem o günler için henüz açılmamış olabilir)."
    elif not open_rows:
        body = f"{scope} boş yer yok. {full_n} ders dolu, yer açılınca haber vereceğim."
    else:
        lines = [f"{scope} {len(open_rows)} derste boş yer var:"]
        for text, _, free in open_rows:
            lines.append(f"• {pretty(text, free)}")
        if full_n:
            lines.append(f"\n{full_n} ders dolu, yer açılınca haber vereceğim.")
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
        lessons = read_lessons()
    except Exception as e:
        log("HATA:", e)
        err = short_error(e)
        if questions:
            notify("Pilates botu", f"Şu an siteye bakamadım: {err}", priority=3, tags=("warning",))
        elif state.get("error") != err:  # aynı hatayı tekrar tekrar bildirme
            notify("Pilates botu: sorun var", err, priority=3, tags=("warning",))
        state["error"] = err
        save_state(state)
        return 1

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
    """Telegram'dan gelen soruya cevap verir; kayıtlı durumu değiştirmez."""
    try:
        lessons = read_lessons()
    except Exception as e:
        log("HATA:", e)
        notify("Pilates botu", f"Şu an siteye bakamadım: {short_error(e)}", priority=3, tags=("warning",))
        return 1
    if not lessons:
        send_chunks("Boş yerler 📋", "Randevu sayfasında hiç ders görünmüyor (sistem şu an kapalı olabilir).")
        return 0
    answer_request(question, lessons)
    log(f"Soru cevaplandı ({len(lessons)} ders okundu).")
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
