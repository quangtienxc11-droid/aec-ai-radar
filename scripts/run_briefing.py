import html
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urljoin
import feedparser
import requests
from google import genai
from google.genai import types

# Đường dẫn file dữ liệu
ROOT_DIR = Path(__file__).resolve().parent.parent
SEEN_FILE = ROOT_DIR / "data" / "seen_urls.json"
ARCHIVE_FILE = ROOT_DIR / "docs" / "data" / "archive.json"

VN_TZ = timezone(timedelta(hours=7))
TODAY_STR = datetime.now(VN_TZ).strftime("%Y-%m-%d")

USER_AGENT = "Mozilla/5.0 (compatible; AEC-AI-Radar/2.1; +https://github.com/quangtienxc11-droid/aec-ai-radar)"

BADGE_KEYWORDS = (
    "shields.io",
    "badge",
    "trendshift.io",
    "star-history",
    "contrib.rocks",
    "komarev.com",
    "codecov.io",
    "coveralls.io",
    "github.com/workflows",
    "/actions/workflows/",
    "buymeacoffee",
    "ko-fi.com",
    "patreon.com",
    "opencollective",
    "sponsor",
    "skills.sh/b/",
)

VALID_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

AI_KEYWORDS = (
    "ai", "artificial intelligence", "generative", "comfyui", "llm", "vlm",
    "mcp", "agent", "skill", "plugin", "addon", "workflow", "diffusion",
    "archviz", "interior", "floorplan", "floor plan", "blender", "sketchup",
    "rhino", "grasshopper", "render", "visualization", "fit-out", "fitout",
    "fit-out", "fitout", "smart building", "smart home", "prefab", "modular",
    "3d print", "new material", "innovation", "contractor",
    "lighting design", "interior lighting", "acoustic", "cnc", "woodworking",
    "millwork", "green material", "sustainable material",
    "trí tuệ nhân tạo", "ai tạo sinh", "tự động hóa", "diễn họa", "nội thất",
    "kiến trúc", "thi công", "vật liệu mới", "vật liệu xanh", "xu hướng thiết kế",
    "nhà thông minh", "ánh sáng nội thất", "chiếu sáng", "gỗ công nghiệp",
    "âm học", "tiêu âm", "cách âm", "nhà thầu fit-out",
)

BIM_KEYWORDS = (
    "bim", "openbim", "ifc", "revit", "autocad", "archicad", "navisworks",
    "tekla", "bentley", "autodesk", "digital twin", "cde", "scan-to-bim",
    "point cloud", "contech", "construction tech", "modular", "prefab",
    "3d printing", "robot", "mô hình thông tin công trình", "chuyển đổi số",
    "quản lý dự án", "công nghệ xây dựng", "bản sao số",
)

# Từ khóa loại trừ nhiễu (kiến trúc phần mềm IT & tin tài chính/bất động sản trùng tên BIM/IFC)
NOISE_BLACKLIST = (
    "software architecture", "system architecture", "microservices",
    "clean architecture", "hexagonal architecture", "cloud architecture",
    "kubernetes", "docker compose", "c4 model", "backend architecture",
    "bim group", "bim land", "ironman", "park hyatt", "ifc hanoi",
    "pgbank", "tổ chức tài chính quốc tế", "chứng khoán", "lãi suất",
)


def load_json(path: Path, default):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def github_headers(accept: str = "application/vnd.github+json") -> dict:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.getenv('GITHUB_TOKEN')}"
    return headers


def strip_html_tags(text: str) -> str:
    clean = re.sub(r"<script[^>]*>.*?</script>", " ", text, flags=re.S | re.I)
    clean = re.sub(r"<style[^>]*>.*?</style>", " ", clean, flags=re.S | re.I)
    clean = re.sub(r"<[^>]+>", " ", clean)
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def is_valid_illustration_url(url: str) -> bool:
    low = url.lower()
    if any(b in low for b in BADGE_KEYWORDS):
        return False
    path_part = low.split("?")[0].split("#")[0]
    if path_part.endswith(".svg"):
        return False
    if any(path_part.endswith(ext) for ext in VALID_IMG_EXTS):
        return True
    if "github.com/user-attachments/assets/" in low or "githubusercontent.com/" in low:
        return True
    return False


def extract_rss_image(entry) -> str:
    """Trích xuất ảnh đại diện từ một entry RSS (media_content, enclosure, hoặc thẻ img)."""
    for media in getattr(entry, "media_content", []) or []:
        url = media.get("url", "")
        if url and not url.lower().endswith(".svg"):
            return url
    for media in getattr(entry, "media_thumbnail", []) or []:
        url = media.get("url", "")
        if url and not url.lower().endswith(".svg"):
            return url
    for enc in getattr(entry, "enclosures", []) or []:
        url = enc.get("href") or enc.get("url") or ""
        if url and ("image" in (enc.get("type") or "image") or url.lower().endswith(VALID_IMG_EXTS)):
            return url

    html_blobs = []
    if getattr(entry, "summary", None):
        html_blobs.append(entry.summary)
    for c in getattr(entry, "content", []) or []:
        if isinstance(c, dict) and c.get("value"):
            html_blobs.append(c["value"])
    for blob in html_blobs:
        m = re.search(r'<img[^>]+src=["\']([^"\']+)["\']', blob, flags=re.I)
        if m:
            src = html.unescape(m.group(1)).strip()
            if src.startswith("http") and not src.lower().endswith(".svg"):
                return src
    return ""


