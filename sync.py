"""
sync.py
--------
1. Pobiera statystyki Twoich filmów z TikToka i aktualizuje bazę Notion
   "Content Calendar" (dopasowanie po polu "Post URL").
2. Filmy, których nie ma jeszcze w Notion, zostają dodane automatycznie
   jako nowe wiersze (Status: Opublikowane).
3. Pobiera aktualną liczbę obserwujących i dopisuje ją do bazy
   "Obserwujący TikTok" (buduje historię w czasie).

Ten skrypt NIE jest uruchamiany ręcznie na co dzień — będzie go
automatycznie wywoływał GitHub Actions co 3 dni.
"""

import os
import re
import sys
import datetime
import requests

CLIENT_KEY = os.environ["TIKTOK_CLIENT_KEY"]
CLIENT_SECRET = os.environ["TIKTOK_CLIENT_SECRET"]
REFRESH_TOKEN = os.environ["TIKTOK_REFRESH_TOKEN"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]
NOTION_DATABASE_ID = os.environ["NOTION_DATABASE_ID"]
NOTION_FOLLOWERS_DATABASE_ID = os.environ.get("NOTION_FOLLOWERS_DATABASE_ID")

NOTION_VERSION = "2022-06-28"


NOTION_TOKEN_PAGE_ID = os.environ.get("NOTION_TOKEN_PAGE_ID")
_token_block_id = None


