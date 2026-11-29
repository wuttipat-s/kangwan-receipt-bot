from pydantic import BaseModel, Field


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
        default="", description="เล่มที่/เลขที่ใบกำกับภาษี"
    )
    vendor_name: str = Field(
        default="", description="ชื่อผู้ขายสินค้าหรือชื่อผู้ให้บริการ"
    )
    vendor_tax_id: str = Field(
        default="", description="เลขประจำตัวผู้เสียภาษี 13 หลัก"
    )
    amount: float | None = Field(
        default=None, description="มูลค่าสินค้า/บริการก่อน VAT (หรือยอดสุทธิกรณีบิลเงินสด)"
    )
    vat_amount: float | None = Field(
        default=None, description="จำนวนเงินภาษีมูลค่าเพิ่ม 7%"
    )
    is_complete: bool = Field(
        default=False, description="True เมื่อข้อมูลสำคัญครบถ้วนและชัดเจน"
    )
    missing_fields: list[str] = Field(
        default_factory=list, description="รายชื่อช่องที่อ่านไม่ออกหรือไม่ครบ"
    )


class SavedReceiptRecord(BaseModel):
    row_number: int
    drive_file_id: str
    drive_link: str
    site_code: str
    site_folder_name: str