def fetch_og_image(url: str) -> str:
    """Lấy ảnh bìa og:image / twitter:image từ trang bài báo nếu RSS không có sẵn ảnh."""
    if not url or "news.google.com" in url:
        return ""
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=8)
        if resp.status_code != 200 or "text/html" not in (resp.headers.get("Content-Type") or ""):
            return ""
        head_html = resp.text[:30000]
        patterns = [
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        ]
        for pat in patterns:
            m = re.search(pat, head_html, flags=re.I)
            if m:
                img = html.unescape(m.group(1)).strip()
                if img.startswith("//"):
                    img = "https:" + img
                elif img.startswith("/"):
                    img = urljoin(resp.url, img)
                if img.startswith("http") and not img.lower().endswith(".svg"):
                    return img
    except Exception:
        pass
    return ""


def enrich_github_repo(full_name: str, homepage: str = "") -> tuple[str, str, str]:
    """Lấy đoạn tóm tắt README và ảnh/GIF minh họa thực tế từ GitHub repo."""
    fallback_img = f"https://opengraph.githubassets.com/1/{full_name}"
    readme_excerpt = ""
    best_img = ""

    try:
        resp = requests.get(
            f"https://api.github.com/repos/{full_name}/readme",
            headers=github_headers("application/vnd.github.html+json"),
            timeout=12,
        )
        if resp.status_code == 200:
            readme_html = resp.text
            readme_excerpt = strip_html_tags(readme_html)[:1400]

            img_srcs = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', readme_html, flags=re.I)
            for raw_src in img_srcs:
                src = html.unescape(raw_src).strip()
                if not src or src.startswith("data:"):
                    continue
                if not src.startswith(("http://", "https://")):
                    src = f"https://raw.githubusercontent.com/{full_name}/HEAD/" + src.lstrip("./")
                if "github.com/" in src and "/blob/" in src:
                    src = src.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")
                if is_valid_illustration_url(src):
                    best_img = src
                    break
    except Exception as e:
        print(f"[WARN] Không đọc được README của {full_name}: {e}")

    return readme_excerpt, (best_img or fallback_img), (homepage or "")


def extract_arxiv_id(url: str) -> str:
    m = re.search(r"(\d{4}\.\d{4,5})(?:v\d+)?", url)
    return m.group(1) if m else ""


