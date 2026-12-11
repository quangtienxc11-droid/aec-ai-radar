import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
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


def load_json(path: Path, default):
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fetch_github_repos() -> list[dict]:
    """Lấy repo mới/cập nhật trong 3 ngày qua liên quan đến AI cho AEC, BIM, Kiến trúc, Nội thất."""
    since_date = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    queries = [
        f"(architecture OR interior OR floorplan OR archviz) AI pushed:>{since_date}",
        f"(Revit OR BIM OR IFC OR AutoCAD) AI pushed:>{since_date}",
        f"(ComfyUI OR 3D-Gaussian-Splatting) (architecture OR interior) pushed:>{since_date}",
    ]
    headers = {"Accept": "application/vnd.github+json"}
    if os.getenv("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.getenv('GITHUB_TOKEN')}"

    items = []
    for q in queries:
        try:
            resp = requests.get(
                "https://api.github.com/search/repositories",
                params={"q": q, "sort": "stars", "order": "desc", "per_page": 10},
                headers=headers,
                timeout=15,
            )
            resp.raise_for_status()
            for repo in resp.json().get("items", []):
                items.append({
                    "source": "GitHub",
                    "title": repo["full_name"],
                    "url": repo["html_url"],
                    "summary": f"Stars: {repo['stargazers_count']} | {repo.get('description') or 'Không có mô tả'}",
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
            for entry in feed.entries[:40]:
                text = f"{entry.title} {entry.summary}".lower()
                if any(kw in text for kw in keywords):
                    items.append({
                        "source": "arXiv",
                        "title": entry.title.replace("\n", " ").strip(),
                        "url": entry.link,
                        "summary": entry.summary.replace("\n", " ").strip()[:400],
                    })
        except Exception as e:
            print(f"[WARN] arXiv lỗi ({url}): {e}")
    return items


def fetch_huggingface_papers() -> list[dict]:
    """Lấy danh sách Daily Papers từ Hugging Face."""
    items = []
    try:
        resp = requests.get("https://huggingface.co/api/daily_papers", timeout=15)
        resp.raise_for_status()
        for entry in resp.json()[:25]:
            paper = entry.get("paper", {})
            paper_id = paper.get("id", "")
            items.append({
                "source": "Hugging Face",
                "title": paper.get("title", ""),
                "url": f"https://huggingface.co/papers/{paper_id}" if paper_id else "",
                "summary": (paper.get("summary") or "")[:400],
            })
    except Exception as e:
        print(f"[WARN] Hugging Face lỗi: {e}")
    return items


def filter_and_summarize_with_gemini(raw_items: list[dict]) -> list[dict]:
    """Dùng Gemini API Free Tier lọc và tóm tắt tối đa 7 mục giá trị nhất."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("Thiếu biến môi trường GEMINI_API_KEY.")

    client = genai.Client(api_key=api_key)

    prompt = f"""
Bạn là BIM Manager & Chuyên gia AI trong ngành Kiến trúc, Nội thất và Xây dựng (AEC).
Dưới đây là danh sách các repo GitHub và nghiên cứu AI mới thu thập ngày {TODAY_STR}:

{json.dumps(raw_items[:45], ensure_ascii=False)}

NHIỆM VỤ:
1. Loại bỏ hoàn toàn các tin AI chung chung không liên quan đến Kiến trúc, Nội thất, BIM/CAD, Render, 3D/Point Cloud.
2. Chọn tối đa 7 mục có giá trị ứng dụng thực tế cao nhất (chấm điểm >= 7/10).
3. Trả về một mảng JSON (JSON Array) gồm các object với cấu trúc chính xác sau:
[
  {{
    "title": "Tên ngắn gọn của công cụ/repo/nghiên cứu",
    "category": "Chọn 1 trong: BIM_CAD | Render_NoiThat | KienTruc_Concept | 3D_PointCloud | ComfyUI_Workflow",
    "score": 8,
    "what_it_does": "2 câu tiếng Việt mô tả rõ công cụ này làm được gì, giữ nguyên thuật ngữ tiếng Anh (Revit, IFC, PBR, LoRA...).",
    "practical_use": "1-2 câu chỉ rõ cách áp dụng vào quy trình thiết kế/thi công kiến trúc, nội thất hoặc BIM.",
    "difficulty": "Chọn 1 trong: Dùng ngay | Cài Plugin | Cần ComfyUI/Python",
    "source": "GitHub / arXiv / Hugging Face",
    "url": "Giữ nguyên URL gốc từ dữ liệu đầu vào"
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
        result = json.loads(response.text)
        return result if isinstance(result, list) else []
    except json.JSONDecodeError as e:
        print(f"[ERROR] Không parse được JSON từ Gemini: {e}")
        return []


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

    selected_items = filter_and_summarize_with_gemini(unique_new_items)
    print(f"[INFO] Gemini chọn lọc được {len(selected_items)} mục chất lượng.")

    if selected_items:
        for item in selected_items:
            item["date"] = TODAY_STR
            if item.get("url"):
                seen_urls.add(item["url"])

        # Đưa tin mới lên đầu danh sách
        archive = selected_items + archive
        # Giới hạn giữ tối đa 500 mục gần nhất để web tải nhanh
        archive = archive[:500]

        save_json(ARCHIVE_FILE, archive)
        save_json(SEEN_FILE, list(seen_urls)[-2000:])
        print("[INFO] Đã cập nhật docs/data/archive.json thành công.")


if __name__ == "__main__":
    main()