def _notion_headers():
    return {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def read_stored_token():
    """Czyta aktualny refresh token ze strony w Notion (jeśli skonfigurowana)."""
    global _token_block_id
    if not NOTION_TOKEN_PAGE_ID:
        return None
    try:
        url = f"https://api.notion.com/v1/blocks/{NOTION_TOKEN_PAGE_ID}/children"
        resp = requests.get(url, headers=_notion_headers())
        resp.raise_for_status()
        for block in resp.json().get("results", []):
            if block.get("type") == "paragraph":
                _token_block_id = block["id"]
                text = "".join(
                    t.get("plain_text", "") for t in block["paragraph"]["rich_text"]
                ).strip()
                if text and not text.startswith("WKLEJ"):
                    return text
                return None
        # strona bez akapitu — dodajemy pusty, żeby było gdzie zapisać token
        resp = requests.patch(
            url,
            json={"children": [{"object": "block", "type": "paragraph",
                                "paragraph": {"rich_text": []}}]},
            headers=_notion_headers(),
        )
        resp.raise_for_status()
        _token_block_id = resp.json()["results"][0]["id"]
    except requests.RequestException as e:
        print(f"Nie udało się odczytać tokenu z Notion: {e}")
    return None


def save_stored_token(token):
    """Zapisuje aktualny refresh token na stronie w Notion."""
    if not NOTION_TOKEN_PAGE_ID or not _token_block_id:
        return
    url = f"https://api.notion.com/v1/blocks/{_token_block_id}"
    payload = {"paragraph": {"rich_text": [{"type": "text", "text": {"content": token}}]}}
    for attempt in range(3):
        try:
            resp = requests.patch(url, json=payload, headers=_notion_headers())
            resp.raise_for_status()
            print("Zapisano aktualny refresh token w Notion.")
            return
        except requests.RequestException as e:
            print(f"Próba {attempt + 1}/3 zapisu tokenu nie powiodła się: {e}")
    print("UWAGA: nie udało się zapisać nowego tokenu. Jeśli następne uruchomienie "
          "się nie powiedzie, zaloguj się ponownie przez setup_auth.py.")


def _request_access_token(refresh_token):
    url = "https://open.tiktokapis.com/v2/oauth/token/"
    data = {
        "client_key": CLIENT_KEY,
        "client_secret": CLIENT_SECRET,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    resp = requests.post(url, data=data, headers=headers)
    try:
        return resp.json()
    except ValueError:
        resp.raise_for_status()
        raise


def get_access_token():
    """Wymienia refresh_token na świeży access_token (ważny 24h).

    Najpierw próbuje tokenu zapisanego w Notion (zawsze najświeższy), a jeśli ten
    nie działa — tokenu z sekretu GitHub. Nowy token TikToka zapisuje z powrotem w Notion.
    """
    stored = read_stored_token()
    candidates = []
    if stored:
        candidates.append(stored)
    if REFRESH_TOKEN and REFRESH_TOKEN != stored:
        candidates.append(REFRESH_TOKEN)

    last_error = None
    for token in candidates:
        result = _request_access_token(token)
        if "access_token" in result:
            new_token = result.get("refresh_token") or token
            if new_token != stored:
                save_stored_token(new_token)
            return result["access_token"]
        last_error = result

    print("TikTok odrzucił refresh token. Zaloguj się ponownie (setup_auth.py) "
          "i zaktualizuj sekret TIKTOK_REFRESH_TOKEN.")
    if last_error:
        print({k: v for k, v in last_error.items() if k != "log_id"})
    raise SystemExit(1)


def get_video_stats(access_token):
    """Pobiera listę filmów wraz ze statystykami."""
    url = (
        "https://open.tiktokapis.com/v2/video/list/"
        "?fields=id,title,view_count,like_count,comment_count,share_count,share_url,create_time,duration"
    )
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    body = {"max_count": 20}

    resp = requests.post(url, json=body, headers=headers)
    resp.raise_for_status()
    data = resp.json()

    videos = data.get("data", {}).get("videos", [])
    return videos


def get_follower_count(access_token):
    """Pobiera aktualną liczbę obserwujących. Wymaga scope 'user.info.stats'."""
    url = "https://open.tiktokapis.com/v2/user/info/?fields=follower_count"
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = requests.get(url, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    return data.get("data", {}).get("user", {}).get("follower_count")


def extract_video_id(post_url, fallback=None):
    """Wyciąga numer filmu z linku (…/video/1234567890). Nie zależy od nazwy konta."""
    m = re.search(r"/video/(\d+)", post_url or "")
    return m.group(1) if m else fallback


def find_notion_page(video_id):
    """Szuka w bazie Notion wiersza po NUMERZE filmu, a nie po całym linku
    (link zmienia się, gdy zmienisz nazwę użytkownika na TikToku)."""
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    payload = {
        "filter": {
            "property": "Post URL",
            "url": {"contains": video_id},
        }
    }
    resp = requests.post(url, json=payload, headers=headers)
    resp.raise_for_status()
    results = resp.json().get("results", [])
    return results[0]["id"] if results else None


def update_notion_page(page_id, views, likes, comments, shares, duration=None):
    url = f"https://api.notion.com/v1/pages/{page_id}"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    payload = {
        "properties": {
            "Wyświetlenia": {"number": views},
            "Polubienia": {"number": likes},
            "Komentarze": {"number": comments},
            "Udostępnienia": {"number": shares},
        }
    }
    if duration is not None:
        payload["properties"]["Długość filmu (s)"] = {"number": duration}
    resp = requests.patch(url, json=payload, headers=headers)
    resp.raise_for_status()


def short_title(title):
    """Pierwsza linijka opisu, maks. 100 znaków (limit Notion to 2000)."""
    first_line = (title or "").strip().split("\n")[0].strip()
    if not first_line:
        return "Bez tytułu"
    return first_line if len(first_line) <= 100 else first_line[:97] + "..."


def create_notion_page(title, post_url, publish_date, views, likes, comments, shares, duration=None):
    """Tworzy nowy wiersz w Content Calendar dla filmu, którego tam jeszcze nie było."""
    url = "https://api.notion.com/v1/pages"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    payload = {
        "parent": {"database_id": NOTION_DATABASE_ID},
        "properties": {
            "Content name": {"title": [{"text": {"content": short_title(title)}}]},
            "Status": {"status": {"name": "Opublikowane"}},
            "Data publikacji": {"date": {"start": publish_date}},
            "Post URL": {"url": post_url},
            "Wyświetlenia": {"number": views},
            "Polubienia": {"number": likes},
            "Komentarze": {"number": comments},
            "Udostępnienia": {"number": shares},
            "Długość filmu (s)": {"number": duration},
        },
    }
    resp = requests.post(url, json=payload, headers=headers)
    resp.raise_for_status()


def log_followers(count):
    """Dopisuje dzisiejszą liczbę obserwujących do bazy Obserwujący TikTok."""
    if not NOTION_FOLLOWERS_DATABASE_ID or count is None:
        return
    today = datetime.date.today().isoformat()
    url = "https://api.notion.com/v1/pages"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    payload = {
        "parent": {"database_id": NOTION_FOLLOWERS_DATABASE_ID},
        "properties": {
            "Name": {"title": [{"text": {"content": today}}]},
            "Data": {"date": {"start": today}},
            "Liczba obserwujących": {"number": count},
        },
    }
    resp = requests.post(url, json=payload, headers=headers)
    resp.raise_for_status()
    print(f"Zapisano liczbę obserwujących ({count}) na dzień {today}.")


NOTION_SUMMARY_PAGE_ID = os.environ.get("NOTION_SUMMARY_PAGE_ID")


def query_all(database_id, sorts=None):
    """Pobiera WSZYSTKIE strony z bazy Notion (z paginacją)."""
    url = f"https://api.notion.com/v1/databases/{database_id}/query"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    results = []
    payload = {}
    if sorts:
        payload["sorts"] = sorts

    while True:
        resp = requests.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        results.extend(data.get("results", []))
        if not data.get("has_more"):
            break
        payload["start_cursor"] = data["next_cursor"]

    return results


def _get_number(props, name):
    val = props.get(name, {})
    if val.get("type") == "formula":
        return val.get("formula", {}).get("number") or 0
    return val.get("number") or 0


def _get_title(props, name):
    items = props.get(name, {}).get("title", [])
    return "".join(i.get("plain_text", "") for i in items) or "Bez tytułu"


def _get_date(props, name):
    d = props.get(name, {}).get("date")
    return d.get("start") if d else None


def _get_url(props, name):
    return props.get(name, {}).get("url")


def compute_video_stats(pages):
    total_views = total_likes = total_comments = total_shares = 0
    engagements = []
    videos = []

    today = datetime.date.today()
    month_start = today.replace(day=1)
    month_views = month_likes = 0
    month_engagements = []

    for page in pages:
        props = page.get("properties", {})
        views = _get_number(props, "Wyświetlenia")
        likes = _get_number(props, "Polubienia")
        comments = _get_number(props, "Komentarze")
        shares = _get_number(props, "Udostępnienia")
        engagement = _get_number(props, "Zaangażowanie %")
        title = _get_title(props, "Content name")
        pub_date_str = _get_date(props, "Data publikacji")

        total_views += views
        total_likes += likes
        total_comments += comments
        total_shares += shares
        if views:
            engagements.append(engagement)

        videos.append({"title": title, "views": views})

        if pub_date_str:
            try:
                pub_date = datetime.date.fromisoformat(pub_date_str[:10])
            except ValueError:
                pub_date = None
            if pub_date and pub_date >= month_start:
                month_views += views
                month_likes += likes
                if views:
                    month_engagements.append(engagement)

    top3 = sorted(videos, key=lambda v: v["views"], reverse=True)[:3]
    avg_engagement = round(sum(engagements) / len(engagements), 2) if engagements else 0
    month_avg_engagement = round(sum(month_engagements) / len(month_engagements), 2) if month_engagements else 0

    return {
        "total_views": total_views,
        "total_likes": total_likes,
        "avg_engagement": avg_engagement,
        "top3": top3,
        "month_views": month_views,
        "month_likes": month_likes,
        "month_avg_engagement": month_avg_engagement,
    }


def compute_follower_growth(follower_pages):
    if not follower_pages:
        return None, None

    entries = []
    for page in follower_pages:
        props = page.get("properties", {})
        count = _get_number(props, "Liczba obserwujących")
        date_str = _get_date(props, "Data")
        if date_str:
            entries.append((datetime.date.fromisoformat(date_str[:10]), count))

    if not entries:
        return None, None

    entries.sort(key=lambda e: e[0])
    latest_date, latest_count = entries[-1]
    month_start = latest_date.replace(day=1)

    baseline = None
    for d, c in entries:
        if d < month_start:
            baseline = c
        else:
            break
    if baseline is None:
        baseline = entries[0][1]

    return latest_count, latest_count - baseline


def clear_page_content(page_id):
    """Usuwa (archiwizuje) wszystkie istniejące bloki na stronie."""
    url = f"https://api.notion.com/v1/blocks/{page_id}/children"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    resp = requests.get(url, headers=headers)
    resp.raise_for_status()
    blocks = resp.json().get("results", [])

    for block in blocks:
        del_url = f"https://api.notion.com/v1/blocks/{block['id']}"
        requests.patch(del_url, json={"archived": True}, headers=headers)


def heading(text):
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": [{"text": {"content": text}}]}}


def bullet(text):
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": [{"text": {"content": text}}]},
    }


def callout(text, emoji="📌"):
    return {
        "object": "block",
        "type": "callout",
        "callout": {"rich_text": [{"text": {"content": text}}], "icon": {"emoji": emoji}},
    }


def divider():
    return {"object": "block", "type": "divider", "divider": {}}


def write_summary(video_stats, follower_count, follower_growth):
    if not NOTION_SUMMARY_PAGE_ID:
        return

    now_str = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    blocks = [
        callout(f"Ostatnia aktualizacja: {now_str}", emoji="🕒"),
        heading("📊 Statystyki ogólne (wszystkie filmy)"),
        bullet(f"Łączne wyświetlenia: {video_stats['total_views']:,}".replace(",", " ")),
        bullet(f"Łączne polubienia: {video_stats['total_likes']:,}".replace(",", " ")),
        bullet(f"Średnie zaangażowanie: {video_stats['avg_engagement']}%"),
        divider(),
        heading("🏆 TOP 3 filmy"),
    ]

    medals = ["🥇", "🥈", "🥉"]
    for i, v in enumerate(video_stats["top3"]):
        blocks.append(bullet(f"{medals[i]} {v['title']} — {v['views']:,} wyświetleń".replace(",", " ")))

    month_name = datetime.date.today().strftime("%B %Y")
    blocks += [
        divider(),
        heading(f"📅 Ten miesiąc ({month_name})"),
        bullet(f"Wyświetlenia w tym miesiącu: {video_stats['month_views']:,}".replace(",", " ")),
        bullet(f"Polubienia w tym miesiącu: {video_stats['month_likes']:,}".replace(",", " ")),
        bullet(f"Średnie zaangażowanie w tym miesiącu: {video_stats['month_avg_engagement']}%"),
    ]

    if follower_count is not None:
        sign = "+" if (follower_growth or 0) >= 0 else ""
        blocks.append(bullet(f"Obserwujący: {follower_count} (przyrost w tym miesiącu: {sign}{follower_growth})"))

    clear_page_content(NOTION_SUMMARY_PAGE_ID)

    url = f"https://api.notion.com/v1/blocks/{NOTION_SUMMARY_PAGE_ID}/children"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    resp = requests.patch(url, json={"children": blocks}, headers=headers)
    resp.raise_for_status()
    print("Zaktualizowano stronę Podsumowanie.")


def ensure_properties():
    """Dodaje do bazy kolumny na czas oglądania, długość i retencję (jeśli ich nie ma)."""
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}"
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }
    resp = requests.get(url, headers=headers)
    resp.raise_for_status()
    existing = resp.json().get("properties", {})

    new_props = {}
    if "Średni czas oglądania (s)" not in existing:
        new_props["Średni czas oglądania (s)"] = {"number": {"format": "number"}}
    if "Długość filmu (s)" not in existing:
        new_props["Długość filmu (s)"] = {"number": {"format": "number"}}
    if "Retencja %" not in existing:
        new_props["Retencja %"] = {
            "formula": {
                "expression": 'if(prop("Długość filmu (s)") > 0, round(prop("Średni czas oglądania (s)") / prop("Długość filmu (s)") * 1000) / 10, 0)'
            }
        }
    if new_props:
        r = requests.patch(url, json={"properties": new_props}, headers=headers)
        r.raise_for_status()
        print("Dodano kolumny:", ", ".join(new_props.keys()))