def resolve_paper_image_and_links(url: str, summary: str = "", preset_thumb: str = "") -> tuple[str, str]:
    """Tìm hình minh họa (Figure 1 / Thumbnail) và link PDF/Project Page cho bài báo arXiv hoặc Hugging Face."""
    arxiv_id = extract_arxiv_id(url)
    pdf_or_demo = ""

    proj_match = re.search(r"https?://[^\s)\]>\"']+", summary or "")
    if proj_match:
        candidate = proj_match.group(0).rstrip(".,;")
        if "arxiv.org" not in candidate:
            pdf_or_demo = candidate

    if not pdf_or_demo and arxiv_id:
        pdf_or_demo = f"https://arxiv.org/pdf/{arxiv_id}"

    if preset_thumb:
        return preset_thumb, pdf_or_demo

    if not arxiv_id:
        return "", pdf_or_demo

    hf_thumb = f"https://cdn-thumbnails.huggingface.co/social-thumbnails/papers/{arxiv_id}.png"
    try:
        r = requests.head(hf_thumb, headers={"User-Agent": USER_AGENT}, timeout=8, allow_redirects=True)
        if r.status_code == 200 and "image" in (r.headers.get("Content-Type") or ""):
            return hf_thumb, pdf_or_demo
    except Exception:
        pass

    try:
        html_url = f"https://arxiv.org/html/{arxiv_id}"
        r = requests.get(html_url, headers={"User-Agent": USER_AGENT}, timeout=12)
        if r.status_code == 200 and "text/html" in (r.headers.get("Content-Type") or ""):
            base_url = r.url
            figures = re.findall(r"<figure[^>]*>.*?</figure>", r.text, flags=re.S | re.I)
            candidates = []
            for fig in figures[:6]:
                candidates.extend(re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', fig, flags=re.I))
            if not candidates:
                candidates = re.findall(r'<img[^>]+src=["\']([^"\']+)["\']', r.text, flags=re.I)[:8]

            for src in candidates:
                low = src.lower()
                if src.startswith("data:") or any(k in low for k in ("logo", "icon", "arxiv", "orcid", "license", ".svg")):
                    continue
                full_img = urljoin(base_url if base_url.endswith("/") else base_url + "/", src)
                check = requests.head(full_img, headers={"User-Agent": USER_AGENT}, timeout=6, allow_redirects=True)
                if check.status_code != 200:
                    full_img = urljoin(base_url, src)
                    check = requests.head(full_img, headers={"User-Agent": USER_AGENT}, timeout=6, allow_redirects=True)
                if check.status_code == 200 and "image" in (check.headers.get("Content-Type") or ""):
                    return full_img, pdf_or_demo
    except Exception as e:
        print(f"[WARN] Không lấy được ảnh arXiv HTML cho {arxiv_id}: {e}")

    return "", pdf_or_demo


def normalize_url(url: str) -> str:
    """Chuẩn hóa URL (bỏ utm/tracking params và dấu / cuối) để chống trùng lặp chính xác."""
    if not url:
        return ""
    clean = url.strip().rstrip("/")
    clean = re.sub(r"[?&](utm_[^=]+|oc)=[^&]*", "", clean)
    return clean.rstrip("?&")


def normalize_title_key(title: str) -> str:
    """Chuẩn hóa tiêu đề/tên công cụ để phát hiện bài trùng nội dung dù khác nguồn hoặc khác URL."""
    if not title:
        return ""
    low = title.lower().strip()
    # Lấy phần tên chính trước dấu phân cách dài nếu là tên paper/tool (vd: "Topo-GS: ...")
    head = re.split(r"\s*[—–:]\s*", low, maxsplit=1)[0].strip()
    target = head if len(head) >= 6 else low
    return re.sub(r"[^a-z0-9àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]+", "", target)


def is_noisy_item(title: str, summary: str = "") -> bool:
    """Loại bỏ tin nhiễu: kiến trúc phần mềm IT hoặc tin tài chính/BĐS trùng tên BIM/IFC."""
    text = f"{title} {summary}".lower()
    return any(bad in text for bad in NOISE_BLACKLIST)


def has_practical_product_or_code(text: str) -> bool:
    """Kiểm tra bài báo có đề cập sản phẩm, mã nguồn, demo hoặc công cụ thực tế không."""
    low = text.lower()
    practical_signals = (
        "github.com", "huggingface.co/spaces", "project page", "demo",
        "open-source", "open source", "source code", "code available",
        "plugin", "addon", "add-on", "tool", "application", "app",
        "software", "workflow", "comfyui", "blender", "revit", "autocad",
        "sketchup", "rhino", "grasshopper", "product", "interactive",
    )
    return any(sig in low for sig in practical_signals)


def fetch_github_repos() -> list[dict]:
    """Lấy repo, plugin, skill, ứng dụng nổi bật trong 30 ngày qua cho Kiến trúc, Nội thất, Xây dựng & BIM."""
    since_date = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    queries = [
        ("AI", f'(interior OR floorplan OR "floor plan" OR archviz OR "architectural design") (AI OR ComfyUI OR Blender OR SketchUp OR Rhino OR app) pushed:>{since_date}'),
        ("AI", f'(Blender OR SketchUp OR Rhino OR Grasshopper OR AutoCAD OR 3dsMax) (AI OR plugin OR addon OR MCP OR agent OR render) pushed:>{since_date}'),
        ("AI", f'(MCP OR skill OR agent OR workflow OR claude OR cursor) (CAD OR BIM OR Revit OR Blender OR AutoCAD OR architecture OR construction OR floorplan) pushed:>{since_date}'),
        ("AI", f'(construction OR "quantity takeoff" OR BOQ OR blueprint OR "engineering drawing") (AI OR LLM OR OCR OR agent OR app) pushed:>{since_date}'),
        ("BIM", f"(Revit OR BIM OR IFC OR openBIM OR pyRevit OR IfcOpenShell OR FreeCAD) pushed:>{since_date}"),
    ]

    items = []
    for topic_hint, q in queries:
        try:
            resp = requests.get(
                "https://api.github.com/search/repositories",
                params={"q": q, "sort": "stars", "order": "desc", "per_page": 15},
                headers=github_headers(),
                timeout=15,
            )
            resp.raise_for_status()
            for repo in resp.json().get("items", []):
                topics = ", ".join(repo.get("topics") or [])
                desc = repo.get("description") or "Không có mô tả ngắn"
                if is_noisy_item(f"{repo['full_name']} {topics}", desc):
                    continue
                lang = repo.get("language") or "N/A"
                homepage = (repo.get("homepage") or "").strip()
                items.append({
                    "topic_hint": topic_hint,
                    "region": "Quốc tế",
                    "source": "GitHub",
                    "title": repo["full_name"],
                    "url": repo["html_url"],
                    "homepage": homepage if homepage.startswith("http") else "",
                    "stars": repo["stargazers_count"],
                    "summary": f"Stars: {repo['stargazers_count']} | Ngôn ngữ: {lang} | Topics: {topics} | Mô tả: {desc}",
                })
        except Exception as e:
            print(f"[WARN] GitHub query lỗi ({q}): {e}")
    return items


def fetch_huggingface_spaces() -> list[dict]:
    """Lấy các ứng dụng / demo AI chạy thử được ngay trên Hugging Face Spaces về Kiến trúc, Nội thất, 3D phòng, CAD."""
    space_queries = ["interior", "architecture", "floorplan", "room", "archviz", "cad", "furniture"]
    items = []
    seen_ids = set()
    for kw in space_queries:
        try:
            resp = requests.get(
                "https://huggingface.co/api/spaces",
                params={"search": kw, "sort": "likes", "direction": "-1", "limit": 8},
                headers={"User-Agent": USER_AGENT},
                timeout=12,
            )
            resp.raise_for_status()
            for sp in resp.json():
                sp_id = sp.get("id", "")
                if not sp_id or sp_id in seen_ids:
                    continue
                card = sp.get("cardData") or {}
                title = card.get("title") or sp_id
                desc = card.get("short_description") or f"Hugging Face Space ({kw}): {sp_id}"
                if is_noisy_item(title, desc):
                    continue
                seen_ids.add(sp_id)
                items.append({
                    "topic_hint": "AI",
                    "region": "Quốc tế",
                    "source": "Hugging Face Spaces",
                    "title": title,
                    "url": f"https://huggingface.co/spaces/{sp_id}",
                    "homepage": f"https://huggingface.co/spaces/{sp_id}",
                    "stars": sp.get("likes"),
                    "summary": f"Likes: {sp.get('likes', 0)} | SDK: {sp.get('sdk', 'Gradio/Streamlit')} | Mô tả: {desc}",
                })
        except Exception as e:
            print(f"[WARN] Hugging Face Spaces lỗi ({kw}): {e}")
    return items


def fetch_arxiv_papers() -> list[dict]:
    """Lấy bài báo từ arXiv cs.CV và cs.GR nhưng lọc chặt theo hướng thực dụng (AEC/Nội thất/CAD & có code/demo/sản phẩm)."""
    feeds = [
        "https://rss.arxiv.org/rss/cs.CV",
        "https://rss.arxiv.org/rss/cs.GR",
    ]
    aec_keywords = (
        "architectural", "architecture", "interior", "floorplan", "floor plan",
        "room layout", "building design", "bim", "ifc", "cad", "furniture",
        "construction", "archviz", "urban design",
    )
    items = []
    for url in feeds:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:45]:
                title = entry.title.replace("\n", " ").strip()
                raw_summary = strip_html_tags(entry.summary.replace("\n", " "))
                raw_summary = re.sub(r"^arXiv:\S+\s+Announce Type:\s+\S+\s+Abstract:\s*", "", raw_summary)
                text = f"{title} {raw_summary}"
                if is_noisy_item(title, raw_summary):
                    continue
                if any(kw in text.lower() for kw in aec_keywords) and has_practical_product_or_code(text):
                    items.append({
                        "topic_hint": "AI",
                        "region": "Quốc tế",
                        "source": "arXiv",
                        "title": title,
                        "url": entry.link,
                        "summary": raw_summary[:1500],
                    })
        except Exception as e:
            print(f"[WARN] arXiv lỗi ({url}): {e}")
    return items


