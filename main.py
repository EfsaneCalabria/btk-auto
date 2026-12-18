import sys
import re
import sqlite3
from pathlib import Path
from datetime import datetime

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QTextEdit, QCheckBox, QFrame, QProgressBar, QComboBox
)
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# // Uygulamanın ana klasörü, tarayıcı profili ve SQLite veritabanı yolları tanımlanır - alper kaan
APP_DIR = Path.home() / "BTK_Akademi_AutoPilot"
PROFILE_DIR = APP_DIR / "browser_profile"
DB_PATH = APP_DIR / "progress.db"
APP_DIR.mkdir(parents=True, exist_ok=True)


# // Veritabanı tablosunu oluşturur ve eski sürümlerden kalan sütunları veri kaybetmeden taşır - alper kaan
def init_db():
    """Create the current schema and migrate older local databases without deleting data."""
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson TEXT NOT NULL,
                url TEXT NOT NULL,
                event TEXT NOT NULL,
                created_at TEXT,
                UNIQUE(lesson, url, event)
            )
        """)

        columns = {
            row[1] for row in con.execute("PRAGMA table_info(events)").fetchall()
        }

        
        if "created_at" not in columns:
            con.execute("ALTER TABLE events ADD COLUMN created_at TEXT")
            columns.add("created_at")

        if "created" in columns:
            con.execute("""
                UPDATE events
                SET created_at = COALESCE(created_at, created)
                WHERE created_at IS NULL
            """)

        con.execute("""
            UPDATE events
            SET created_at = ?
            WHERE created_at IS NULL
        """, (datetime.now().isoformat(timespec="seconds"),))


# // Ders tamamlama ve geçiş olaylarını yerel SQLite veritabanına kaydeder - alper kaan
def save_event(lesson, url, event):
    """Write to whichever timestamp columns exist in this user's DB schema."""
    timestamp = datetime.now().isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as con:
        columns = {
            row[1] for row in con.execute("PRAGMA table_info(events)").fetchall()
        }

        names = ["lesson", "url", "event"]
        values = [lesson, url, event]

        if "created" in columns:
            names.append("created")
            values.append(timestamp)
        if "created_at" in columns:
            names.append("created_at")
            values.append(timestamp)

        placeholders = ",".join("?" for _ in names)
        sql = (
            f"INSERT OR IGNORE INTO events({','.join(names)}) "
            f"VALUES({placeholders})"
        )
        con.execute(sql, values)


