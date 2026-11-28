import os
import io
import json
from openai import OpenAI
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload, MediaFileUpload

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
        text = res.output_text.strip()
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


def run() -> None:
    # YT_Shorts_Queue se 1 video uthana
    query = (
        f"'{PENDING_FOLDER_ID}' in parents "
        f"and mimeType contains 'video/' and trashed = false"
    )
    results = (
        drive_service.files()
        .list(q=query, pageSize=1, orderBy="name", fields="files(id, name)")
        .execute()
    )
    files = results.get("files", [])

    if not files:
        print("YT_Shorts_Queue folder mein koi video nahi bacha.")
        return

    video = files[0]
    file_id = video["id"]
    file_name = video["name"]
    local_path = "temp_short.mp4"

    print(f"Downloading video from Drive: {file_name} ({file_id})")
    request = drive_service.files().get_media(fileId=file_id)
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

    # Video ko 'Uploaded' folder mein move karna
    drive_service.files().update(
        fileId=file_id,
        addParents=UPLOADED_FOLDER_ID,
        removeParents=PENDING_FOLDER_ID,
        fields="id, parents",
    ).execute()
    print("Moved video to Uploaded folder.")

    if os.path.exists(local_path):
        os.remove(local_path)


if __name__ == "__main__":
    run()