def fetch_huggingface_papers() -> list[dict]:
    """Lấy Daily Papers từ Hugging Face có liên quan Kiến trúc/Nội thất/CAD/Xây dựng và có mã nguồn/demo/sản phẩm."""
    aec_keywords = (
        "architectural", "architecture", "interior", "floorplan", "floor plan",
        "room", "building", "bim", "ifc", "cad", "furniture", "construction", "archviz",
    )
    items = []
    try:
        resp = requests.get(
            "https://huggingface.co/api/daily_papers",
            headers={"User-Agent": USER_AGENT},
            timeout=15,
        )
        resp.raise_for_status()
        for entry in resp.json()[:25]:
            paper = entry.get("paper", {})
            paper_id = paper.get("id", "")
            title = paper.get("title") or entry.get("title") or ""
            summary = (paper.get("summary") or entry.get("summary") or "").replace("\n", " ").strip()[:1500]
            text = f"{title} {summary}"
            if is_noisy_item(title, summary):
                continue
            if any(kw in text.lower() for kw in aec_keywords) and has_practical_product_or_code(text):
                items.append({
                    "topic_hint": "AI",
                    "region": "Quốc tế",
                    "source": "Hugging Face",
                    "title": title,
                    "url": f"https://huggingface.co/papers/{paper_id}" if paper_id else "",
                    "thumbnail": entry.get("thumbnail") or "",
                    "summary": summary,
                })
    except Exception as e:
        print(f"[WARN] Hugging Face lỗi: {e}")
    return items


