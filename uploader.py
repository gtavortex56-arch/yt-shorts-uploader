import os
import io
import json
import socket
from openai import OpenAI
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload

UPLOADED_IDS_FILE = "uploaded_ids.json"

# IPv4 force taaki IPv6 timeout na aaye
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_only(*args, **kwargs):
    responses = _orig_getaddrinfo(*args, **kwargs)
    return [r for r in responses if r[0] == socket.AF_INET] or responses


socket.getaddrinfo = _ipv4_only

# Environment variables se configuration lena
PENDING_FOLDER_ID = os.environ["PENDING_FOLDER_ID"].strip()
UPLOADED_FOLDER_ID = os.environ["UPLOADED_FOLDER_ID"].strip()
AGENT_ROUTER_KEY = os.environ["AGENT_ROUTER_KEY"].strip()
TOKEN_JSON = json.loads(os.environ["GOOGLE_TOKEN_JSON"])

# 1. Google Drive aur YouTube API client setup
creds = Credentials.from_authorized_user_info(TOKEN_JSON)
if creds and creds.expired and creds.refresh_token:
    creds.refresh(Request())

drive_service = build("drive", "v3", credentials=creds)
youtube_service = build("youtube", "v3", credentials=creds)

# 2. GPT Astra client setup
ai_client = OpenAI(
    api_key=AGENT_ROUTER_KEY,
    base_url="https://agentrouter.org/v1",
    default_headers={"user-agent": "RooCode/3.10.0"},
)


def load_uploaded_ids(filepath: str = UPLOADED_IDS_FILE) -> list[str]:
    if not os.path.exists(filepath):
        return []
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [str(x) for x in data if x]
        return []
    except Exception as exc:
        print(f"Warning: Could not read {filepath}: {exc}")
        return []


def save_uploaded_ids(ids_list: list[str], filepath: str = UPLOADED_IDS_FILE) -> None:
    seen = set()
    ordered = []
    for item_id in ids_list:
        val = str(item_id).strip()
        if val and val not in seen:
            seen.add(val)
            ordered.append(val)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(ordered, f, indent=2)
        f.write("\n")


def extract_response_text(res) -> str:
    if isinstance(res, str):
        return res
    output_text = getattr(res, "output_text", None)
    if isinstance(output_text, str) and output_text.strip():
        return output_text
    return str(res)


def generate_seo(filename: str) -> dict:
    clean_name = os.path.splitext(filename)[0].replace("_", " ").replace("-", " ").strip()
    prompt = f"""
    Video topic or filename: "{clean_name}"
    Is YouTube Short ke liye ek catchy, high-CTR title (maximum 55 characters, jisme #Shorts shamil ho)
    aur ek short description (jisme 5 relevant hashtags hon) likho.
    Sirf valid JSON return karo:
    {{"title": "...", "description": "..."}}
    """
    try:
        res = ai_client.responses.create(model="gpt-astra", input=prompt)
        text = extract_response_text(res).strip()
        start = text.find("{")
        end = text.rfind("}") + 1
        data = json.loads(text[start:end])
        title = str(data.get("title", clean_name)).strip()[:100]
        if "#shorts" not in title.lower():
            title = f"{title[:88]} #Shorts".strip()
        description = str(data.get("description", f"{clean_name}\n\n#Shorts")).strip()
        return {"title": title, "description": description}
    except Exception as exc:
        print(f"GPT Astra fallback used: {exc}")
        fallback_title = f"{clean_name[:88]} #Shorts".strip()
        return {
            "title": fallback_title,
            "description": f"{clean_name}\n\n#Shorts #Trending #Viral",
        }


def resolve_video_item(item: dict) -> dict | None:
    mime = str(item.get("mimeType", ""))
    if mime.startswith("video/"):
        return {
            "download_id": item["id"],
            "move_id": item["id"],
            "name": item["name"],
            "is_shortcut": False,
        }

    if mime == "application/vnd.google-apps.shortcut":
        details = item.get("shortcutDetails") or {}
        target_id = details.get("targetId")
        target_mime = str(details.get("mimeType", ""))
        if target_id and (target_mime.startswith("video/") or not target_mime):
            return {
                "download_id": target_id,
                "move_id": item["id"],
                "name": item["name"],
                "is_shortcut": True,
            }

    return None


def run() -> None:
    uploaded_ids = load_uploaded_ids()
    uploaded_set = set(uploaded_ids)

    query = f"'{PENDING_FOLDER_ID}' in parents and trashed = false"
    results = (
        drive_service.files()
        .list(
            q=query,
            pageSize=20,
            orderBy="name",
            fields="files(id, name, mimeType, ownedByMe, shortcutDetails)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )
    all_items = results.get("files", [])
    print(f"Total items found in folder: {len(all_items)}")

    video = None
    for item in all_items:
        resolved = resolve_video_item(item)
        if not resolved:
            continue
        if resolved["download_id"] in uploaded_set or resolved["move_id"] in uploaded_set:
            print(f"Skipping already uploaded item: {resolved['name']} ({resolved['download_id']})")
            continue
        video = resolved
        break

    if not video:
        print("YT_Shorts_Queue folder mein koi nayi video nahi bachi.")
        return

    download_id = video["download_id"]
    move_id = video["move_id"]
    file_name = video["name"]
    local_path = "temp_short.mp4"

    try:
        print(
            f"Downloading video from Drive: {file_name} "
            f"(download_id={download_id}, shortcut={video['is_shortcut']})"
        )
        request = drive_service.files().get_media(fileId=download_id, supportsAllDrives=True)
        with io.FileIO(local_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request)
            done = False
            while not done:
                _, done = downloader.next_chunk()

        print("Generating title and description via GPT Astra...")
        seo = generate_seo(file_name)
        print(f"Title: {seo['title']}")

        print("Uploading video to YouTube...")
        body = {
            "snippet": {
                "title": seo["title"],
                "description": seo["description"],
                "categoryId": "22",
            },
            "status": {
                "privacyStatus": "public",
                "selfDeclaredMadeForKids": False,
            },
        }

        media = MediaFileUpload(local_path, chunksize=-1, resumable=True)
        yt_response = (
            youtube_service.videos()
            .insert(part="snippet,status", body=body, media_body=media)
            .execute()
        )
        print(f"Uploaded successfully! YouTube Video ID: {yt_response['id']}")

        uploaded_ids.extend([download_id, move_id])
        save_uploaded_ids(uploaded_ids)
        print(f"Saved IDs to {UPLOADED_IDS_FILE}.")

        # Shortcut ya file ko 'Uploaded' folder mein move karne ki koshish
        try:
            drive_service.files().update(
                fileId=move_id,
                addParents=UPLOADED_FOLDER_ID,
                removeParents=PENDING_FOLDER_ID,
                fields="id, parents",
                supportsAllDrives=True,
            ).execute()
            print("Moved item to Uploaded folder.")
        except HttpError as move_err:
            print(f"Warning: Could not move item in Drive (insufficient permission): {move_err}")
    finally:
        if os.path.exists(local_path):
            os.remove(local_path)


if __name__ == "__main__":
    run()
