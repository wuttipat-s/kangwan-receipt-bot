import io
import os
import re
from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload
from app.schemas import ExtractedReceipt, SavedReceiptRecord

load_dotenv()

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# แมปชื่อฟิลด์ที่ขาด (ภาษาไทย) เข้ากับหมายเลขคอลัมน์ (0-based) ในแท็บ "ตรวจสอบรูป"
MISSING_FIELD_COL_MAP = {
    "วัน/เดือน/ปี": 1,               # คอลัมน์ B
    "เล่มที่/เลขที่": 2,             # คอลัมน์ C
    "ชื่อผู้ขาย": 3,                 # คอลัมน์ D
    "เลขประจำตัวผู้เสียภาษี": 4,     # คอลัมน์ E
    "มูลค่าสินค้า/บริการ": 5,        # คอลัมน์ F
    "จำนวนเงินภาษีมูลค่าเพิ่ม": 6,   # คอลัมน์ G
    "ไม่มี VAT (บิลเงินสด)": 6,     # ไฮไลต์ช่อง VAT ให้ธุรการสังเกตง่าย
}


class GoogleWorkspaceService:
    def __init__(self):
        self.spreadsheet_id = os.getenv("GOOGLE_SPREADSHEET_ID")
        self.root_folder_id = os.getenv("GOOGLE_DRIVE_ROOT_FOLDER_ID")
        self.pending_folder_id = os.getenv("GOOGLE_DRIVE_PENDING_FOLDER_ID")

        client_id = os.getenv("GOOGLE_CLIENT_ID")
        client_secret = os.getenv("GOOGLE_CLIENT_SECRET")
        refresh_token = os.getenv("GOOGLE_REFRESH_TOKEN")

        if client_id and client_secret and refresh_token:
            creds = Credentials(
                token=None,
                refresh_token=refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=client_id,
                client_secret=client_secret,
                scopes=SCOPES,
            )
            creds.refresh(Request())
        else:
            creds_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "service_account.json")
            creds = service_account.Credentials.from_service_account_file(
                creds_path, scopes=SCOPES
            )

        self.sheets = build("sheets", "v4", credentials=creds)
        self.drive = build("drive", "v3", credentials=creds)
        self._pending_sheet_id_cache: int | None = None

    # ---------------------------------------------------------
    # 1. ตรวจสอบสิทธิ์โฟร์แมนและรายชื่อไซต์งาน (แท็บที่ 4)
    # ---------------------------------------------------------
    def get_foreman_name(self, line_user_id: str) -> str | None:
        """คืนค่าชื่อโฟร์แมนหาก LINE User ID มีสิทธิ์ Active ในแท็บ 'ตั้งค่าสิทธิ์และไซต์งาน'"""
        res = (
            self.sheets.spreadsheets()
            .values()
            .get(spreadsheetId=self.spreadsheet_id, range="'ตั้งค่าสิทธิ์และไซต์งาน'!D2:F100")
            .execute()
        )
        for row in res.get("values", []):
            if len(row) >= 3:
                uid, name, status = row[0].strip(), row[1].strip(), row[2].strip().lower()
                if uid == line_user_id and status == "active":
                    return name
        return None

    def get_active_sites(self) -> dict[str, str]:
        """คืนค่า Dict เช่น {'A1': 'A1_เชียงราย', 'A2': 'A2_เชียงคำ', 'A3': 'A3_พะเยา'}"""
        res = (
            self.sheets.spreadsheets()
            .values()
            .get(spreadsheetId=self.spreadsheet_id, range="'ตั้งค่าสิทธิ์และไซต์งาน'!H2:J50")
            .execute()
        )
        sites = {}
        for row in res.get("values", []):
            if len(row) >= 3:
                code, folder_name, status = row[0].strip().upper(), row[1].strip(), row[2].strip().lower()
                if code and status == "active":
                    sites[code] = folder_name
        return sites

    # ---------------------------------------------------------
    # 2. จัดการโฟลเดอร์และไฟล์ภาพบน Google Drive
    # ---------------------------------------------------------
    def _get_or_create_folder(self, folder_name: str, parent_id: str) -> str:
        safe_name = folder_name.replace("'", "\\'")
        query = (
            f"name = '{safe_name}' and '{parent_id}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        )
        res = self.drive.files().list(q=query, fields="files(id, name)", pageSize=1).execute()
        files = res.get("files", [])
        if files:
            return files[0]["id"]

        metadata = {
            "name": folder_name,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        }
        created = self.drive.files().create(body=metadata, fields="id").execute()
        return created["id"]

    def upload_to_pending(self, image_bytes: bytes, filename: str, mime_type: str = "image/jpeg") -> str:
        """อัปโหลดภาพพักในโฟลเดอร์ _Pending_Site และคืนค่า file_id"""
        media = MediaIoBaseUpload(io.BytesIO(image_bytes), mimetype=mime_type, resumable=False)
        metadata = {"name": filename, "parents": [self.pending_folder_id]}
        uploaded = self.drive.files().create(body=metadata, media_body=media, fields="id").execute()
        return uploaded["id"]

    def move_to_final_folder(
        self, file_id: str, tax_period: str, site_folder_name: str, new_filename: str | None = None
    ) -> str:
        """ย้ายไฟล์จาก _Pending_Site ไปยังโฟลเดอร์ 'เดือน-ปีภาษี > ชื่อไซต์งาน' และคืนค่า webViewLink"""
        period_folder = tax_period.strip() if tax_period.strip() else "ไม่ระบุเดือนภาษี"
        period_folder_id = self._get_or_create_folder(period_folder, self.root_folder_id)
        site_folder_id = self._get_or_create_folder(site_folder_name, period_folder_id)

        file_meta = self.drive.files().get(fileId=file_id, fields="parents").execute()
        previous_parents = ",".join(file_meta.get("parents", []))

        update_body = {"name": new_filename} if new_filename else {}
        moved = (
            self.drive.files()
            .update(
                fileId=file_id,
                addParents=site_folder_id,
                removeParents=previous_parents,
                body=update_body,
                fields="id, webViewLink",
            )
            .execute()
        )
        return moved["webViewLink"]

    def delete_drive_file(self, file_id: str) -> None:
        """ลบไฟล์ภาพออกจาก Google Drive (ใช้เมื่อโฟร์แมนกดปุ่ม 'ถ่ายรูปส่งใหม่')"""
        try:
            self.drive.files().delete(fileId=file_id).execute()
        except Exception:
            pass

    # ---------------------------------------------------------
    # 3. บันทึก / ไฮไลต์สี / ลบแถว ในแท็บ "ตรวจสอบรูป"
    # ---------------------------------------------------------
    def _get_pending_sheet_id(self) -> int:
        if self._pending_sheet_id_cache is not None:
            return self._pending_sheet_id_cache
        meta = self.sheets.spreadsheets().get(spreadsheetId=self.spreadsheet_id).execute()
        for s in meta.get("sheets", []):
            if s["properties"]["title"] == "ตรวจสอบรูป":
                self._pending_sheet_id_cache = s["properties"]["sheetId"]
                return self._pending_sheet_id_cache
        raise ValueError("ไม่พบแท็บชื่อ 'ตรวจสอบรูป' ใน Google Sheets")

    def append_pending_row(
        self,
        receipt: ExtractedReceipt,
        site_code: str,
        site_folder_name: str,
        drive_file_id: str,
        drive_link: str,
        foreman_name: str,
    ) -> SavedReceiptRecord:
        """เพิ่มข้อมูลลงแท็บ 'ตรวจสอบรูป' (คอลัมน์ A:M) และไฮไลต์สีเหลืองช่องที่ขาด"""
        status_text = "ครบถ้วน" if receipt.is_complete else "ข้อมูลไม่ครบ-รอธุรการตรวจ"

        row_values = [
            "",  # A: ลำดับที่ (อัปเดตเลขแถวหลังทราบตำแหน่ง)
            receipt.invoice_date,
            receipt.book_doc_no,
            receipt.vendor_name,
            str(receipt.vendor_tax_id),
            receipt.amount if receipt.amount is not None else "",
            receipt.vat_amount if receipt.vat_amount is not None else "",
            site_folder_name,
            str(receipt.tax_period),
            drive_link,
            receipt.doc_type,
            status_text,
            foreman_name,
        ]

        append_res = (
            self.sheets.spreadsheets()
            .values()
            .append(
                spreadsheetId=self.spreadsheet_id,
                range="'ตรวจสอบรูป'!A:M",
                valueInputOption="RAW",
                insertDataOption="INSERT_ROWS",
                body={"values": [row_values]},
            )
            .execute()
        )

        updated_range = append_res.get("updates", {}).get("updatedRange", "")
        match = re.search(r"!A(\d+):", updated_range)
        row_number = int(match.group(1)) if match else 2

        sheet_id = self._get_pending_sheet_id()
        requests = [
            {
                "updateCells": {
                    "rows": [{"values": [{"userEnteredValue": {"numberValue": row_number - 1}}]}],
                    "fields": "userEnteredValue",
                    "start": {"sheetId": sheet_id, "rowIndex": row_number - 1, "columnIndex": 0},
                }
            }
        ]

        highlighted_cols = set()
        for field in receipt.missing_fields:
            col_idx = MISSING_FIELD_COL_MAP.get(field)
            if col_idx is not None:
                highlighted_cols.add(col_idx)

        for col_idx in highlighted_cols:
            requests.append(
                {
                    "repeatCell": {
                        "range": {
                            "sheetId": sheet_id,
                            "startRowIndex": row_number - 1,
                            "endRowIndex": row_number,
                            "startColumnIndex": col_idx,
                            "endColumnIndex": col_idx + 1,
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": {"red": 1.0, "green": 0.949, "blue": 0.8}
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor",
                    }
                }
            )

        self.sheets.spreadsheets().batchUpdate(
            spreadsheetId=self.spreadsheet_id, body={"requests": requests}
        ).execute()

        return SavedReceiptRecord(
            row_number=row_number,
            drive_file_id=drive_file_id,
            drive_link=drive_link,
            site_code=site_code,
            site_folder_name=site_folder_name,
        )

    def rollback_pending_receipt(self, row_number: int, drive_file_id: str) -> None:
        """ลบแถวร่างในแท็บ 'ตรวจสอบรูป' และลบภาพใน Drive เมื่อโฟร์แมนกด 'ถ่ายรูปส่งใหม่'"""
        self.delete_drive_file(drive_file_id)
        sheet_id = self._get_pending_sheet_id()
        self.sheets.spreadsheets().batchUpdate(
            spreadsheetId=self.spreadsheet_id,
            body={
                "requests": [
                    {
                        "deleteDimension": {
                            "range": {
                                "sheetId": sheet_id,
                                "dimension": "ROWS",
                                "startIndex": row_number - 1,
                                "endIndex": row_number,
                            }
                        }
                    }
                ]
            },
        ).execute()

    def confirm_admin_fix(self, row_number: int) -> None:
        """อัปเดตสถานะเมื่อโฟร์แมนกดปุ่ม 'ปล่อยให้ธุรการแก้'"""
        self.sheets.spreadsheets().values().update(
            spreadsheetId=self.spreadsheet_id,
            range=f"'ตรวจสอบรูป'!L{row_number}",
            valueInputOption="RAW",
            body={"values": [["ยืนยันส่ง-รอธุรการแก้จากรูป"]]},
        ).execute()