def fetch_aec_magazines() -> list[dict]:
    """Lấy tin tức chuyên ngành từ các tạp chí công nghệ xây dựng & kiến trúc lớn (Quốc tế & Việt Nam)."""
    magazine_feeds = [
        ("AEC Magazine", "Quốc tế", "https://aecmag.com/feed/", False),
        ("Parametric Architecture", "Quốc tế", "https://parametric-architecture.com/feed/", False),
        ("ArchDaily", "Quốc tế", "https://www.archdaily.com/feed", True),
        ("Dezeen", "Quốc tế", "https://www.dezeen.com/feed/", True),
        ("Archinect", "Quốc tế", "https://archinect.com/feed/news.xml", True),
        ("Construction Dive", "Quốc tế", "https://www.constructiondive.com/feeds/news/", True),
        ("Tạp chí Kiến trúc", "Việt Nam", "https://www.tapchikientruc.com.vn/feed", True),
        ("Báo Xây dựng", "Việt Nam", "https://baoxaydung.com.vn/rss/home.rss", True),
    ]

    items = []
    for source_name, region, feed_url, require_kw in magazine_feeds:
        try:
            resp = requests.get(feed_url, headers={"User-Agent": USER_AGENT}, timeout=12)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:25]:
                title = (entry.title or "").replace("\n", " ").strip()
                raw_summary = strip_html_tags(
                    getattr(entry, "summary", "") or getattr(entry, "description", "")
                )
                if is_noisy_item(title, raw_summary):
                    continue
                text_low = f"{title} {raw_summary}".lower()

                is_ai = any(k in text_low for k in AI_KEYWORDS)
                is_bim = any(k in text_low for k in BIM_KEYWORDS)
                if require_kw and not (is_ai or is_bim):
                    continue

                topic_hint = "BIM" if (is_bim and not is_ai) else ("BIM" if source_name in ("AEC Magazine", "Construction Dive") and is_bim else "AI")
                img_url = extract_rss_image(entry)
                items.append({
                    "topic_hint": topic_hint,
                    "region": region,
                    "source": source_name,
                    "title": title,
                    "url": entry.link,
                    "image_url": img_url,
                    "summary": raw_summary[:1500] or title,
                })
        except Exception as e:
            print(f"[WARN] Tạp chí {source_name} lỗi: {e}")

    return items


def fetch_google_news_aec() -> list[dict]:
    """Lấy tin tức nổi bật trong 30 ngày qua trên Google News RSS cho Xu hướng AI/Công nghệ Kiến trúc-Nội thất & BIM."""
    queries = [
        (
            "BIM",
            "Việt Nam",
            '("Mô hình thông tin công trình" OR "chuyển đổi số xây dựng" OR "Revit" OR "openBIM" OR ("BIM" (xây dựng OR thiết kế OR "Bộ Xây dựng" OR "hạ tầng" OR "kỹ sư"))) -"BIM Group" -"BIM Land" -"Park Hyatt" -"IRONMAN" -"IFC Hanoi" -"PGBank" when:30d',
            "vi",
            "VN",
            "VN:vi",
        ),
        (
            "AI",
            "Việt Nam",
            '(("công nghệ thi công" OR "vật liệu mới" OR "xu hướng thiết kế") ("nội thất" OR "kiến trúc" OR "xây dựng")) when:30d',
            "vi",
            "VN",
            "VN:vi",
        ),
        (
            "AI",
            "Việt Nam",
            '(("ứng dụng AI" OR "trí tuệ nhân tạo" OR "công nghệ mới") ("thiết kế nội thất" OR "kiến trúc" OR "nhà thầu" OR "thi công" OR "diễn họa")) when:30d',
            "vi",
            "VN",
            "VN:vi",
        ),
        (
            "AI",
            "Việt Nam",
            '("ánh sáng nội thất" OR "gỗ công nghiệp" OR "CNC nội thất" OR "smart home" OR "nhà thông minh" OR "giải pháp âm học" OR "tiêu âm" OR "vật liệu xanh" OR "nhà thầu fit-out" OR "thi công fit-out") when:30d',
            "vi",
            "VN",
            "VN:vi",
        ),
        (
            "AI",
            "Quốc tế",
            '("interior design" OR "architecture" OR "fit-out" OR "construction") ("AI tool" OR "AI workflow" OR "using AI" OR "material innovation" OR "construction technology") when:30d',
            "en-US",
            "US",
            "US:en",
        ),
        (
            "AI",
            "Quốc tế",
            '("interior lighting" OR "acoustic design" OR "CNC woodworking" OR "millwork" OR "smart home" OR "green building materials" OR "fit-out contractor") (innovation OR technology OR trend OR AI) when:30d',
            "en-US",
            "US",
            "US:en",
        ),
        (
            "AI",
            "Quốc tế",
            '("architecture firm" OR "interior designer" OR "general contractor") ("AI" OR "automation" OR "prefab" OR "3D printing" OR "robotics") when:30d',
            "en-US",
            "US",
            "US:en",
        ),
        (
            "BIM",
            "Quốc tế",
            '("BIM" OR "openBIM" OR "Digital Twin" OR "Autodesk" OR "IFC") "construction technology" when:30d',
            "en-US",
            "US",
            "US:en",
        ),
    ]
    items = []
    for topic_hint, region, q, hl, gl, ceid in queries:
        try:
            url = f"https://news.google.com/rss/search?q={quote(q)}&hl={hl}&gl={gl}&ceid={ceid}"
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=12)
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            for entry in feed.entries[:12]:
                raw_title = (entry.title or "").strip()
                publisher = "Google News"
                if " - " in raw_title:
                    parts = raw_title.rsplit(" - ", 1)
                    clean_title = parts[0].strip()
                    publisher = parts[1].strip()
                else:
                    clean_title = raw_title
                raw_summary = strip_html_tags(getattr(entry, "summary", "") or clean_title)
                if is_noisy_item(clean_title, raw_summary):
                    continue
                items.append({
                    "topic_hint": topic_hint,
                    "region": region,
                    "source": publisher,
                    "title": clean_title,
                    "url": entry.link,
                    "summary": raw_summary[:1000],
                })
        except Exception as e:
            print(f"[WARN] Google News lỗi ({topic_hint}/{region}): {e}")
    return items


