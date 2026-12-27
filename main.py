from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, HttpUrl
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse, unquote
import requests, io, zipfile, re, os
from collections import deque

app = FastAPI(title="Minhaji Grade 7 Downloader")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], allow_credentials=False,
    allow_methods=["GET", "POST"], allow_headers=["*"]
)

GRADE_URL = "https://www.minhaji.net/lesson/8/الصف-السابع"
ALLOWED_HOSTS = {"minhaji.net", "www.minhaji.net", "app.minhaji.net"}
MAX_PAGES = 180
MAX_FILES = 500
MAX_FILE_BYTES = 35 * 1024 * 1024
TIMEOUT = 18
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Grade7ResourceCollector/1.0)"}

SUBJECTS = [
    "اللغة العربية", "العربية لغتي", "اللغة الإنجليزية", "الرياضيات", "العلوم",
    "التربية الإسلامية", "الدراسات الاجتماعية", "الثقافة المالية",
    "المهارات الرقمية", "التربية المهنية", "التربية الفنية", "التربية الرياضية"
]
TERMS = ["الفصل الأول", "الفصل الثاني"]
FILE_HINTS = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".zip", ".rar")
FILE_PATH_HINTS = ("/download/", "/export/", "/printlesson/", "/attachment/", "/file/")

class ScanRequest(BaseModel):
    subjects: list[str] = SUBJECTS
    terms: list[str] = TERMS

class ZipRequest(BaseModel):
    urls: list[HttpUrl]
    names: list[str] = []

def safe_url(url: str) -> bool:
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in ALLOWED_HOSTS

def page_text(soup):
    return " ".join(soup.get_text(" ", strip=True).split())

def looks_like_file(url, text=""):
    path = urlparse(url).path.lower()
    return path.endswith(FILE_HINTS) or any(x in path for x in FILE_PATH_HINTS)

def filename_from_response(url, response, fallback):
    cd = response.headers.get("content-disposition", "")
    m = re.search(r'filename\*=UTF-8\'\'([^;]+)|filename="?([^";]+)', cd, re.I)
    if m:
        from urllib.parse import unquote
        return unquote(m.group(1) or m.group(2))
    name = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    if name and "." in name:
        return re.sub(r'[\\/:*?"<>|]+', "_", name)
    return re.sub(r'[\\/:*?"<>|]+', "_", fallback or "resource.bin")
@app.get("/")
def home():
    return FileResponse("index.html")

@app.get("/manifest.json")
def manifest():
    return FileResponse("manifest.json")

@app.get("/sw.js")
def service_worker():
    return FileResponse(
        "sw.js",
        media_type="application/javascript"
    )
@app.get("/api/health")
def health():
    return {"ok": True, "service": "Minhaji Grade 7 Downloader"}

@app.post("/api/scan")
def scan(req: ScanRequest):
    selected = [s for s in req.subjects if s in SUBJECTS]
    selected_terms = [t for t in req.terms if t in TERMS]
    if not selected or not selected_terms:
        raise HTTPException(400, "اختر مادة وفصلاً دراسياً واحداً على الأقل.")

    session = requests.Session()
    session.headers.update(HEADERS)
    try:
        r = session.get(GRADE_URL, timeout=TIMEOUT)
        r.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(502, f"تعذر الوصول إلى منهاجي: {e}")

    soup = BeautifulSoup(r.text, "html.parser")
    subject_links = []
    for a in soup.find_all("a", href=True):
        label = a.get_text(" ", strip=True)
        href = urljoin(GRADE_URL, a["href"])
        if any(s in label for s in selected) and safe_url(href):
            subject_links.append((label, href))

    found = {}
    visited = set()
    queue = deque((url, label, 0) for label, url in subject_links)

    while queue and len(visited) < MAX_PAGES and len(found) < MAX_FILES:
        url, subject_label, depth = queue.popleft()
        if url in visited or not safe_url(url):
            continue
        visited.add(url)
        try:
            page = session.get(url, timeout=TIMEOUT)
            page.raise_for_status()
            content_type = page.headers.get("content-type", "").lower()
        except requests.RequestException:
            continue

        if "text/html" not in content_type:
            if looks_like_file(url):
                found[url] = {"url": url, "title": subject_label, "subject": subject_label, "term": ""}
            continue

        doc = BeautifulSoup(page.text, "html.parser")
        text = page_text(doc)
        term_match = next((t for t in TERMS if t in text), "")
        subject_match = next((s for s in selected if s in text or (s == "اللغة العربية" and "العربية لغتي" in text)), subject_label)

        for a in doc.find_all("a", href=True):
            href = urljoin(url, a["href"].strip())
            label = a.get_text(" ", strip=True) or a.get("title", "")
            if not safe_url(href) or href in visited:
                continue
            if looks_like_file(href, label):
                # Restrict file records to selected subject and semester pages.
                context = (label + " " + text[:5000] + " " + url).lower()
                term_ok = not term_match or term_match in selected_terms
                subject_ok = any(s in context for s in selected) or any(s in subject_label for s in selected)
                if term_ok and subject_ok:
                    found[href] = {
                        "url": href, "title": label or "ملف مرفق",
                        "subject": subject_match, "term": term_match
                    }
            elif depth < 3 and "/lesson/" in urlparse(href).path:
                queue.append((href, subject_label, depth + 1))

    return {
        "count": len(found),
        "pages_checked": len(visited),
        "files": list(found.values()),
        "notice": "هذه نتائج الفحص الآلي للصفحات العامة التي أمكن الوصول إليها؛ قد لا تشمل كل ملفات الموقع."
    }

@app.post("/api/download-zip")
def download_zip(req: ZipRequest):
    if not req.urls or len(req.urls) > MAX_FILES:
        raise HTTPException(400, "قائمة الملفات غير صالحة.")
    if req.names and len(req.names) != len(req.urls):
        raise HTTPException(400, "عدد أسماء الملفات لا يطابق عدد الروابط.")

    memory = io.BytesIO()
    session = requests.Session()
    session.headers.update(HEADERS)
    downloaded = 0
    with zipfile.ZipFile(memory, "w", zipfile.ZIP_DEFLATED) as zf:
        for i, item in enumerate(req.urls):
            url = str(item)
            if not safe_url(url):
                continue
            try:
                with session.get(url, timeout=TIMEOUT, stream=True) as r:
                    r.raise_for_status()
                    chunks, size = [], 0
                    for chunk in r.iter_content(1024 * 128):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_FILE_BYTES:
                            chunks = []
                            break
                        chunks.append(chunk)
                    if not chunks:
                        continue
                    fallback = req.names[i] if req.names else f"file_{i+1}"
                    name = filename_from_response(url, r, fallback)
                    # Keep archive entries unique.
                    base, ext = os.path.splitext(name)
                    candidate, n = name, 1
                    while candidate in zf.namelist():
                        candidate = f"{base}_{n}{ext}"
                        n += 1
                    zf.writestr(candidate, b"".join(chunks))
                    downloaded += 1
            except requests.RequestException:
                continue
    if not downloaded:
        raise HTTPException(502, "لم يتم تنزيل أي ملف. قد تكون الروابط غير متاحة أو تتطلب صلاحية.")
    memory.seek(0)
    return StreamingResponse(
        memory, media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="minhaji_grade7_files.zip"'}
    )
