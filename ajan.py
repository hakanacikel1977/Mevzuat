import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip_depth = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip_depth += 1
        elif tag.lower() in ("p", "br", "div", "li", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript") and self.skip_depth > 0:
            self.skip_depth -= 1

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self):
        raw = html.unescape("".join(self.parts))
        return re.sub(r"\s+", " ", raw).strip()


class ResmigazeteParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self._in_item = False
        self._depth = 0
        self._in_link = False
        self._href = ""
        self._text = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        cls = attrs_dict.get("class", "")
        if tag.lower() == "div" and not self._in_item and "fihrist-item" in cls.split():
            self._in_item = True
            self._depth = 1
            self._href = ""
            self._text = []
            return
        if self._in_item:
            self._depth += 1
            if tag.lower() == "a" and not self._href:
                self._in_link = True
                self._href = attrs_dict.get("href", "").strip()

    def handle_endtag(self, tag):
        if not self._in_item:
            return
        if tag.lower() == "a" and self._in_link:
            self._in_link = False
            title = re.sub(r"\s+", " ", html.unescape("".join(self._text))).strip()
            title = re.sub(r"^[–—\-]+\s*", "", title).strip()
            if self._href and title:
                url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", self._href)
                self.items.append((title, url))
        self._depth -= 1
        if self._depth <= 0:
            self._in_item = False

    def handle_data(self, data):
        if self._in_item and self._in_link:
            self._text.append(data)


def fetch_bytes(url, timeout=30, retries=2, extra_headers=None):
    headers = {"User-Agent": USER_AGENT}
    if extra_headers:
        headers.update(extra_headers)
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2)
    raise RuntimeError(f"{url} alınamadı: {last_err}")


def decode_html_bytes(data, url):
    if "/eskiler/" in url:
        for enc in ("windows-1254", "utf-8"):
            try:
                return data.decode(enc, errors="replace")
            except Exception:
                pass
    for enc in ("utf-8", "windows-1254"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def clean_summary(text, limit=200):
    text = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def read_interests(path="ilgi_alanlari.txt"):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def read_extra_feeds(path="kaynaklar.txt"):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(xml_bytes, source_name, max_items):
    root = ET.fromstring(xml_bytes)
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    results = []
    for entry in entries[:max_items]:
        title = ""
        link = ""
        pub_date = ""
        desc = ""
        title_el = entry.find("title")
        if title_el is not None and title_el.text:
            title = title_el.text.strip()
        link_el = entry.find("link")
        if link_el is not None:
            link = (link_el.text or link_el.attrib.get("href") or "").strip()
        for tag in ("pubDate", "published", "updated", "dc:date"):
            el = entry.find(tag)
            if el is not None and el.text:
                pub_date = el.text.strip()
                break
        for tag in ("description", "summary", "content"):
            el = entry.find(tag)
            if el is not None and el.text:
                desc = el.text
                break
        if title and link:
            results.append({
                "title": clean_summary(title, 300),
                "url": link,
                "date": pub_date[:30],
                "source": source_name,
                "summary": clean_summary(desc, 200),
            })
    return results


def get_seen_urls(repo, token):
    seen = set()
    if not repo or not token:
        return seen
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = fetch_bytes(url, timeout=30, retries=2, extra_headers=headers)
        issues = json.loads(raw.decode("utf-8", errors="replace"))
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for match in url_pattern.findall(body):
                seen.add(match.rstrip(".,;"))
    except Exception as exc:
        print(f"Önceki issue'lar okunamadı: {exc}", flush=True)
    return seen


def collect_items(interests, extra_feeds, tr_today_str):
    items = []
    statuses = []

    print("Resmî Gazete okunuyor...", flush=True)
    try:
        rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={tr_today_str}"
        rg_html = decode_html_bytes(fetch_bytes(rg_url), rg_url)
        parser = ResmigazeteParser()
        parser.feed(rg_html)
        rg_count = 0
        for title, url in parser.items:
            items.append({
                "title": title,
                "url": url,
                "date": tr_today_str,
                "source": "Resmî Gazete",
                "summary": "",
            })
            rg_count += 1
        print(f"{rg_count} madde alındı", flush=True)
        statuses.append(f"Resmî Gazete: {rg_count} madde")
    except Exception as exc:
        print(f"Resmî Gazete hatası: {exc}", flush=True)
        statuses.append(f"Resmî Gazete: HATA - {exc}")

    print("OGM RSS okunuyor...", flush=True)
    try:
        ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
        ogm_items = parse_rss_items(fetch_bytes(ogm_url), "OGM Duyurular", 15)
        items.extend(ogm_items)
        print(f"{len(ogm_items)} madde alındı", flush=True)
        statuses.append(f"OGM Duyurular: {len(ogm_items)} madde")
    except Exception as exc:
        print(f"OGM RSS hatası: {exc}", flush=True)
        statuses.append(f"OGM Duyurular: HATA - {exc}")

    for interest in interests:
        print(f"Google Haberler aranıyor ({interest})...", flush=True)
        try:
            q = urllib.parse.quote(interest)
            gn_url = (
                f"https://news.google.com/rss/search?q={q}+when:1d"
                "&hl=tr&gl=TR&ceid=TR:tr"
            )
            gn_items = parse_rss_items(fetch_bytes(gn_url), f"Google Haberler ({interest})", 5)
            items.extend(gn_items)
            print(f"{len(gn_items)} madde alındı", flush=True)
            statuses.append(f"Google Haberler [{interest}]: {len(gn_items)} madde")
        except Exception as exc:
            print(f"Google Haberler hatası ({interest}): {exc}", flush=True)
            statuses.append(f"Google Haberler [{interest}]: HATA - {exc}")

    for feed_url in extra_feeds:
        print(f"Ek RSS okunuyor ({feed_url})...", flush=True)
        try:
            feed_items = parse_rss_items(fetch_bytes(feed_url), feed_url, 10)
            items.extend(feed_items)
            print(f"{len(feed_items)} madde alındı", flush=True)
            statuses.append(f"RSS [{feed_url}]: {len(feed_items)} madde")
        except Exception as exc:
            print(f"Ek RSS hatası ({feed_url}): {exc}", flush=True)
            statuses.append(f"RSS [{feed_url}]: HATA - {exc}")

    return items, statuses


def deduplicate_and_cap(items, seen_urls, cap=60):
    unique = []
    seen_local = set()
    for item in items:
        url = item["url"].strip()
        clean_url = url.rstrip(".,;")
        if not url or url in seen_local or clean_url in seen_local:
            continue
        if url in seen_urls or clean_url in seen_urls:
            continue
        seen_local.add(url)
        seen_local.add(clean_url)
        unique.append(item)
        if len(unique) >= cap:
            break
    return unique


def call_gemini_single_model(model, api_key, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates yanıtı")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p)
            if not text.strip():
                raise RuntimeError("Boş metin yanıtı")
            return text
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {exc.code}: {detail}")
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(20)
            else:
                break
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(20)
            else:
                break
    raise RuntimeError(f"{model} hatası: {last_err}")


def call_gemini(api_key, primary_model, fallback_model, prompt):
    try:
        text = call_gemini_single_model(primary_model, api_key, prompt)
        return text, primary_model, None
    except Exception as primary_err:
        if fallback_model and fallback_model != primary_model:
            try:
                text = call_gemini_single_model(fallback_model, api_key, prompt)
                return text, fallback_model, f"Birincil hata ({primary_err}); yedek kullanıldı."
            except Exception as fallback_err:
                return None, fallback_model, f"Birincil: {primary_err} | Yedek: {fallback_err}"
        return None, primary_model, str(primary_err)


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start:idx + 1])
    raise ValueError("JSON dizisi kapatılmamış")