def curate_tab_with_gemini(tab_name: str, raw_items: list[dict], max_items: int = 7) -> list[dict]:
    """Dùng Gemini API lọc và viết phân tích chuyên sâu cho từng Tab (AI hoặc BIM)."""
    if not raw_items:
        return []

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Thiếu biến môi trường GEMINI_API_KEY.")

    client = genai.Client(api_key=api_key)

    indexed_input = []
    for idx, it in enumerate(raw_items[:35]):
        indexed_input.append({
            "id": idx,
            "region": it.get("region", "Quốc tế"),
            "source": it["source"],
            "title": it["title"],
            "url": it["url"],
            "summary": it["summary"],
            "readme_detail": it.get("readme_excerpt", ""),
        })

    if tab_name == "AI":
        role_desc = (
            "Lọc tối đa {max_items} tin tức, case study, công cụ hoặc repo ĐÁNG CHÚ Ý NHẤT cho mục "
            "'Xu hướng AI - Công Nghệ - Ứng Dụng Kiến trúc, Nội thất'. "
            "TẬP TRUNG VÀO TÍNH THỰC TIỄN & ÁP DỤNG NGAY: "
            "(1) Công nghệ thi công nội thất/fit-out mới, vật liệu xanh/vật liệu mới, gỗ công nghiệp/CNC, giải pháp chiếu sáng & âm học, smart home, xu hướng thiết kế kiến trúc & nội thất mới; "
            "(2) Ứng dụng AI thực tế trong thiết kế, diễn họa, thi công của các nhà thầu và đơn vị thiết kế; "
            "(3) Ứng dụng, plugin (Revit, SketchUp, Blender, Rhino, AutoCAD, ComfyUI), repo GitHub hoặc AI skill/MCP dùng được ngay. "
            "Ưu tiên cân bằng giữa tin xu hướng/ứng dụng thực tế (Việt Nam & Quốc tế) và công cụ/repo hữu ích. "
            "LOẠI BỎ TUYỆT ĐỐI: bài báo nghiên cứu học thuật thuần túy, benchmark/toán học AI, y tế, mô phỏng vật lý hàn lâm, "
            "và repo về 'kiến trúc phần mềm' (software architecture, microservices, IT system)."
        ).format(max_items=max_items)
        cat_choices = "BIM_CAD | Render_NoiThat | KienTruc_Concept | 3D_PointCloud | ComfyUI_Workflow"
    else:
        role_desc = (
            "Lọc tối đa {max_items} bài báo, chính sách, repo, plugin hoặc công cụ ĐÁNG CHÚ Ý NHẤT về BIM, openBIM/IFC, "
            "Revit/CAD, CDE, Digital Twin, Scan-to-BIM, Chuyển đổi số ngành xây dựng tại VIỆT NAM và THẾ GIỚI. "
            "Ưu tiên cân bằng cả tin tức Việt Nam (nếu có trong dữ liệu) lẫn công cụ/tin công nghệ BIM quốc tế. "
            "LOẠI BỎ TUYỆT ĐỐI tin bất động sản nghỉ dưỡng, giải chạy bộ, ngân hàng hoặc tài chính trùng tên BIM/IFC (như BIM Group, BIM Land, IFC Hanoi, PGBank)."
        ).format(max_items=max_items)
        cat_choices = "BIM_CAD | BIM_ChuyenDoiSo | ConTech_DigitalTwin | 3D_PointCloud"

    prompt = f"""
Bạn là BIM Manager & Chuyên gia Công nghệ Xây dựng (AEC).
Hôm nay là ngày {TODAY_STR}. Dưới đây là danh sách các nguồn thu thập từ GitHub, Hugging Face Spaces, Tạp chí Kiến trúc/AEC quốc tế và Báo chí Việt Nam:

{json.dumps(indexed_input, ensure_ascii=False)}

NHIỆM VỤ CHO TAB "{tab_name}":
1. {role_desc}
2. Loại bỏ hoàn toàn tin không liên quan đến Kiến trúc, Nội thất, BIM hoặc Công nghệ Xây dựng.
3. QUY TẮC TRUNG THỰC TUYỆT ĐỐI: Chỉ phân tích đúng nội dung của mục có "id" tương ứng trong danh sách trên. KHÔNG ĐƯỢC tự bịa, trộn lẫn hoặc gán tên công cụ/repo khác vào một "id" không liên quan. Bắt buộc điền đúng "matched_title" bằng đúng giá trị "title" gốc của mục có "id" đó.
4. Viết bản phân tích tiếng Việt THẬT RÕ RÀNG, CỤ THỂ, THỰC TẾ cho Kiến trúc sư, Nhà thiết kế nội thất & Kỹ sư xây dựng/BIM (nêu rõ dùng được vào việc gì, cài đặt/sử dụng ra sao).
5. Trả về một mảng JSON (JSON Array) gồm các object theo đúng cấu trúc sau:
[
  {{
    "id": 0,
    "matched_title": "Chép chính xác trường title gốc của id này để đối chiếu",
    "title": "Tiêu đề tiếng Việt ngắn gọn, súc tích, nêu bật giá trị ứng dụng thực tế",
    "category": "Chọn 1 trong: {cat_choices}",
    "score": 8,
    "what_it_does": "3 đến 4 câu mô tả chi tiết, rõ ràng: công cụ/nội dung này làm gì, giải quyết bài toán thực tế nào trong kiến trúc/nội thất/xây dựng.",
    "key_features": [
      "Điểm nổi bật hoặc tính năng thực tế thứ 1 (cụ thể, 1 dòng)",
      "Điểm nổi bật thứ 2",
      "Điểm nổi bật thứ 3"
    ],
    "practical_use": "2 câu hướng dẫn cách áp dụng trực tiếp vào công việc cho Kiến trúc sư, Thiết kế nội thất, Kỹ sư BIM hoặc Nhà thầu.",
    "difficulty": "Chọn 1 trong: Tin tức / Xu hướng | Dùng ngay | Cài Plugin | Cần ComfyUI/Python"
  }}
]
Nếu không có mục nào đạt yêu cầu, trả về mảng rỗng [].
"""

    parsed = []
    max_retries = 5
    for attempt in range(1, max_retries + 1):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,
                ),
            )
            candidate = json.loads(response.text)
            if isinstance(candidate, list):
                parsed = candidate
                break
        except Exception as e:
            print(f"[WARN] Gemini ({tab_name}) lần {attempt}/{max_retries} gặp lỗi: {e}")
        if attempt < max_retries:
            print(f"[INFO] Đợi 60 giây trước khi thử lại Gemini ({tab_name})...")
            time.sleep(60)

    if not parsed:
        return []

    results = []
    for entry in parsed:
        idx = entry.get("id")
        if not isinstance(idx, int) or idx < 0 or idx >= len(indexed_input):
            continue
        raw = raw_items[idx]
        matched_title = (entry.get("matched_title") or "").strip()
        if matched_title:
            orig_key = normalize_title_key(raw["title"])
            match_key = normalize_title_key(matched_title)
            if orig_key and match_key and orig_key != match_key and orig_key not in match_key and match_key not in orig_key:
                print(f"[WARN] Bỏ qua mục lệch ID ({idx}): '{matched_title}' != '{raw['title']}'")
                continue
        image_url = raw.get("image_url", "")
        demo_url = raw.get("homepage", "")

        if not image_url and raw["source"] in ("arXiv", "Hugging Face"):
            image_url, paper_extra = resolve_paper_image_and_links(
                raw["url"],
                summary=raw.get("summary", ""),
                preset_thumb=raw.get("thumbnail", ""),
            )
            if not demo_url:
                demo_url = paper_extra
        elif not image_url and raw["source"] != "GitHub":
            image_url = fetch_og_image(raw["url"])

        results.append({
            "radar_tab": tab_name,
            "region": raw.get("region", "Quốc tế"),
            "title": entry.get("title") or raw["title"],
            "original_name": raw["title"],
            "category": entry.get("category") or ("BIM_ChuyenDoiSo" if tab_name == "BIM" else "KienTruc_Concept"),
            "score": entry.get("score") or 8,
            "what_it_does": entry.get("what_it_does") or "",
            "key_features": entry.get("key_features") if isinstance(entry.get("key_features"), list) else [],
            "practical_use": entry.get("practical_use") or "",
            "difficulty": entry.get("difficulty") or "Tin tức / Xu hướng",
            "source": raw["source"],
            "url": raw["url"],
            "demo_url": demo_url if demo_url and demo_url != raw["url"] else "",
            "image_url": image_url,
            "stars": raw.get("stars"),
        })

    return results


