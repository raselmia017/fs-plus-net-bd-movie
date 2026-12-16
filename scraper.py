import os
import json
import urllib.parse
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
import pytz

BASE_URL = "https://fs.plus.net.bd/"
START_PATHS = ["Movies/"]          # only the Movies section is collected
REFERER_URL = "https://fs.plus.net.bd/"
OUTPUT_FILE = "movies.json"
ID_MAP_FILE = "movie_ids.json"  # permanent map: video link -> app id (used for deep links)
# App ids are sequential numbers starting at 400001. They never start with "1"
# (custom list), "2" (movie_capture) or "3" (Movie-ftb), so ids never clash across playlists.
APP_ID_START = 400001
RESERVED_ID_PREFIXES = ("1", "2", "3")
MAX_WORKERS = 16
MAX_DEPTH = 6
BD_TZ = pytz.timezone("Asia/Dhaka")

VIDEO_EXTENSIONS = ('.mkv', '.mp4', '.avi', '.ts', '.mov', '.wmv', '.m4v')
IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
IGNORE_PATHS = ('$recycle.bin', 'system volume information', '_h5ai')


def create_session():
    session = requests.Session()
    retry = Retry(total=3, backoff_factor=0.5, status_forcelist=[500, 502, 503, 504])
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=MAX_WORKERS * 2)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
    })
    return session


session = create_session()


def fetch_directory_items(url):
    """Reads one h5ai folder page. Returns (absolute_url, name, date, is_dir)."""
    try:
        res = session.get(url, timeout=20)
        if res.status_code != 200:
            return []
        soup = BeautifulSoup(res.text, "html.parser")
        items = []
        for tr in soup.find_all("tr"):
            a = tr.find("a")
            if not a:
                continue
            href = a.get("href", "")
            if not href or href.startswith("?") or href in ("..", "../"):
                continue
            full = urllib.parse.urljoin(url, href)
            if not full.startswith(BASE_URL) or len(full) <= len(url):
                continue  # parent / outside links
            clean = urllib.parse.unquote(full)
            if any(ign in clean.lower() for ign in IGNORE_PATHS):
                continue
            cols = tr.find_all("td")
            date_str = cols[2].get_text(strip=True) if len(cols) >= 3 else ""
            name = a.get_text(strip=True) or urllib.parse.unquote(href.rstrip("/").split("/")[-1])
            items.append((full, name, date_str, full.endswith("/")))
        return items
    except Exception as e:
        print(f"[!] Error fetching {url}: {e}")
        return []


def format_date(raw_date):
    if not raw_date:
        now = datetime.now(BD_TZ)
        return now.strftime("%d-%b-%Y %I:%M:%S") + now.strftime("%p").lower()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw_date, fmt)
            return dt.strftime("%d-%b-%Y %I:%M:%S") + dt.strftime("%p").lower()
        except ValueError:
            pass
    return raw_date


def build_movie(folder_name, items, folder_date):
    video_url, img_url, target_date = "", "", folder_date
    for full, name, f_date, is_dir in items:
        if is_dir:
            continue
        lower = full.lower()
        if any(lower.endswith(ext) for ext in VIDEO_EXTENSIONS):
            if not video_url:
                video_url = full
                if f_date:
                    target_date = f_date
        elif any(lower.endswith(ext) for ext in IMAGE_EXTENSIONS):
            if not img_url:
                img_url = full
    if not video_url:
        return None
    return {
        "title": folder_name.rstrip("/"),
        "details": "",
        "img": urllib.parse.unquote(img_url),
        "link": f"{urllib.parse.unquote(video_url)}|Referer={REFERER_URL}",
        "date": format_date(target_date),
    }


def crawl():
    """Breadth-first walk. A folder that holds a video file is one movie."""
    movies = []
    level = [(urllib.parse.urljoin(BASE_URL, p), p.rstrip("/"), "") for p in START_PATHS]
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        for depth in range(MAX_DEPTH):
            if not level:
                break
            results = list(ex.map(lambda t: fetch_directory_items(t[0]), level))
            next_level = []
            for (url, name, date), items in zip(level, results):
                movie = build_movie(name, items, date) if depth > 0 else None
                if movie:
                    movies.append(movie)
                    continue
                for full, n, d, is_dir in items:
                    if is_dir:
                        next_level.append((full, n, d))
            print(f"Depth {depth}: {len(level)} folders read, {len(movies)} movies so far")
            level = next_level
    return movies


def parse_date(value):
    try:
        return datetime.strptime((value or "").strip(), "%d-%b-%Y %I:%M:%S%p")
    except ValueError:
        return datetime.min


def movie_key(movie):
    # The video link (without the Referer part) identifies a movie
    return movie["link"].split("|", 1)[0]


def assign_app_ids(movies):
    """Gives every movie a permanent sequential app id. The map is never shrunk,
    so a movie keeps its id forever. New movies get the next numbers, oldest first."""
    ids = {}
    next_id = APP_ID_START
    if os.path.exists(ID_MAP_FILE):
        with open(ID_MAP_FILE, "r", encoding="utf-8") as f:
            data = json.load(f) or {}
        ids = {str(k): str(v) for k, v in (data.get("ids") or {}).items()}
        next_id = int(data.get("next_id") or APP_ID_START)
    if ids:
        next_id = max(next_id, max(int(v) for v in ids.values()) + 1)
    new_movies = [m for m in movies if movie_key(m) not in ids]
    new_movies.sort(key=lambda m: (parse_date(m.get("date")), movie_key(m)))
    for m in new_movies:
        nid = str(next_id)
        if nid.startswith(RESERVED_ID_PREFIXES):
            raise RuntimeError(f"App id {nid} starts with a reserved prefix")
        ids[movie_key(m)] = nid
        next_id += 1
    for i, m in enumerate(movies):
        movies[i] = {"id": ids[movie_key(m)], **m}
    with open(ID_MAP_FILE, "w", encoding="utf-8") as f:
        json.dump({"next_id": next_id, "ids": ids}, f, ensure_ascii=False, indent=0, sort_keys=True)
    print(f"App ids: {len(new_movies)} new, {len(ids)} total, next id {next_id}")


def main():
    print("=== Movie Scraping Started (fs.plus.net.bd) ===")
    seen, all_movies = set(), []
    for m in crawl():
        if m["link"] not in seen:
            seen.add(m["link"])
            all_movies.append(m)
    if not all_movies:
        # Keep the previous list if the site could not be reached
        print("[!] No movies found - keeping the existing movies.json")
        return
    all_movies.sort(key=lambda x: parse_date(x.get("date")), reverse=True)
    assign_app_ids(all_movies)
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(all_movies, f, ensure_ascii=False, indent=2)
    print(f"Total {len(all_movies)} movies saved to {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
