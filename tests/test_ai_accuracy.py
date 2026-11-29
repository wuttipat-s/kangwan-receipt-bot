import base64
import json
import os
import sys
from pathlib import Path
import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()


class ExtractedReceipt(BaseModel):
    doc_type: str = Field(
        description="ประเภทเอกสาร: 'ใบกำกับภาษี', 'บิลเงินสดไม่มี VAT', หรือ 'ไม่ใช่บิล'"
    )
    invoice_date: str = Field(
        default="", description="วัน/เดือน/ปี รูปแบบ DD/MM/YYYY (ปี พ.ศ. เช่น 15/10/2569)"
    )
    tax_period: str = Field(
        default="", description="เดือน/ปีภาษี รูปแบบ MM-YYYY (ปี พ.ศ. เช่น 10-2569)"
    )
    book_doc_no: str = Field(
        default="", description="เล่มที่/เลขที่ใบกำกับภาษี (เว้นว่างหากเป็นบิลเงินสดไม่มี VAT)"
    )
    vendor_name: str = Field(
        default="", description="ชื่อผู้ขายสินค้าหรือชื่อผู้ให้บริการ"
    )
    vendor_tax_id: str = Field(
        default="", description="เลขประจำตัวผู้เสียภาษี 13 หลักติดกันไม่มีขีด (เว้นว่างหากไม่มี)"
    )
    amount: float | None = Field(
        default=None, description="มูลค่าสินค้า/บริการก่อน VAT (หรือยอดรวมสุทธิสำหรับบิลเงินสดไม่มี VAT)"
    )
    vat_amount: float | None = Field(
        default=None, description="จำนวนเงินภาษีมูลค่าเพิ่ม 7% (เว้นว่าง/null หากไม่มี VAT)"
    )
    is_complete: bool = Field(
        default=False, description="True เมื่อข้อมูลสำคัญครบถ้วนและชัดเจน"
    )
    missing_fields: list[str] = Field(
        default_factory=list,
        description="รายชื่อช่องภาษาไทยที่อ่านไม่ออกหรือไม่ครบ เช่น ['เลขที่ใบกำกับภาษี', 'เลขประจำตัวผู้เสียภาษี']",
    )


SYSTEM_PROMPT = """คุณคือผู้เชี่ยวชาญด้านบัญชีภาษีซื้อของบริษัทรับเหมาก่อสร้างในประเทศไทย (บริษัท กังวานโฮม จำกัด)
หน้าที่ของคุณคืออ่านรูปภาพใบเสร็จหรือใบกำกับภาษี แล้วสกัดข้อมูลออกมาเป็น JSON เท่านั้น ห้ามมีข้อความอธิบายนอก JSON

กติกาการสกัดข้อมูล:
1. doc_type:
   - หากมีคำว่า "ใบกำกับภาษี" หรือแสดงยอดภาษีมูลค่าเพิ่ม (VAT 7%) ให้ระบุเป็น "ใบกำกับภาษี"
   - หากเป็นบิลเงินสด ใบส่งของ หรือใบเสร็จรับเงินทั่วไปที่ไม่มี VAT ให้ระบุเป็น "บิลเงินสดไม่มี VAT"
   - หากภาพเบลอจนอ่านไม่ได้เลย หรือไม่ใช่รูปบิล/ใบเสร็จ ให้ระบุเป็น "ไม่ใช่บิล"
2. invoice_date และ tax_period:
   - แปลงวันที่เป็นรูปแบบ DD/MM/YYYY โดยใช้ปี พ.ศ. เสมอ (หากในบิลเป็น ค.ศ. 2026 ให้บวก 543 เป็น 2569)
   - tax_period ให้ดึงเฉพาะเดือนและปี พ.ศ. เป็นรูปแบบ MM-YYYY (เช่น วันที่ 15/10/2569 -> tax_period คือ "10-2569")
3. book_doc_no (เล่มที่/เลขที่):
   - ดึงเลขที่ใบกำกับภาษี (หากมีทั้งเล่มที่และเลขที่ ให้เชื่อมด้วย / เช่น "001/12345")
   - หากเป็น "บิลเงินสดไม่มี VAT" ให้คืนค่า ""
4. vendor_name: ชื่อร้านค้า บริษัท หรือห้างหุ้นส่วนจำกัดผู้ขาย
5. vendor_tax_id:
   - ดึงเลขประจำตัวผู้เสียภาษี 13 หลักของร้านค้า (ลบขีด - และช่องว่างออกให้เหลือตัวเลข 13 หลักติดกัน ระวังอย่าหยิบเลข 01055... หรือเลข 13 หลักของบริษัท กังวานโฮม จำกัด มาใส่)
   - หากเป็น "บิลเงินสดไม่มี VAT" หรือในบิลไม่มีระบุ ให้คืนค่า ""
6. amount และ vat_amount:
   - กรณี "ใบกำกับภาษี": amount คือยอดมูลค่าสินค้า/บริการก่อนรวม VAT (Exclude VAT) และ vat_amount คือยอดภาษีมูลค่าเพิ่ม 7%
   - กรณี "บิลเงินสดไม่มี VAT": amount คือยอดเงินรวมสุทธิ และ vat_amount ให้คืนค่า null
7. missing_fields และ is_complete:
   - สำหรับ "ใบกำกับภาษี" ต้องมีครบทั้ง 6 ช่อง: ["วัน/เดือน/ปี", "เล่มที่/เลขที่", "ชื่อผู้ขาย", "เลขประจำตัวผู้เสียภาษี", "มูลค่าสินค้า/บริการ", "จำนวนเงินภาษีมูลค่าเพิ่ม"] ช่องไหนอ่านไม่ออกหรือไม่มีในภาพให้ใส่ชื่อช่องนั้นลงใน missing_fields
   - สำหรับ "บิลเงินสดไม่มี VAT" ให้ใส่ "ไม่มี VAT (บิลเงินสด)" ลงใน missing_fields เสมอ เพื่อให้ระบบแจ้งเตือนโฟร์แมนและส่งต่อให้ธุรการตรวจสอบ
   - is_complete จะเป็น true ก็ต่อเมื่อ doc_type == "ใบกำกับภาษี" และ missing_fields ว่างเปล่า []

รูปแบบ JSON ที่ต้องตอบกลับ:
{
  "doc_type": "ใบกำกับภาษี",
  "invoice_date": "15/10/2569",
  "tax_period": "10-2569",
  "book_doc_no": "IV6910-0045",
  "vendor_name": "บริษัท วัสดุภัณฑ์เชียงราย จำกัด",
  "vendor_tax_id": "0575560001234",
  "amount": 10000.00,
  "vat_amount": 700.00,
  "is_complete": true,
  "missing_fields": []
}"""