# // Tarayıcıyı yöneten ve arka planda BTK sekmelerini izleyen iş parçacığı sınıfı - alper kaan
class AutoPilotWorker(QThread):
    log = Signal(str)
    status = Signal(str)
    progress = Signal(int, int)
    done = Signal()

    # // İşçiyi başlangıç ayarları ve seçili oynatma hızıyla hazırlar - alper kaan
    def __init__(self, automatic=True, speed_rate=2.0):
        super().__init__()
        self.automatic = automatic
        self.speed_rate = float(speed_rate)
        self.stop_requested = False
        self.paused = False
        self.context = None
        self.last_page_report = {}
        self.page_state = {}
        self.clicked_transitions = set()
        self.last_active_page = None
        self.completed_icon_sigs = set()
        self.row_debug_state = {}
        self.speed_logged_keys = set()

    # // İşçiyi durdurma bayrağını aktif eder - alper kaan
    def stop(self):
        self.stop_requested = True

    # // İzleme döngüsünü duraklatır veya devam ettirir - alper kaan
    def set_paused(self, value):
        self.paused = value

    # // Saat bilgisiyle arayüzdeki log alanına mesaj gönderir - alper kaan
    def say(self, message):
        self.log.emit(f"[{datetime.now().strftime('%H:%M:%S')}] {message}")

    # // Sayfadaki ders satırlarını, görünürlük durumunu, sınıfını ve ikon imzasını JS ile okur - alper kaan
    @staticmethod
    def get_rows(page):
        # BTK teşhis çıktısında ders başlığı h6[title], gerçek ders satırı ise
        # bu başlığın doğrudan üst DIV'i ve tamamlanma sınıfı "completed".
        js = r"""() => {
          const lessonRe = /^\d+(?:\.\d+)+[_\s.-]+\S/;
          const rows = [];
          const seen = new Set();

          for (const heading of document.querySelectorAll('h6[title]')) {
            const title = (heading.getAttribute('title') || heading.textContent || '')
              .replace(/\s+/g, ' ').trim();
            if (!lessonRe.test(title) || seen.has(title)) continue;

            const row = heading.parentElement;
            if (!row || row.tagName !== 'DIV') continue;

            const rect = row.getBoundingClientRect();
            const style = getComputedStyle(row);
            const visible = rect.width > 0 && rect.height > 0 &&
              style.display !== 'none' && style.visibility !== 'hidden';

            const headingStyle = getComputedStyle(heading);
            const iconPath = row.querySelector('svg path');
            const iconEl = row.querySelector('svg, i');
            const iconSig = iconPath
              ? 'path:' + (iconPath.getAttribute('d') || '').slice(0, 48)
              : (iconEl ? 'el:' + String(iconEl.className?.baseVal ?? iconEl.className ?? '') : '');
            const hasCompletedDescendant = Boolean(
              row.classList.contains('completed') ||
              row.querySelector('[class*="completed"]')
            );

            rows.push({
              title,
              completed: hasCompletedDescendant,
              visible,
              rowClass: String(row.className || ''),
              iconSig,
              headingColor: headingStyle.color,
              rowText: (row.innerText || '').replace(/\s+/g, ' ').trim()
            });
            seen.add(title);
          }
          return rows;
        }"""
        return page.evaluate(js)

    # // Kapalı olan kategori/bölüm başlığını (ör. "7. Proje Maliyet Yönetimi") dersin üst DOM zincirinden bulup açar - alper kaan
    def open_section(self, page, section_num, target_title):
        js = r"""({ secNum, title }) => {
          for (const old of document.querySelectorAll('[data-ap-sec]')) {
            old.removeAttribute('data-ap-sec');
          }

          let lessonHeading = null;
          for (const h of document.querySelectorAll('h6[title]')) {
            if (h.getAttribute('title') === title) {
              lessonHeading = h;
              break;
            }
          }

          const secRe = new RegExp('^\\s*' + secNum + '\\.\\s+\\S');
          const isVisible = (el) => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            const s = getComputedStyle(el);
            return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden';
          };

          let headerEl = null;

          // 1) Öncelik: hedef dersin bağlı olduğu gizli akordeon panelinin görünür başlık kardeşi
          if (lessonHeading) {
            let cur = lessonHeading.parentElement;
            for (let depth = 0; depth < 8 && cur; depth++) {
              const prev = cur.previousElementSibling;
              if (prev && isVisible(prev)) {
                const txt = (prev.textContent || '').replace(/\s+/g, ' ').trim();
                if (secRe.test(txt)) {
                  headerEl = prev;
                  break;
                }
              }
              cur = cur.parentElement;
            }
          }

          // 2) Yedek: sayfadaki "7. ..." başlıklı en küçük görünür element
          if (!headerEl) {
            const candidates = [];
            for (const el of document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,span,div,button')) {
              const txt = (el.textContent || '').replace(/\s+/g, ' ').trim();
              if (!secRe.test(txt) || !isVisible(el)) continue;
              candidates.push({ el, len: txt.length });
            }
            if (candidates.length) {
              candidates.sort((a, b) => a.len - b.len);
              headerEl = candidates[0].el;
            }
          }

          if (!headerEl) return null;
          headerEl.setAttribute('data-ap-sec', '1');
          const icon = headerEl.querySelector('svg, button');
          if (icon) icon.setAttribute('data-ap-sec-icon', '1');
          return (headerEl.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60);
        }"""
        try:
            header_text = page.evaluate(js, {"secNum": str(section_num), "title": target_title})
            if not header_text:
                self.say(f"[Teşhis] {section_num}. kategori başlığı sayfada bulunamadı.")
                return False

            loc = page.locator('[data-ap-sec="1"]').first
            loc.scroll_into_view_if_needed(timeout=3000)
            loc.click(timeout=3000, force=True)
            page.wait_for_timeout(450)

            # Yalnızca hedef ders hâlâ görünür değilse başlık içindeki ok/buton ikonuna tıkla
            still_hidden = page.evaluate("""(title) => {
              for (const h of document.querySelectorAll('h6[title]')) {
                if (h.getAttribute('title') === title) {
                  const r = h.parentElement.getBoundingClientRect();
                  return r.width <= 0 || r.height <= 0;
                }
              }
              return true;
            }""", target_title)
            if still_hidden:
                icon_loc = page.locator('[data-ap-sec-icon="1"]')
                if icon_loc.count() > 0:
                    try:
                        icon_loc.first.click(timeout=2000, force=True)
                    except Exception:
                        pass

            page.evaluate("""() => {
              for (const el of document.querySelectorAll('[data-ap-sec]')) el.removeAttribute('data-ap-sec');
              for (const el of document.querySelectorAll('[data-ap-sec-icon]')) el.removeAttribute('data-ap-sec-icon');
            }""")
            self.say(f"{section_num}. kategori başlığına tıklandı: {header_text}")
            return True
        except Exception as exc:
            self.say(f"[Teşhis] {section_num}. kategori açma hatası: {str(exc)[:120]}")
            return False

    # // Başlığı eşleşen sıradaki ders satırını bulup görünür alana kaydırarak tıklar - alper kaan
    def click_lesson(self, page, title):
        try:
            heading = page.locator("h6[title]").filter(has_text=title)
            # Tam title eşleşmesi seç; metin parçası eşleşmesini önle.
            found = None
            for i in range(page.locator("h6[title]").count()):
                candidate = page.locator("h6[title]").nth(i)
                if candidate.get_attribute("title") == title:
                    found = candidate
                    break

            if found is None:
                return False, "Hedef h6 başlığı sayfada bulunamadı."

            row = found.locator("xpath=..")
            if not row.is_visible():
                match = re.match(r"^\s*(\d+)\.", title)
                if match:
                    sec_num = match.group(1)
                    if self.open_section(page, sec_num, title):
                        page.wait_for_timeout(500)

            if not row.is_visible():
                return False, "Ders satırı görünür değil; ilgili bölüm kapalı olabilir."

            row.scroll_into_view_if_needed(timeout=3000)
            row.click(timeout=5000)
            return True, "Ders satırına normal tıklama gönderildi."
        except PlaywrightTimeoutError:
            return False, "Tıklama zaman aşımına uğradı; satır görünür mü kontrol et."
        except Exception as exc:
            return False, str(exc)[:200]

    # // İzleme sırasında oynatma hızını canlı olarak günceller - alper kaan
    def set_speed_rate(self, rate):
        self.speed_rate = float(rate)
        self.speed_logged_keys.clear()

    # // Sayfa ve tüm iframe'lerdeki video elementlerinin oynatma hızını ayarlar (16x üstü için adım ilerletme uygular) - alper kaan
    def ensure_playback_speed(self, page):
        rate = self.speed_rate
        js = r"""(targetRate) => {
          let changed = 0;
          const nativeRate = Math.min(targetRate, 16);
          const videos = document.querySelectorAll('video');
          for (const v of videos) {
            if (v.defaultPlaybackRate !== nativeRate) {
              v.defaultPlaybackRate = nativeRate;
            }
            if (v.playbackRate !== nativeRate) {
              v.playbackRate = nativeRate;
              changed++;
            }
            if (targetRate > 16 && !v.paused && !v.ended && Number.isFinite(v.duration) && v.duration > 1) {
              const extraStep = (targetRate - 16) * 1.8;
              const nextTime = Math.min(v.duration - 0.5, v.currentTime + extraStep);
              if (nextTime > v.currentTime) {
                v.currentTime = nextTime;
              }
            }
          }
          return { total: videos.length, changed };
        }"""
        for frame in page.frames:
            try:
                res = frame.evaluate(js, rate)
                if res and res.get("changed", 0) > 0:
                    log_key = f"{page.url}|{frame.url}|{rate}"
                    if log_key not in self.speed_logged_keys:
                        self.speed_logged_keys.add(log_key)
                        self.say(f"Video oynatma hızı otomatik {rate:g}x olarak ayarlandı.")
            except Exception:
                continue

    # // Derslerin tamamlanma değişimlerini kontrol eder ve yeni tik oluşunca sonraki derse geçer - alper kaan
    def process_page(self, page, rows):
        url = page.url
        key = url

        for r in rows:
            if r["completed"] and r.get("iconSig"):
                self.completed_icon_sigs.add(r["iconSig"])

        def is_row_completed(row_data):
            if row_data["completed"]:
                return True
            sig = row_data.get("iconSig")
            return bool(sig and sig in self.completed_icon_sigs)

        now = {r["title"]: is_row_completed(r) for r in rows}
        self.progress.emit(sum(now.values()), len(rows))

        if key not in self.page_state:
            self.page_state[key] = now.copy()
            self.row_debug_state[key] = {
                r["title"]: (r.get("rowClass", ""), r.get("iconSig", ""))
                for r in rows
            }
            completed_count = sum(now.values())
            self.say(f"Kurs listesi algılandı: {len(rows)} ders, {completed_count} tamamlanmış.")
            self.status.emit(f"Kurs algılandı — {len(rows)} ders")
            for row in rows[:10]:
                mark = "✓" if now[row["title"]] else "○"
                self.say(f"  {mark} {row['title']}")
            if len(rows) > 10:
                self.say(f"  ... {len(rows)-10} ders daha.")
            self.say("Mevcut tikler başlangıç verisi olarak alındı; yalnızca bundan sonra oluşan yeni tikler işlenecek.")
            return

        previous = self.page_state[key]
        prev_debug = self.row_debug_state.get(key, {})
        changes = []
        for index, row in enumerate(rows):
            title = row["title"]
            completed_now = now[title]
            if previous.get(title) is False and completed_now:
                changes.append((index, row))
            elif not completed_now:
                cur_sig = (row.get("rowClass", ""), row.get("iconSig", ""))
                old_sig = prev_debug.get(title)
                if old_sig is not None and cur_sig != old_sig:
                    self.say(
                        f"[Teşhis] '{title}' değişti ama tamamlanma algılanmadı: "
                        f"class={cur_sig[0]!r}, icon={cur_sig[1]!r}"
                    )

        self.page_state[key] = now.copy()
        self.row_debug_state[key] = {
            r["title"]: (r.get("rowClass", ""), r.get("iconSig", ""))
            for r in rows
        }

        for index, completed_row in changes:
            completed_title = completed_row["title"]
            try:
                save_event(completed_title, url, "BTK completed sınıfı veya tik ikonu yeni oluştu")
            except Exception as db_error:
                self.say(f"Veritabanı kaydı yapılamadı; geçiş denenecek: {db_error}")
            self.say(f"Yeni tamamlanma algılandı: {completed_title}")

            if index + 1 >= len(rows):
                self.say("Bu listede sonraki ders satırı yok.")
                continue

            next_row = rows[index + 1]
            next_title = next_row["title"]
            transition = f"{url}|{completed_title}|{next_title}"

            if transition in self.clicked_transitions:
                continue
            if now.get(next_title):
                self.say(f"Sonraki ders zaten tamamlanmış: {next_title}")
                self.clicked_transitions.add(transition)
                continue
            if not self.automatic:
                self.say(f"Otomatik tıklama kapalı. Sıradaki ders: {next_title}")
                continue

            self.say(f"Sıradaki ders açılmaya çalışılıyor: {next_title}")
            ok, detail = self.click_lesson(page, next_title)
            if ok:
                self.clicked_transitions.add(transition)
                try:
                    save_event(next_title, url, "Sonraki ders satırına tıklama gönderildi")
                except Exception as db_error:
                    self.say(f"Geçiş kaydı yazılamadı: {db_error}")
                self.say(detail)
                self.status.emit(f"Sonraki ders seçildi: {next_title}")
            else:
                self.say("Ders açılamadı: " + detail)
                self.status.emit("Sonraki ders tıklaması başarısız")
            break

    # // Playwright Chromium tarayıcısını açar ve BTK Akademi sekmelerini periyodik olarak tarar - alper kaan
    def run(self):
        try:
            with sync_playwright() as p:
                self.context = p.chromium.launch_persistent_context(
                    str(PROFILE_DIR),
                    headless=False,
                    no_viewport=True,
                    args=["--start-maximized"]
                )

                # Var olan oturum sekmesini gereksiz yere ana sayfaya yönlendirme.
                pages = self.context.pages
                if pages:
                    initial = pages[-1]
                    if not initial.url or initial.url == "about:blank":
                        initial.goto("https://www.btkakademi.gov.tr/", wait_until="domcontentloaded", timeout=60000)
                else:
                    initial = self.context.new_page()
                    initial.goto("https://www.btkakademi.gov.tr/", wait_until="domcontentloaded", timeout=60000)

                self.say("AutoPilot tarayıcısı açıldı. BTK Akademi'ye giriş yapıp kursun ders listesini aç.")
                self.say("Tüm BTK sekmeleri izleniyor; eski sekmeler/URL değişiklikleri de raporlanır.")
                self.status.emit("BTK kurs sayfası bekleniyor")

                while not self.stop_requested:
                    if self.paused:
                        self.msleep(400)
                        continue

                    pages = [pg for pg in self.context.pages if not pg.is_closed()]
                    btk_pages = [pg for pg in pages if "btkakademi.gov.tr" in pg.url]

                    if not btk_pages:
                        current = ", ".join(pg.url[:100] for pg in pages) or "açık sekme yok"
                        self.status.emit("BTK sekmesi bulunamadı")
                        if self.last_page_report.get("none") != current:
                            self.last_page_report["none"] = current
                            self.say("Beklenen sekme bulunamadı. Açık sekmeler: " + current)
                    else:
                        found_course = False
                        for page in btk_pages:
                            page_id = str(id(page))
                            report = page.url
                            if self.last_page_report.get(page_id) != report:
                                self.last_page_report[page_id] = report
                                self.say("BTK sekmesi: " + report)

                            try:
                                if self.speed_rate > 0:
                                    self.ensure_playback_speed(page)
                                rows = self.get_rows(page)
                                if rows:
                                    found_course = True
                                    self.last_active_page = page
                                    self.process_page(page, rows)
                                else:
                                    title = page.title()
                                    sig = page.url + "|" + title
                                    if self.last_page_report.get(page_id + "_empty") != sig:
                                        self.last_page_report[page_id + "_empty"] = sig
                                        self.say(f"Bu sekmede henüz ders listesi bulunamadı: {title}")
                            except Exception as exc:
                                self.say(f"Sekme tarama hatası ({page.url[:80]}): {str(exc)[:150]}")

                        if not found_course:
                            self.status.emit("BTK sekmesi açık — ders listesi henüz algılanmadı")

                    self.msleep(1800)

                self.context.close()
                self.say("Tarayıcı kapatıldı.")
        except Exception as exc:
            self.say("HATA: " + str(exc))
        finally:
            self.status.emit("Durduruldu")
            self.done.emit()