def fetch_page_text(url, limit=1500):
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        text = decode_html_bytes(raw, url)
        extractor = TextExtractor()
        extractor.feed(text)
        return extractor.get_text()[:limit]
    except Exception:
        return ""


def create_github_issue(repo, token, owner, title, body):
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8", errors="replace"))
        return res.get("html_url", "")


def send_email(gmail_addr, app_password, subject, markdown_body, issue_url):
    if not gmail_addr or not app_password:
        print("Gmail ortam değişkenleri eksik; e-posta atlandı.", flush=True)
        return
    clean_password = app_password.replace(" ", "")
    plain_text = markdown_body + (f"\n\nGitHub Issue: {issue_url}" if issue_url else "")

    html_lines = ["<html><body>"]
    for line in markdown_body.splitlines():
        s = line.strip()
        if s.startswith("### "):
            html_lines.append(f"<h3>{html.escape(s[4:])}</h3>")
        elif s.startswith("## "):
            html_lines.append(f"<h2>{html.escape(s[3:])}</h2>")
        elif s:
            escaped = html.escape(s)
            escaped = re.sub(
                r"\[([^\]]+)\]\((https?://[^\)]+)\)",
                r'<a href="\2">\1</a>',
                escaped,
            )
            escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
            html_lines.append(f"<p>{escaped}</p>")
    if issue_url:
        html_lines.append(f'<p><a href="{html.escape(issue_url)}">GitHub Issue Bağlantısı</a></p>')
    html_lines.append("</body></html>")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText("\n".join(html_lines), "html", "utf-8"))

    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, clean_password)
            server.sendmail(gmail_addr, [gmail_addr], msg.as_string())
        print("E-posta gönderildi.", flush=True)
    except Exception as exc:
        print(f"E-posta gönderilemedi: {exc}", flush=True)


