import base64
import json
import os
import re
import httpx
from dotenv import load_dotenv
from app.schemas import ExtractedReceipt

load_dotenv()

SYSTEM_PROMPT = """คุณคือผู้เชี่ยวชาญด้านบัญชีภาษีอากรของประเทศไทย (บริษัท กังวานโฮม จำกัด)
หน้าที่ของคุณคืออ่านรูปภาพใบกำกับภาษี ใบเสร็จรับเงิน หรือบิลเงินสด แล้วสกัดข้อมูลออกมาเป็น JSON ตามโครงสร้างที่กำหนดอย่างแม่นยำ

กฎการสกัดข้อมูล:
1. doc_type: ระบุเป็น "ใบกำกับภาษี" (ถ้ามีคำว่าใบกำกับภาษี/Tax Invoice และมีเลขผู้เสียภาษี/VAT), "บิลเงินสดไม่มี VAT" (ถ้าเป็นบิลเงินสด ใบส่งของ หรือร้านค้ารายย่อยที่ไม่มี VAT), หรือ "ไม่ใช่บิล" (ถ้ารูปไม่เกี่ยวข้องกับใบเสร็จ)
2. invoice_date: แปลงวันที่เป็นรูปแบบ DD/MM/YYYY โดยใช้ปี พ.ศ. 4 หลักเสมอ (เช่น ถ้าในบิลเขียน 15/10/2026 หรือ 15/10/69 ให้แปลงเป็น "15/10/2569")
3. tax_period: ดึงเดือนและปี พ.ศ. จากวันที่บิล เป็นรูปแบบ "MM-YYYY" (เช่น "10-2569")
4. book_doc_no: ดึงเล่มที่/เลขที่เอกสาร (เช่น "001/12345" หรือ "IV6910-0089") หากมีเฉพาะเลขที่ให้ใส่เฉพาะเลขที่
5. vendor_name: ชื่อเต็มของบริษัท ห้างหุ้นส่วน หรือร้านค้าผู้ขาย (ไม่ต้องใส่คำว่า "ชื่อผู้ขาย:")
6. vendor_tax_id: เลขประจำตัวผู้เสียภาษี 13 หลักของผู้ขาย (ตัวเลขติดกัน 13 หลัก ไม่มีขีดคั่น) หากไม่มีให้ใส่ ""
7. amount: มูลค่าสินค้าหรือบริการ "ก่อนรวมภาษีมูลค่าเพิ่ม" (ตัวเลขทศนิยม 2 ตำแหน่ง) กรณีเป็น "บิลเงินสดไม่มี VAT" ให้ใส่ยอดเงินรวมสุทธิของบิลนั้น
8. vat_amount: จำนวนเงินภาษีมูลค่าเพิ่ม 7% (ตัวเลขทศนิยม 2 ตำแหน่ง) กรณีเป็น "บิลเงินสดไม่มี VAT" ให้ใส่ null
9. is_complete และ missing_fields:
   - กรณี "ใบกำกับภาษี": ต้องมีครบทั้ง 6 ช่อง ได้แก่ "วัน/เดือน/ปี", "เล่มที่/เลขที่", "ชื่อผู้ขาย", "เลขประจำตัวผู้เสียภาษี", "มูลค่าสินค้า/บริการ", "จำนวนเงินภาษีมูลค่าเพิ่ม" หากขาดช่องใดหรือภาพเบลอจนอ่านไม่ออก ให้ใส่ is_complete = false และระบุชื่อช่องที่ขาดลงใน missing_fields
   - กรณี "บิลเงินสดไม่มี VAT": ให้ใส่ is_complete = false และใส่ "ไม่มี VAT (บิลเงินสด)" ลงใน missing_fields (และระบุช่องอื่นเพิ่มหากขาดวันที่/ชื่อร้าน/ยอดเงิน)

ตอบกลับเป็น JSON ล้วนเท่านั้น ห้ามมีข้อความอธิบายอื่นปน:
{
  "doc_type": "ใบกำกับภาษี",
  "invoice_date": "15/10/2569",
  "tax_period": "10-2569",
  "book_doc_no": "",
  "vendor_name": "",
  "vendor_tax_id": "",
  "amount": 0.00,
  "vat_amount": 0.00,
  "is_complete": true,
  "missing_fields": []
}"""


def extract_receipt_from_bytes(image_bytes: bytes, mime_type: str = "image/jpeg") -> ExtractedReceipt:
    base_url = os.getenv("AIUP_BASE_URL", "").rstrip("/")
    api_key = os.getenv("AIUP_API_KEY", "")
    model = os.getenv("AIUP_VISION_MODEL", "gemini-3.8-flash")

    b64_image = base64.b64encode(image_bytes).decode("utf-8")

    payload = {
        "model": model,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "สกัดข้อมูลจากใบเสร็จในภาพนี้เป็น JSON"},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime_type};base64,{b64_image}"},
                    },
                ],
            },
        ],
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    with httpx.Client(timeout=60.0) as client:
        response = client.post(f"{base_url}/chat/completions", json=payload, headers=headers)
        response.raise_for_status()
        result = response.json()

    if "choices" not in result:
        raise ValueError(f"AIUP API Error: {json.dumps(result, ensure_ascii=False)}")

    raw_text = result["choices"][0]["message"]["content"].strip()
    cleaned_json = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.MULTILINE).strip()
    data = json.loads(cleaned_json)
    return ExtractedReceipt(**data)