import os
from dotenv import load_dotenv
from google.oauth2 import service_account
from googleapiclient.discovery import build

load_dotenv()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]


def verify_google_workspace():
    creds_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
    spreadsheet_id = os.getenv("GOOGLE_SPREADSHEET_ID")
    root_folder_id = os.getenv("GOOGLE_DRIVE_ROOT_FOLDER_ID")
    pending_folder_id = os.getenv("GOOGLE_DRIVE_PENDING_FOLDER_ID")

    creds = service_account.Credentials.from_service_account_file(
        creds_path, scopes=SCOPES
    )

    # 1. ทดสอบ Google Sheets
    sheets_service = build("sheets", "v4", credentials=creds)
    meta = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    sheet_titles = [s["properties"]["title"] for s in meta.get("sheets", [])]
    print(f"✅ เชื่อมต่อ Google Sheets สำเร็จ: '{meta['properties']['title']}'")
    print(f"   แท็บที่พบทั้งหมด: {sheet_titles}")

    required_tabs = ["ตรวจสอบรูป", "ฐานข้อมูลภาษีซื้อ", "ใบรายงานภาษีซื้อ", "ตั้งค่าสิทธิ์และไซต์งาน"]
    missing_tabs = [t for t in required_tabs if t not in sheet_titles]
    if missing_tabs:
        print(f"⚠️ คำเตือน: ยังขาดแท็บชื่อ {missing_tabs}")
    else:
        # ลองอ่านข้อมูลตั้งค่าไซต์งานจากแท็บที่ 4
        res = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="'ตั้งค่าสิทธิ์และไซต์งาน'!H1:J5")
            .execute()
        )
        print(f"   ตัวอย่างข้อมูลไซต์งาน: {res.get('values', [])}")

    # 2. ทดสอบ Google Drive
    drive_service = build("drive", "v3", credentials=creds)
    for label, fid in [("Root Folder", root_folder_id), ("Pending Folder", pending_folder_id)]:
        folder = drive_service.files().get(fileId=fid, fields="id, name").execute()
        print(f"✅ เชื่อมต่อ Drive ({label}) สำเร็จ: '{folder['name']}'")


if __name__ == "__main__":
    verify_google_workspace()