def main():
    print("Sprawdzam kolumny w Notion...")
    ensure_properties()
    print("Pobieram token dostępu...")
    access_token = get_access_token()

    print("Pobieram listę filmów z TikToka...")
    videos = get_video_stats(access_token)
    print(f"Znaleziono {len(videos)} filmów.")

    updated = 0
    created = 0

    for video in videos:
        raw_url = video.get("share_url")
        if not raw_url:
            continue

        post_url = raw_url.split("?")[0]
        views = video.get("view_count", 0)
        likes = video.get("like_count", 0)
        comments = video.get("comment_count", 0)
        shares = video.get("share_count", 0)

        page_id = find_notion_page(extract_video_id(post_url, video.get("id")))

        if page_id:
            update_notion_page(page_id, views, likes, comments, shares, video.get("duration"))
            print(f"Zaktualizowano: {post_url}")
            updated += 1
        else:
            create_time = video.get("create_time")
            publish_date = (
                datetime.datetime.fromtimestamp(create_time, datetime.timezone.utc).date().isoformat()
                if create_time
                else datetime.date.today().isoformat()
            )
            create_notion_page(
                title=video.get("title"),
                post_url=post_url,
                publish_date=publish_date,
                views=views,
                likes=likes,
                comments=comments,
                shares=shares,
                duration=video.get("duration"),
            )
            print(f"Dodano nowy wiersz: {post_url}")
            created += 1

    print(f"\nFilmy — zaktualizowano: {updated}, dodano nowych: {created}.")

    # Obserwujący (opcjonalne — działa dopiero po dodaniu scope 'user.info.stats')
    try:
        follower_count = get_follower_count(access_token)
        if follower_count is not None:
            log_followers(follower_count)
        else:
            print("Brak danych o liczbie obserwujących (sprawdź scope 'user.info.stats').")
    except requests.HTTPError as e:
        print(f"Nie udało się pobrać liczby obserwujących: {e.response.status_code} — {e.response.text}")

    # Podsumowanie / dashboard
    try:
        print("\nGeneruję podsumowanie...")
        all_pages = query_all(NOTION_DATABASE_ID)
        video_stats = compute_video_stats(all_pages)

        follower_count = follower_growth = None
        if NOTION_FOLLOWERS_DATABASE_ID:
            follower_pages = query_all(NOTION_FOLLOWERS_DATABASE_ID)
            follower_count, follower_growth = compute_follower_growth(follower_pages)

        write_summary(video_stats, follower_count, follower_growth)
    except requests.HTTPError as e:
        print(f"Nie udało się zaktualizować podsumowania: {e.response.status_code} — {e.response.text}")


if __name__ == "__main__":
    try:
        main()
    except requests.HTTPError as e:
        print(f"Błąd API: {e.response.status_code} — {e.response.text}")
        sys.exit(1)