def main():
    tr_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=3)))
    tr_today_iso = tr_now.strftime("%Y-%m-%d")
    tr_today_display = tr_now.strftime("%d.%m.%Y")

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    primary_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    fallback_model = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-3.8-flash").strip() or "gemini-3.8-flash"
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "").strip()
    gmail_addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

    interests = read_interests()
    extra_feeds = read_extra_feeds()
    seen_urls = get_seen_urls(repo, token)

    raw_items, statuses = collect_items(interests, extra_feeds, tr_today_iso)
    items = deduplicate_and_cap(raw_items, seen_urls, cap=60)
    print(f"Tekrarlar ayıklandı; {len(items)} madde kaldı.", flush=True)

    status_section = "## Kaynak durumu\n" + "\n".join(f"- {s}" for s in statuses)

    if not items:
        title = f"Günlük bülten - {tr_today_display}"
        body = f"Bugün yeni madde bulunamadı.\n\n{status_section}"
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(gmail_addr, gmail_pass, title, body, issue_url)
        return

    compact_items = [
        {
            "numara": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["summary"],
        }
        for idx, it in enumerate(items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre maddeler arasından seçim yap.\n"
        "Her ilgi alanı için en ilgili en fazla 3 madde seç; toplamda en fazla 10 madde seç.\n"
        "Listede olmayan numara uydurma. Yanıtı YALNIZCA şu JSON dizisi olarak ver:\n"
        '[{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(compact_items, ensure_ascii=False)}"
    )

    print("Gemini seçim yapıyor...", flush=True)
    sel_text, sel_model, sel_err = call_gemini(api_key, primary_model, fallback_model, selection_prompt)
    selected_groups = []
    parse_err = None
    if sel_text:
        try:
            parsed = extract_json_array(sel_text)
            valid_indices = set(range(1, len(items) + 1))
            used_indices = set()
            for entry in parsed:
                if not isinstance(entry, dict):
                    continue
                interest_name = str(entry.get("ilgi_alani", "")).strip()
                nums = []
                for n in entry.get("maddeler") or []:
                    if isinstance(n, int) and n in valid_indices and n not in used_indices:
                        if len(used_indices) < 10 and len(nums) < 3:
                            nums.append(n)
                            used_indices.add(n)
                selected_groups.append({"ilgi_alani": interest_name, "maddeler": nums})
        except Exception as exc:
            parse_err = str(exc)

    if sel_text is None or parse_err:
        err_msg = sel_err or f"JSON ayrıştırılamadı: {parse_err}"
        title = "Gemini'ye ulaşılamadı"
        preview = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']})"
            for it in items[:20]
        )
        body = (
            f"Model: {sel_model}\n"
            f"Hata: {err_msg}\n\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(gmail_addr, gmail_pass, title, body, issue_url)
        return

    time.sleep(5)

    chosen_nums = []
    for g in selected_groups:
        for n in g["maddeler"]:
            if n not in chosen_nums:
                chosen_nums.append(n)

    if not chosen_nums:
        title = f"Günlük bülten - {tr_today_display}"
        body = (
            f"Bugün ilgi alanlarına uygun madde seçilmedi. (Model: {sel_model})\n\n"
            f"{status_section}"
        )
        issue_url = create_github_issue(repo, token, owner, title, body) if repo and token else ""
        send_email(gmail_addr, gmail_pass, title, body, issue_url)
        return

    print(f"{len(chosen_nums)} madde için içerik getiriliyor...", flush=True)
    enriched = {}
    for n in chosen_nums:
        it = items[n - 1]
        page_text = fetch_page_text(it["url"], limit=1500)
        fallback_content = page_text or f"{it['title']} - {it['summary']}".strip()
        enriched[n] = {
            "numara": n,
            "baslik": it["title"],
            "baglanti": it["url"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "icerik": fallback_content,
        }

    summary_payload = []
    for g in selected_groups:
        summary_payload.append({
            "ilgi_alani": g["ilgi_alani"],
            "maddeler": [enriched[n] for n in g["maddeler"] if n in enriched],
        })

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe bir günlük bülten yaz. Bilgi uydurma. "
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim kuralları:\n"
        "- Her ilgi alanı için bir ara başlık kullan (### ...).\n"
        "- Her maddeyi şu biçimde yaz:\n"
        "  *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  2-3 cümlelik Türkçe özet; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"Veri:\n{json.dumps(summary_payload, ensure_ascii=False)}"
    )

    print("Gemini bülten özeti hazırlıyor...", flush=True)
    sum_text, sum_model, sum_err = call_gemini(api_key, primary_model, fallback_model, summary_prompt)

    title = f"Günlük bülten - {tr_today_display}"
    if not sum_text:
        preview = "\n".join(
            f"- {it['title']} ({it['source']}, {it['date']})"
            for it in items[:20]
        )
        body = (
            f"Özet aşamasında Gemini'ye ulaşılamadı. (Model: {sum_model}, Hata: {sum_err})\n\n"
            f"{status_section}\n\n"
            f"## Toplanan başlıklar (en fazla 20)\n{preview}"
        )
    else:
        meta_note = f"_Kullanılan modeller: seçim={sel_model}, özet={sum_model}_"
        if sum_err:
            meta_note += f" _(Not: {sum_err})_"
        body = f"{sum_text.strip()}\n\n{meta_note}\n\n{status_section}"

    issue_url = ""
    if repo and token:
        print("GitHub issue açılıyor...", flush=True)
        issue_url = create_github_issue(repo, token, owner, title, body)
        print(f"Issue oluşturuldu: {issue_url}", flush=True)

    send_email(gmail_addr, gmail_pass, title, body, issue_url)


if __name__ == "__main__":
    main()