def encode_image_to_data_url(image_path: str) -> str:
    ext = Path(image_path).suffix.lower().lstrip(".")
    mime = "image/jpeg" if ext in ["jpg", "jpeg"] else f"image/{ext}"
    with open(image_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("utf-8")
    return f"data:{mime};base64,{b64}"


def extract_receipt_with_aiup(image_path: str) -> ExtractedReceipt:
    api_key = os.getenv("AIUP_API_KEY")
    base_url = os.getenv("AIUP_BASE_URL", "https://gen.ai.kku.ac.th/upacth/api/v1").rstrip("/")
    model = os.getenv("AIUP_VISION_MODEL")

    if not api_key or not model:
        raise ValueError("กรุณาระบุ AIUP_API_KEY และ AIUP_VISION_MODEL ในไฟล์ .env")

    data_url = encode_image_to_data_url(image_path)

    payload = {
        "model": model,
        "temperature": 0.1,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "สกัดข้อมูลจากภาพใบเสร็จนี้เป็น JSON ตามกติกา"},
                    {"type": "image_url", "image_url": {"url": data_url}},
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

    raw_text = result["choices"][0]["message"]["content"].strip()
    # ลบ markdown code block หากโมเดลแนบมา
    if raw_text.startswith("```"):
        raw_text = raw_text.split("\n", 1)[1]
        raw_text = raw_text.rsplit("```", 1)[0].strip()

    parsed_dict = json.loads(raw_text)
    return ExtractedReceipt(**parsed_dict)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("วิธีใช้งาน: python tests/test_ai_accuracy.py sample_receipts/ชื่อไฟล์รูป.jpg")
        sys.exit(1)

    img_file = sys.argv[1]
    print(f"🔍 กำลังส่งภาพ '{img_file}' เข้า AIUP API...")
    try:
        data = extract_receipt_with_aiup(img_file)
        print("\n✅ ผลลัพธ์ที่ AI สกัดได้ (แมปเข้าคอลัมน์ B–G):")
        print(json.dumps(data.model_dump(), ensure_ascii=False, indent=2))
        print("-" * 50)
        if data.doc_type == "ไม่ใช่บิล":
            print("สถานะบน LINE OA: ❌ แจ้งเตือนภาพไม่ชัดเจน กรุณาถ่ายส่งใหม่")
        elif data.is_complete:
            print("สถานะบน LINE OA: ✅ ข้อมูลครบ 100% แจ้งบันทึกสำเร็จทันที")
        else:
            print(f"สถานะบน LINE OA: ⚠️ ข้อมูลไม่ครบ ({', '.join(data.missing_fields)})")
            print("   -> แสดงปุ่ม Quick Reply: [ถ่ายรูปส่งใหม่] | [ปล่อยให้ธุรการแก้]")
    except Exception as e:
        print(f"❌ เกิดข้อผิดพลาดในการเชื่อมต่อ AIUP API: {e}")