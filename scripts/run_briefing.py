import html
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin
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

USER_AGENT = "Mozilla/5.0 (compatible; AEC-AI-Radar/2.0; +https://github.com/quangtienxc11-droid/aec-ai-radar)"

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
                # Đổi link blob github sang raw để hiển thị trực tiếp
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

    # Tìm link trang dự án (github.io / project page) trong abstract nếu có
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

    # 1. Thử lấy social thumbnail có sẵn từ Hugging Face CDN
    hf_thumb = f"https://cdn-thumbnails.huggingface.co/social-thumbnails/papers/{arxiv_id}.png"
    try:
        r = requests.head(hf_thumb, headers={"User-Agent": USER_AGENT}, timeout=8, allow_redirects=True)
        if r.status_code == 200 and "image" in (r.headers.get("Content-Type") or ""):
            return hf_thumb, pdf_or_demo
    except Exception:
        pass

    # 2. Thử trích xuất Figure đầu tiên từ bản HTML chính thức của arXiv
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
                # Kiểm tra đúng đường dẫn tương đối của arXiv HTML
                check = requests.head(full_img, headers={"User-Agent": USER_AGENT}, timeout=6, allow_redirects=True)
                if check.status_code != 200:
                    full_img = urljoin(base_url, src)
                    check = requests.head(full_img, headers={"User-Agent": USER_AGENT}, timeout=6, allow_redirects=True)
                if check.status_code == 200 and "image" in (check.headers.get("Content-Type") or ""):
                    return full_img, pdf_or_demo
    except Exception as e:
        print(f"[WARN] Không lấy được ảnh arXiv HTML cho {arxiv_id}: {e}")

    return "", pdf_or_demo