# // Arayüz için hazır renk temaları sözlüğü - alper kaan
THEMES = {
    "Klasik Altın": {
        "bg0": "#080d18", "bg1": "#0e1628", "bg2": "#09111f",
        "header0": "#14213d", "header1": "#1b2b4d", "header2": "#162440",
        "header_border": "#2b416b", "card": "#10192b", "card_border": "#233352",
        "title": "#f6c445", "subtitle": "#9cb2d9", "label": "#7d93ba",
        "accent": "#38bdf8", "green": "#4ade80", "status": "#7dd3fc",
        "btn_start0": "#f6c445", "btn_start1": "#f59e0b", "btn_start_hover": "#ffd15c",
        "log_bg": "#070b14", "log_border": "#1e2c47", "scroll": "#2d4269",
        "check_border": "#3c5480", "check_bg": "#f6c445",
    },
    "Zümrüt": {
        "bg0": "#06120e", "bg1": "#0b1f18", "bg2": "#071510",
        "header0": "#0f2e24", "header1": "#143d2f", "header2": "#103327",
        "header_border": "#1f5e48", "card": "#0b1d17", "card_border": "#1b4436",
        "title": "#34d399", "subtitle": "#8ecdb5", "label": "#6da690",
        "accent": "#2dd4bf", "green": "#4ade80", "status": "#5eead4",
        "btn_start0": "#10b981", "btn_start1": "#059669", "btn_start_hover": "#34d399",
        "log_bg": "#050d0a", "log_border": "#17382c", "scroll": "#235c47",
        "check_border": "#2b6b53", "check_bg": "#34d399",
    },
    "Gece Moru": {
        "bg0": "#0b0816", "bg1": "#140f29", "bg2": "#0d091c",
        "header0": "#1f163d", "header1": "#291d52", "header2": "#211742",
        "header_border": "#463285", "card": "#130e26", "card_border": "#2f2357",
        "title": "#c084fc", "subtitle": "#b6a6db", "label": "#8c7bb5",
        "accent": "#e879f9", "green": "#4ade80", "status": "#d8b4fe",
        "btn_start0": "#a855f7", "btn_start1": "#7e22ce", "btn_start_hover": "#c084fc",
        "log_bg": "#070510", "log_border": "#261c47", "scroll": "#4a368a",
        "check_border": "#523d94", "check_bg": "#c084fc",
    },
    "Kızıl Karbon": {
        "bg0": "#12090c", "bg1": "#1c0e13", "bg2": "#140a0d",
        "header0": "#2e1219", "header1": "#3d1821", "header2": "#30131a",
        "header_border": "#6b2636", "card": "#180d11", "card_border": "#421d27",
        "title": "#fb7185", "subtitle": "#d6a3ad", "label": "#a87681",
        "accent": "#fb923c", "green": "#4ade80", "status": "#fda4af",
        "btn_start0": "#f43f5e", "btn_start1": "#e11d48", "btn_start_hover": "#fb7185",
        "log_bg": "#0c0608", "log_border": "#361820", "scroll": "#6e2a3b",
        "check_border": "#732c3d", "check_bg": "#fb7185",
    },
}


