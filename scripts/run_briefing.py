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
    "ai", "artificial intelligence", "generative", "machine learning", "deep learning",
    "neural", "diffusion", "comfyui", "llm", "vlm", "gpt", "gemini", "claude",
    "gaussian splatting", "nerf", "3d", "point cloud", "render", "visualization",
    "trí tuệ nhân tạo", "ai tạo sinh", "tự động hóa", "học máy",
)

BIM_KEYWORDS = (
    "bim", "openbim", "ifc", "revit", "autocad", "archicad", "navisworks",
    "tekla", "bentley", "autodesk", "digital twin", "cde", "scan-to-bim",
    "point cloud", "contech", "construction tech", "modular", "prefab",
    "3d printing", "robot", "mô hình thông tin công trình", "chuyển đổi số",
    "quản lý dự án", "công nghệ xây dựng", "bản sao số",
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


def fetch_github_repos() -> list[dict]:
    """Lấy repo nổi bật trong 30 ngày qua liên quan đến AI cho AEC, BIM, Kiến trúc, Nội thất."""
    since_date = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    queries = [
        ("AI", f"(architecture OR interior OR floorplan OR archviz) AI pushed:>{since_date}"),
        ("BIM", f"(Revit OR BIM OR IFC OR AutoCAD OR openBIM) pushed:>{since_date}"),
        ("AI", f"(ComfyUI OR 3D-Gaussian-Splatting) (architecture OR interior) pushed:>{since_date}"),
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


def fetch_arxiv_papers() -> list[dict]:
    """Lấy bài báo mới từ arXiv cs.CV và cs.GR."""
    feeds = [
        "https://rss.arxiv.org/rss/cs.CV",
        "https://rss.arxiv.org/rss/cs.GR",
    ]
    keywords = [
        "architecture", "interior", "floorplan", "floor plan", "room",
        "building", "bim", "ifc", "cad", "3d scene", "furniture",
        "lighting", "render", "gaussian splatting", "mesh", "point cloud",
    ]
    items = []
    for url in feeds:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:45]:
                raw_summary = strip_html_tags(entry.summary.replace("\n", " "))
                raw_summary = re.sub(r"^arXiv:\S+\s+Announce Type:\s+\S+\s+Abstract:\s*", "", raw_summary)
                text = f"{entry.title} {raw_summary}".lower()
                if any(kw in text for kw in keywords):
                    items.append({
                        "topic_hint": "AI",
                        "region": "Quốc tế",
                        "source": "arXiv",
                        "title": entry.title.replace("\n", " ").strip(),
                        "url": entry.link,
                        "summary": raw_summary[:1500],
                    })
        except Exception as e:
            print(f"[WARN] arXiv lỗi ({url}): {e}")
    return items


def fetch_huggingface_papers() -> list[dict]:
    """Lấy danh sách Daily Papers từ Hugging Face kèm ảnh thumbnail."""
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
            items.append({
                "topic_hint": "AI",
                "region": "Quốc tế",
                "source": "Hugging Face",
                "title": paper.get("title") or entry.get("title") or "",
                "url": f"https://huggingface.co/papers/{paper_id}" if paper_id else "",
                "thumbnail": entry.get("thumbnail") or "",
                "summary": (paper.get("summary") or entry.get("summary") or "").replace("\n", " ").strip()[:1500],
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
    """Lấy tin tức nổi bật trong 30 ngày qua trên Google News RSS cho AI & Công nghệ BIM (Việt Nam và Quốc tế)."""
    queries = [
        ("BIM", "Việt Nam", '("BIM" OR "Mô hình thông tin công trình" OR "chuyển đổi số xây dựng" OR "Revit" OR "IFC") when:30d', "vi", "VN", "VN:vi"),
        ("AI", "Việt Nam", '("AI kiến trúc" OR "AI nội thất" OR "trí tuệ nhân tạo" (kiến trúc OR xây dựng)) when:30d', "vi", "VN", "VN:vi"),
        ("BIM", "Quốc tế", '("BIM" OR "openBIM" OR "Digital Twin" OR "Autodesk" OR "IFC") construction technology when:30d', "en-US", "US", "US:en"),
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
    for idx, it in enumerate(raw_items[:45]):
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
            "Lọc tối đa {max_items} công cụ, nghiên cứu AI hoặc bài báo công nghệ ĐỘT PHÁ NHẤT phục vụ Kiến trúc, "
            "Nội thất, Diễn họa Render, Thiết kế tạo sinh (Generative Design), Tái tạo 3D / Point Cloud / Gaussian Splatting."
        ).format(max_items=max_items)
        cat_choices = "BIM_CAD | Render_NoiThat | KienTruc_Concept | 3D_PointCloud | ComfyUI_Workflow"
    else:
        role_desc = (
            "Lọc tối đa {max_items} bài báo, chính sách, công nghệ hoặc công cụ ĐÁNG CHÚ Ý NHẤT về BIM, openBIM/IFC, "
            "Revit/CAD, CDE, Digital Twin, Scan-to-BIM, Chuyển đổi số ngành xây dựng tại VIỆT NAM và THẾ GIỚI. "
            "Ưu tiên cân bằng cả tin tức Việt Nam (nếu có trong dữ liệu) lẫn tin công nghệ BIM quốc tế."
        ).format(max_items=max_items)
        cat_choices = "BIM_CAD | BIM_ChuyenDoiSo | ConTech_DigitalTwin | 3D_PointCloud"

    prompt = f"""
Bạn là BIM Manager & Chuyên gia Công nghệ Xây dựng (AEC).
Hôm nay là ngày {TODAY_STR}. Dưới đây là danh sách các nguồn thu thập từ GitHub, arXiv, Hugging Face, Tạp chí AEC quốc tế và Báo chí Việt Nam:

{json.dumps(indexed_input, ensure_ascii=False)}

NHIỆM VỤ CHO TAB "{tab_name}":
1. {role_desc}
2. Loại bỏ hoàn toàn tin không liên quan đến Kiến trúc, Nội thất, BIM hoặc Công nghệ Xây dựng.
3. Viết bản phân tích tiếng Việt THẬT RÕ RÀNG, CỤ THỂ, DỄ HIỂU cho Kiến trúc sư & Kỹ sư BIM (giữ nguyên các thuật ngữ chuyên ngành như BIM, openBIM, IFC, Revit, CDE, Digital Twin, PBR, Point Cloud, 3D Gaussian Splatting, ComfyUI...).
4. Trả về một mảng JSON (JSON Array) gồm các object theo đúng cấu trúc sau:
[
  {{
    "id": 0,
    "title": "Tiêu đề tiếng Việt ngắn gọn, súc tích, nêu bật giá trị chính",
    "category": "Chọn 1 trong: {cat_choices}",
    "score": 8,
    "what_it_does": "3 đến 4 câu mô tả chi tiết, rõ ràng: nội dung/công nghệ này là gì, giải quyết bài toán nào, cơ chế hoặc điểm mới cốt lõi ra sao.",
    "key_features": [
      "Điểm nổi bật hoặc thông tin quan trọng thứ 1 (cụ thể, 1 dòng)",
      "Điểm nổi bật thứ 2",
      "Điểm nổi bật thứ 3"
    ],
    "practical_use": "2 câu hướng dẫn ứng dụng hoặc góc nhìn thực tế cho Kiến trúc sư, Kỹ sư BIM, Nhà thầu hoặc Chủ đầu tư.",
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
        + fetch_arxiv_papers()
        + fetch_huggingface_papers()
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