def fetch_github_repos() -> list[dict]:
    """Lấy repo mới/cập nhật trong 3 ngày qua liên quan đến AI cho AEC, BIM, Kiến trúc, Nội thất."""
    since_date = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    queries = [
        f"(architecture OR interior OR floorplan OR archviz) AI pushed:>{since_date}",
        f"(Revit OR BIM OR IFC OR AutoCAD) AI pushed:>{since_date}",
        f"(ComfyUI OR 3D-Gaussian-Splatting) (architecture OR interior) pushed:>{since_date}",
    ]

    items = []
    for q in queries:
        try:
            resp = requests.get(
                "https://api.github.com/search/repositories",
                params={"q": q, "sort": "stars", "order": "desc", "per_page": 10},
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
                # Bỏ tiền tố "arXiv:xxxx.xxxxx Announce Type: new Abstract:" nếu có
                raw_summary = re.sub(r"^arXiv:\S+\s+Announce Type:\s+\S+\s+Abstract:\s*", "", raw_summary)
                text = f"{entry.title} {raw_summary}".lower()
                if any(kw in text for kw in keywords):
                    items.append({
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
                "source": "Hugging Face",
                "title": paper.get("title") or entry.get("title") or "",
                "url": f"https://huggingface.co/papers/{paper_id}" if paper_id else "",
                "thumbnail": entry.get("thumbnail") or "",
                "summary": (paper.get("summary") or entry.get("summary") or "").replace("\n", " ").strip()[:1500],
            })
    except Exception as e:
        print(f"[WARN] Hugging Face lỗi: {e}")
    return items


def filter_and_summarize_with_gemini(raw_items: list[dict]) -> list[dict]:
    """Dùng Gemini API lọc và viết bài phân tích chuyên sâu tối đa 7 mục giá trị nhất."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Thiếu biến môi trường GEMINI_API_KEY.")

    client = genai.Client(api_key=api_key)

    # Đánh số ID để map chính xác URL, ảnh và metadata gốc, tránh LLM tự chế URL
    indexed_input = []
    for idx, it in enumerate(raw_items[:45]):
        indexed_input.append({
            "id": idx,
            "source": it["source"],
            "title": it["title"],
            "url": it["url"],
            "summary": it["summary"],
            "readme_detail": it.get("readme_excerpt", ""),
        })

    prompt = f"""
Bạn là BIM Manager & Chuyên gia Nghiên cứu AI trong ngành Kiến trúc, Nội thất và Xây dựng (AEC).
Dưới đây là danh sách các mã nguồn mở GitHub và công trình nghiên cứu AI mới thu thập ngày {TODAY_STR}:

{json.dumps(indexed_input, ensure_ascii=False)}

NHIỆM VỤ:
1. Loại bỏ hoàn toàn các tin AI đại trà không phục vụ Kiến trúc, Nội thất, BIM/CAD, Diễn họa Render, Tái tạo không gian 3D / Point Cloud / Gaussian Splatting.
2. Chọn tối đa 7 mục có giá trị ứng dụng thực tế cao nhất (điểm >= 7/10).
3. Viết bản phân tích tiếng Việt THẬT RÕ RÀNG, CỤ THỂ, DỄ HIỂU cho Kiến trúc sư & Kỹ sư BIM (giữ nguyên các thuật ngữ chuyên ngành như Revit, IFC, Rhino, Blender, PBR, Point Cloud, 3D Gaussian Splatting, Mesh, ComfyUI, LoRA...).
4. Trả về một mảng JSON (JSON Array) gồm các object theo đúng cấu trúc sau:
[
  {{
    "id": 0,
    "title": "Tiêu đề tiếng Việt ngắn gọn, nêu bật bản chất công cụ (kèm tên riêng công cụ ở đầu)",
    "category": "Chọn 1 trong: BIM_CAD | Render_NoiThat | KienTruc_Concept | 3D_PointCloud | ComfyUI_Workflow",
    "score": 8,
    "what_it_does": "3 đến 4 câu mô tả chi tiết và dễ hiểu: công cụ/nghiên cứu này giải quyết vấn đề gì, nhận dữ liệu đầu vào (Input) là gì, tạo ra kết quả đầu ra (Output) như thế nào, và điểm đột phá kỹ thuật của nó so với cách làm truyền thống.",
    "key_features": [
      "Tính năng hoặc ưu điểm nổi bật thứ 1 (cụ thể, ngắn gọn 1 dòng)",
      "Tính năng hoặc ưu điểm nổi bật thứ 2",
      "Tính năng hoặc ưu điểm nổi bật thứ 3"
    ],
    "practical_use": "2 đến 3 câu hướng dẫn ứng dụng thực tế: áp dụng vào khâu nào trong quy trình thiết kế kiến trúc/nội thất/BIM (ví dụ: dựng hiện trạng từ ảnh chụp, kiểm tra mô hình CAD/BIM, render concept, xuất mô hình 3D sang Blender/Revit...) và đối tượng nào nên quan tâm.",
    "difficulty": "Chọn 1 trong: Dùng ngay | Cài Plugin | Cần ComfyUI/Python"
  }}
]
Nếu không có mục nào đạt yêu cầu, trả về mảng rỗng [].
"""

    response = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.2,
        ),
    )

    try:
        parsed = json.loads(response.text)
        if not isinstance(parsed, list):
            return []
    except json.JSONDecodeError as e:
        print(f"[ERROR] Không parse được JSON từ Gemini: {e}")
        return []

    enriched_results = []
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

        enriched_results.append({
            "title": entry.get("title") or raw["title"],
            "original_name": raw["title"],
            "category": entry.get("category") or "KienTruc_Concept",
            "score": entry.get("score") or 8,
            "what_it_does": entry.get("what_it_does") or "",
            "key_features": entry.get("key_features") if isinstance(entry.get("key_features"), list) else [],
            "practical_use": entry.get("practical_use") or "",
            "difficulty": entry.get("difficulty") or "Cần ComfyUI/Python",
            "source": raw["source"],
            "url": raw["url"],
            "demo_url": demo_url if demo_url and demo_url != raw["url"] else "",
            "image_url": image_url,
            "stars": raw.get("stars"),
        })

    return enriched_results


def main():
    seen_urls = set(load_json(SEEN_FILE, []))
    archive = load_json(ARCHIVE_FILE, [])

    raw_items = fetch_github_repos() + fetch_arxiv_papers() + fetch_huggingface_papers()

    # Khử trùng lặp theo URL
    unique_new_items = []
    temp_urls = set()
    for item in raw_items:
        url = item.get("url")
        if url and url not in seen_urls and url not in temp_urls:
            temp_urls.add(url)
            unique_new_items.append(item)

    print(f"[INFO] Thu thập được {len(unique_new_items)} mục mới chưa xử lý.")
    if not unique_new_items:
        return

    # Bổ sung nội dung README & ảnh minh họa cho các repo GitHub ứng viên (tối đa 20 repo đầu)
    gh_count = 0
    for item in unique_new_items[:45]:
        if item["source"] == "GitHub" and gh_count < 20:
            readme_excerpt, img_url, homepage = enrich_github_repo(item["title"], item.get("homepage", ""))
            item["readme_excerpt"] = readme_excerpt
            item["image_url"] = img_url
            if homepage:
                item["homepage"] = homepage
            gh_count += 1

    selected_items = filter_and_summarize_with_gemini(unique_new_items)
    print(f"[INFO] Gemini chọn lọc được {len(selected_items)} mục chất lượng.")

    if selected_items:
        for item in selected_items:
            item["date"] = TODAY_STR
            if item.get("url"):
                seen_urls.add(item["url"])

        archive = selected_items + archive
        archive = archive[:500]

        save_json(ARCHIVE_FILE, archive)
        save_json(SEEN_FILE, list(seen_urls)[-2000:])
        print("[INFO] Đã cập nhật docs/data/archive.json thành công.")


if __name__ == "__main__":
    main()