# // Kullanıcı arayüzünü (ayarlar, butonlar ve işlem kayıtları) oluşturan ana pencere sınıfı - alper kaan
class MainWindow(QMainWindow):
    # // Arayüz bileşenlerini, stilleri ve buton sinyallerini kurar - alper kaan
    def __init__(self):
        super().__init__()
        self.setWindowTitle("BTK Akademi AutoPilot")
        self.resize(940, 720)
        self.worker = None

        root = QWidget()
        root.setObjectName("rootWidget")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(14)

        # // Üst hero başlık ve canlı durum rozeti kartı - alper kaan
        header_card = QFrame()
        header_card.setObjectName("headerCard")
        header_layout = QHBoxLayout(header_card)
        header_layout.setContentsMargins(20, 16, 20, 16)

        title_col = QVBoxLayout()
        title_col.setSpacing(4)
        title = QLabel("BTK AKADEMİ AUTOPILOT")
        title.setObjectName("heroTitle")
        subtitle = QLabel(
            "Akıllı tamamlanma algılama • Kapalı kategori açma • Otomatik 2x hız"
        )
        subtitle.setObjectName("heroSubtitle")
        title_col.addWidget(title)
        title_col.addWidget(subtitle)
        header_layout.addLayout(title_col, 1)

        self.badge = QLabel("● HAZIR")
        self.badge.setObjectName("statusBadge")
        self.badge.setAlignment(Qt.AlignCenter)

        theme_box = QHBoxLayout()
        theme_box.setSpacing(8)
        theme_lbl = QLabel("Tema:")
        theme_lbl.setObjectName("statLabel")
        self.theme_combo = QComboBox()
        self.theme_combo.setObjectName("themeCombo")
        self.theme_combo.addItems(list(THEMES.keys()))
        theme_box.addWidget(theme_lbl)
        theme_box.addWidget(self.theme_combo)
        theme_box.addSpacing(8)
        theme_box.addWidget(self.badge)
        header_layout.addLayout(theme_box)
        layout.addWidget(header_card)

        # // Canlı istatistik kartları (İlerleme, Hız Modu, Geçiş Durumu) - alper kaan
        stats_row = QHBoxLayout()
        stats_row.setSpacing(12)

        progress_card = QFrame()
        progress_card.setObjectName("statCard")
        p_layout = QVBoxLayout(progress_card)
        p_layout.setContentsMargins(16, 12, 16, 12)
        p_layout.setSpacing(6)
        p_lbl = QLabel("KURS İLERLEMESİ")
        p_lbl.setObjectName("statLabel")
        self.progress_value = QLabel("0 / 0 Ders (%0)")
        self.progress_value.setObjectName("statValue")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(8)
        p_layout.addWidget(p_lbl)
        p_layout.addWidget(self.progress_value)
        p_layout.addWidget(self.progress_bar)
        stats_row.addWidget(progress_card, 2)

        speed_card = QFrame()
        speed_card.setObjectName("statCard")
        s_layout = QVBoxLayout(speed_card)
        s_layout.setContentsMargins(16, 12, 16, 12)
        s_layout.setSpacing(6)
        s_lbl = QLabel("OYNATMA HIZI")
        s_lbl.setObjectName("statLabel")
        self.speed_value = QLabel("2.0x Aktif")
        self.speed_value.setObjectName("statValueAccent")
        s_layout.addWidget(s_lbl)
        s_layout.addWidget(self.speed_value)
        s_layout.addStretch()
        stats_row.addWidget(speed_card, 1)

        auto_card = QFrame()
        auto_card.setObjectName("statCard")
        a_layout = QVBoxLayout(auto_card)
        a_layout.setContentsMargins(16, 12, 16, 12)
        a_layout.setSpacing(6)
        a_lbl = QLabel("OTOMATİK GEÇİŞ")
        a_lbl.setObjectName("statLabel")
        self.auto_value = QLabel("Açık")
        self.auto_value.setObjectName("statValueGreen")
        a_layout.addWidget(a_lbl)
        a_layout.addWidget(self.auto_value)
        a_layout.addStretch()
        stats_row.addWidget(auto_card, 1)

        layout.addLayout(stats_row)

        # // Ayarlar ve kontrol butonları kartı - alper kaan
        control_card = QFrame()
        control_card.setObjectName("controlCard")
        control_layout = QVBoxLayout(control_card)
        control_layout.setContentsMargins(18, 14, 18, 14)
        control_layout.setSpacing(12)

        checks_row = QHBoxLayout()
        checks_row.setSpacing(20)
        self.auto_check = QCheckBox("Yeni tik algılandığında sıradaki derse otomatik geç")
        self.auto_check.setChecked(True)
        speed_lbl = QLabel("Video Hızı:")
        speed_lbl.setObjectName("statLabel")
        self.speed_combo = QComboBox()
        self.speed_combo.setObjectName("speedCombo")
        for label, rate in [
            ("1x (Normal)", 1.0),
            ("1.5x", 1.5),
            ("2x", 2.0),
            ("3x", 3.0),
            ("5x", 5.0),
            ("10x", 10.0),
            ("16x", 16.0),
            ("20x", 20.0),
            ("30x", 30.0),
            ("50x", 50.0),
        ]:
            self.speed_combo.addItem(label, rate)
        self.speed_combo.setCurrentIndex(2)
        checks_row.addWidget(self.auto_check)
        checks_row.addStretch()
        checks_row.addWidget(speed_lbl)
        checks_row.addWidget(self.speed_combo)
        control_layout.addLayout(checks_row)

        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        self.start_btn = QPushButton("▶  Tarayıcıyı Başlat")
        self.start_btn.setObjectName("startBtn")
        self.pause_btn = QPushButton("⏸  Duraklat")
        self.pause_btn.setObjectName("pauseBtn")
        self.stop_btn = QPushButton("■  Durdur")
        self.stop_btn.setObjectName("stopBtn")
        self.clear_btn = QPushButton("Kayıtları Temizle")
        self.clear_btn.setObjectName("clearBtn")
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        buttons.addWidget(self.start_btn, 2)
        buttons.addWidget(self.pause_btn, 1)
        buttons.addWidget(self.stop_btn, 1)
        buttons.addWidget(self.clear_btn, 0)
        control_layout.addLayout(buttons)

        self.status = QLabel("Durum: Hazır — Tarayıcıyı başlatmak için butona tıklayın")
        self.status.setObjectName("statusLine")
        control_layout.addWidget(self.status)
        layout.addWidget(control_card)

        # // Terminal görünümlü canlı işlem günlüğü kartı - alper kaan
        log_card = QFrame()
        log_card.setObjectName("logCard")
        log_layout = QVBoxLayout(log_card)
        log_layout.setContentsMargins(14, 12, 14, 14)
        log_layout.setSpacing(8)

        log_header = QLabel("CANLI İŞLEM GÜNLÜĞÜ")
        log_header.setObjectName("statLabel")
        log_layout.addWidget(log_header)

        self.output = QTextEdit()
        self.output.setObjectName("logOutput")
        self.output.setReadOnly(True)
        self.output.setPlaceholderText("İşlem kayıtları burada görünecek…")
        log_layout.addWidget(self.output, 1)
        layout.addWidget(log_card, 1)

        note = QLabel(
            "BTK Akademi AutoPilot • Yalnızca tamamlanma işareti oluştuğunda sıradaki derse geçer."
        )
        note.setObjectName("footerNote")
        note.setAlignment(Qt.AlignCenter)
        layout.addWidget(note)

        self.start_btn.clicked.connect(self.start)
        self.pause_btn.clicked.connect(self.toggle_pause)
        self.stop_btn.clicked.connect(self.stop)
        self.clear_btn.clicked.connect(self.output.clear)
        self.auto_check.toggled.connect(self.sync_setting_cards)
        self.speed_combo.currentIndexChanged.connect(self.sync_setting_cards)
        self.theme_combo.currentTextChanged.connect(self.apply_theme)
        self.apply_theme("Klasik Altın")

    # // Seçilen hazır temaya göre tüm pencere stillerini günceller - alper kaan
    def apply_theme(self, theme_name):
        t = THEMES.get(theme_name, THEMES["Klasik Altın"])
        self.setStyleSheet(f"""
            QMainWindow, QWidget#rootWidget {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 {t['bg0']}, stop:0.55 {t['bg1']}, stop:1 {t['bg2']});
                color: #e8eefc;
                font-family: 'Segoe UI', Arial, sans-serif;
            }}
            QFrame#headerCard {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 {t['header0']}, stop:0.6 {t['header1']}, stop:1 {t['header2']});
                border: 1px solid {t['header_border']};
                border-radius: 14px;
            }}
            QLabel#heroTitle {{
                font-size: 23px;
                font-weight: 800;
                letter-spacing: 1px;
                color: {t['title']};
            }}
            QLabel#heroSubtitle {{
                font-size: 12px;
                color: {t['subtitle']};
            }}
            QComboBox#themeCombo, QComboBox#speedCombo {{
                background: {t['card']};
                color: #eef3ff;
                border: 1px solid {t['header_border']};
                border-radius: 8px;
                padding: 5px 10px;
                font-size: 12px;
                font-weight: 600;
                min-width: 115px;
            }}
            QComboBox#themeCombo::drop-down, QComboBox#speedCombo::drop-down {{
                border: none;
                width: 20px;
            }}
            QComboBox#themeCombo QAbstractItemView, QComboBox#speedCombo QAbstractItemView {{
                background: {t['card']};
                color: #eef3ff;
                border: 1px solid {t['header_border']};
                selection-background-color: {t['header1']};
            }}
            QLabel#statusBadge {{
                background: #102a25;
                color: #4ade80;
                border: 1px solid #1f5c49;
                border-radius: 14px;
                padding: 7px 14px;
                font-size: 12px;
                font-weight: 700;
            }}
            QFrame#statCard, QFrame#controlCard, QFrame#logCard {{
                background: {t['card']};
                border: 1px solid {t['card_border']};
                border-radius: 12px;
            }}
            QLabel#statLabel {{
                font-size: 10px;
                font-weight: 700;
                letter-spacing: 1px;
                color: {t['label']};
            }}
            QLabel#statValue {{
                font-size: 16px;
                font-weight: 700;
                color: #f1f5ff;
            }}
            QLabel#statValueAccent {{
                font-size: 16px;
                font-weight: 700;
                color: {t['accent']};
            }}
            QLabel#statValueGreen {{
                font-size: 16px;
                font-weight: 700;
                color: {t['green']};
            }}
            QProgressBar {{
                background: {t['header0']};
                border: none;
                border-radius: 4px;
            }}
            QProgressBar::chunk {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 {t['accent']}, stop:1 {t['green']});
                border-radius: 4px;
            }}
            QCheckBox {{
                font-size: 13px;
                color: #dce6fa;
                spacing: 8px;
            }}
            QCheckBox::indicator {{
                width: 18px;
                height: 18px;
                border-radius: 5px;
                border: 2px solid {t['check_border']};
                background: {t['log_bg']};
            }}
            QCheckBox::indicator:checked {{
                background: {t['check_bg']};
                border-color: {t['check_bg']};
            }}
            QPushButton {{
                border: none;
                border-radius: 9px;
                padding: 11px 16px;
                font-size: 13px;
                font-weight: 700;
            }}
            QPushButton#startBtn {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 {t['btn_start0']}, stop:1 {t['btn_start1']});
                color: #111827;
            }}
            QPushButton#startBtn:hover {{
                background: {t['btn_start_hover']};
            }}
            QPushButton#pauseBtn {{
                background: {t['header1']};
                color: #e2ecff;
                border: 1px solid {t['header_border']};
            }}
            QPushButton#pauseBtn:hover {{
                background: {t['header_border']};
            }}
            QPushButton#stopBtn {{
                background: #4c1d24;
                color: #fecdd3;
                border: 1px solid #882936;
            }}
            QPushButton#stopBtn:hover {{
                background: #6b2530;
            }}
            QPushButton#clearBtn {{
                background: {t['header0']};
                color: {t['subtitle']};
                border: 1px solid {t['card_border']};
            }}
            QPushButton#clearBtn:hover {{
                background: {t['header1']};
            }}
            QPushButton:disabled {{
                background: #1b2436;
                color: #5b6b88;
                border: 1px solid #253047;
            }}
            QLabel#statusLine {{
                font-size: 12px;
                font-weight: 600;
                color: {t['status']};
                padding-top: 2px;
            }}
            QTextEdit#logOutput {{
                background: {t['log_bg']};
                color: #cbd5e1;
                border: 1px solid {t['log_border']};
                border-radius: 8px;
                padding: 10px;
                font-family: 'Consolas', 'Cascadia Code', monospace;
                font-size: 12px;
            }}
            QScrollBar:vertical {{
                background: {t['log_bg']};
                width: 8px;
                border-radius: 4px;
            }}
            QScrollBar::handle:vertical {{
                background: {t['scroll']};
                border-radius: 4px;
                min-height: 24px;
            }}
            QLabel#footerNote {{
                color: {t['label']};
                font-size: 11px;
            }}
        """)

    # // Ayar kutularındaki değişiklikleri üstteki özet kartlara ve çalışan işçiye yansıtır - alper kaan
    def sync_setting_cards(self):
        rate = float(self.speed_combo.currentData() or 2.0)
        self.speed_value.setText("Normal (1.0x)" if rate == 1.0 else f"{rate:g}x Aktif")
        self.auto_value.setText("Açık" if self.auto_check.isChecked() else "Kapalı")
        if self.worker and self.worker.isRunning():
            self.worker.set_speed_rate(rate)

    # // Durum rozetinin metnini ve rengini çalışma durumuna göre günceller - alper kaan
    def set_badge(self, text, bg, fg, border):
        self.badge.setText(text)
        self.badge.setStyleSheet(
            f"background:{bg};color:{fg};border:1px solid {border};"
            "border-radius:14px;padding:7px 14px;font-size:12px;font-weight:700;"
        )

    # // İlerleme çubuğunu ve tamamlanan ders sayacını günceller - alper kaan
    def update_progress(self, completed, total):
        pct = int((completed / total) * 100) if total > 0 else 0
        self.progress_bar.setValue(pct)
        self.progress_value.setText(f"{completed} / {total} Ders (%{pct})")

    # // Seçili ayarlarla arka plan işçisini ve tarayıcıyı başlatır - alper kaan
    def start(self):
        if self.worker and self.worker.isRunning():
            return
        self.worker = AutoPilotWorker(
            self.auto_check.isChecked(),
            float(self.speed_combo.currentData() or 2.0),
        )
        self.worker.log.connect(self.output.append)
        self.worker.status.connect(lambda value: self.status.setText("Durum: " + value))
        self.worker.progress.connect(self.update_progress)
        self.worker.done.connect(self.on_done)
        self.worker.start()
        self.start_btn.setEnabled(False)
        self.pause_btn.setEnabled(True)
        self.stop_btn.setEnabled(True)
        self.pause_btn.setText("⏸  Duraklat")
        self.set_badge("● ÇALIŞIYOR", "#0d2b3e", "#38bdf8", "#1d5b82")

    # // İzlemeyi duraklatır veya kaldığı yerden devam ettirir - alper kaan
    def toggle_pause(self):
        if not self.worker:
            return
        pause_now = self.pause_btn.text().endswith("Duraklat")
        self.worker.set_paused(pause_now)
        self.pause_btn.setText("▶  Devam Et" if pause_now else "⏸  Duraklat")
        self.status.setText("Durum: " + ("Duraklatıldı" if pause_now else "Çalışıyor"))
        if pause_now:
            self.set_badge("● DURAKLATILDI", "#36270c", "#fbbf24", "#785314")
        else:
            self.set_badge("● ÇALIŞIYOR", "#0d2b3e", "#38bdf8", "#1d5b82")

    # // Arka plan işçisine durdurma sinyali gönderir - alper kaan
    def stop(self):
        if self.worker:
            self.worker.stop()
            self.status.setText("Durum: Durduruluyor…")
            self.set_badge("● DURDURULUYOR", "#3b151c", "#fda4af", "#7f2334")

    # // İşçi kapandığında buton durumlarını başlangıç haline döndürür - alper kaan
    def on_done(self):
        self.start_btn.setEnabled(True)
        self.pause_btn.setEnabled(False)
        self.stop_btn.setEnabled(False)
        self.pause_btn.setText("⏸  Duraklat")
        self.set_badge("● HAZIR", "#102a25", "#4ade80", "#1f5c49")

    # // Pencere kapatılırken çalışan arka plan işçisinin güvenli şekilde kapanmasını bekler - alper kaan
    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            self.worker.stop()
            self.worker.wait(5000)
        event.accept()


# // Programın giriş noktası: veritabanını hazırlar ve masaüstü uygulamasını başlatır - alper kaan
if __name__ == "__main__":
    init_db()
    app = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    sys.exit(app.exec())