def main():
    seen_urls = set(normalize_url(u) for u in load_json(SEEN_FILE, []) if u)
    archive = load_json(ARCHIVE_FILE, [])

    seen_title_keys = set()
    # Bảo đảm tương thích ngược và gom toàn bộ khóa tiêu đề đã đăng để chống trùng lặp tuyệt đối
    for old_item in archive:
        if "radar_tab" not in old_item:
            old_item["radar_tab"] = "AI"
        if "region" not in old_item:
            old_item["region"] = "Quốc tế"
        if old_item.get("url"):
            seen_urls.add(normalize_url(old_item["url"]))
        for t_field in (old_item.get("original_name"), old_item.get("title")):
            t_key = normalize_title_key(t_field or "")
            if t_key:
                seen_title_keys.add(t_key)

    all_raw = (
        fetch_github_repos()
        + fetch_huggingface_spaces()
        + fetch_aec_magazines()
        + fetch_google_news_aec()
    )

    unique_new_items = []
    temp_urls = set()
    temp_titles = set()
    for item in all_raw:
        norm_u = normalize_url(item.get("url", ""))
        t_key = normalize_title_key(item.get("title", ""))
        if not norm_u or norm_u in seen_urls or norm_u in temp_urls:
            continue
        if t_key and (t_key in seen_title_keys or t_key in temp_titles):
            continue
        temp_urls.add(norm_u)
        if t_key:
            temp_titles.add(t_key)
        unique_new_items.append(item)

    print(f"[INFO] Thu thập được {len(unique_new_items)} mục mới chưa từng xuất hiện (trong phạm vi 30 ngày).")
    if not unique_new_items:
        return

    # Bổ sung README & ảnh cho repo GitHub
    gh_count = 0
    for item in unique_new_items:
        if item["source"] == "GitHub" and gh_count < 20:
            readme_excerpt, img_url, homepage = enrich_github_repo(item["title"], item.get("homepage", ""))
            item["readme_excerpt"] = readme_excerpt
            item["image_url"] = img_url
            if homepage:
                item["homepage"] = homepage
            gh_count += 1

    ai_candidates = [it for it in unique_new_items if it.get("topic_hint") == "AI"]
    bim_candidates = [it for it in unique_new_items if it.get("topic_hint") == "BIM"]

    # Cân bằng nguồn cho Tab AI: trộn đều Tin xu hướng/Ứng dụng (VN & Quốc tế) + Công cụ/Repo/Spaces để không bị 1 nguồn chiếm hết 35 slot
    ai_vn_news = [it for it in ai_candidates if it.get("region") == "Việt Nam"]
    ai_intl_news = [it for it in ai_candidates if it.get("region") != "Việt Nam" and it.get("source") not in ("GitHub", "Hugging Face Spaces")]
    ai_tools = [it for it in ai_candidates if it.get("source") in ("GitHub", "Hugging Face Spaces")]
    ai_candidates = ai_vn_news[:10] + ai_intl_news[:15] + ai_tools[:15] + ai_vn_news[10:] + ai_intl_news[15:] + ai_tools[15:]

    # Ưu tiên đưa bài Việt Nam lên đầu danh sách ứng viên BIM để đảm bảo cân bằng VN + Quốc tế
    bim_candidates.sort(key=lambda x: 0 if x.get("region") == "Việt Nam" else 1)

    selected_ai = curate_tab_with_gemini("AI", ai_candidates, max_items=6)
    selected_bim = curate_tab_with_gemini("BIM", bim_candidates, max_items=7)
    raw_selected = selected_ai + selected_bim

    # Lọc trùng lặp lần cuối sau khi Gemini chuẩn hóa tiêu đề
    selected_items = []
    for item in raw_selected:
        norm_u = normalize_url(item.get("url", ""))
        t_key_orig = normalize_title_key(item.get("original_name", ""))
        t_key_vi = normalize_title_key(item.get("title", ""))
        if norm_u in seen_urls:
            continue
        if (t_key_orig and t_key_orig in seen_title_keys) or (t_key_vi and t_key_vi in seen_title_keys):
            continue
        item["date"] = TODAY_STR
        if norm_u:
            seen_urls.add(norm_u)
        if t_key_orig:
            seen_title_keys.add(t_key_orig)
        if t_key_vi:
            seen_title_keys.add(t_key_vi)
        selected_items.append(item)

    print(f"[INFO] Chọn lọc được {len(selected_items)} mục chất lượng & không trùng lặp.")

    if selected_items:
        archive = selected_items + archive
        archive = archive[:600]

        save_json(ARCHIVE_FILE, archive)
        save_json(SEEN_FILE, list(seen_urls)[-5000:])
        print("[INFO] Đã cập nhật docs/data/archive.json thành công.")


if __name__ == "__main__":
    main()
