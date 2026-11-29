import os
import time
from datetime import datetime
from urllib.parse import parse_qs
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    MessagingApiBlob,
    PostbackAction,
    QuickReply,
    QuickReplyItem,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import (
    ImageMessageContent,
    MessageEvent,
    PostbackEvent,
    TextMessageContent,
)
from app.ai_service import extract_receipt_from_bytes
from app.google_service import GoogleWorkspaceService
from app.schemas import ExtractedReceipt

load_dotenv()

LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")

app = FastAPI(title="Kangwan Home Receipt Bot")
handler = WebhookHandler(LINE_CHANNEL_SECRET)
configuration = Configuration(access_token=LINE_CHANNEL_ACCESS_TOKEN)
google_service = GoogleWorkspaceService()

# เก็บสถานะชั่วคราวในหน่วยความจำ (TTL 10 นาที)
# 1. โฟร์แมนพิมพ์รหัสไซต์ไว้ล่วงหน้าก่อนส่งรูป: {user_id: {"site_code": "A1", "ts": 1700000000}}
preselected_sites: dict[str, dict] = {}
# 2. โฟร์แมนส่งรูปเข้ามาก่อน และรอจิ้มปุ่มเลือกไซต์งาน: {user_id: {"file_id": ..., "receipt": ..., "foreman": ..., "ts": ...}}
pending_site_receipts: dict[str, dict] = {}

STATE_TTL_SECONDS = 600


def _cleanup_expired_states() -> None:
    now = time.time()
    for uid in [k for k, v in preselected_sites.items() if now - v["ts"] > STATE_TTL_SECONDS]:
        preselected_sites.pop(uid, None)
    for uid in [k for k, v in pending_site_receipts.items() if now - v["ts"] > STATE_TTL_SECONDS]:
        item = pending_site_receipts.pop(uid, None)
        if item:
            google_service.delete_drive_file(item["file_id"])


def _reply_text(reply_token: str, text: str, quick_reply: QuickReply | None = None) -> None:
    with ApiClient(configuration) as api_client:
        line_bot_api = MessagingApi(api_client)
        line_bot_api.reply_message(
            ReplyMessageRequest(
                reply_token=reply_token,
                messages=[TextMessage(text=text, quick_reply=quick_reply)],
            )
        )


def _finalize_receipt_to_workspace(
    reply_token: str,
    file_id: str,
    receipt: ExtractedReceipt,
    site_code: str,
    site_folder_name: str,
    foreman_name: str,
) -> None:
    date_part = receipt.invoice_date.replace("/", "-") if receipt.invoice_date else datetime.now().strftime("%d-%m-%Y")
    doc_part = receipt.book_doc_no.replace("/", "-").replace(" ", "") if receipt.book_doc_no else datetime.now().strftime("%H%M%S")
    clean_filename = f"{date_part}_{site_code}_{doc_part}.jpg"

    drive_link = google_service.move_to_final_folder(
        file_id=file_id,
        tax_period=receipt.tax_period,
        site_folder_name=site_folder_name,
        new_filename=clean_filename,
    )

    saved = google_service.append_pending_row(
        receipt=receipt,
        site_code=site_code,
        site_folder_name=site_folder_name,
        drive_file_id=file_id,
        drive_link=drive_link,
        foreman_name=foreman_name,
    )

    amount_str = f"{receipt.amount:,.2f}" if receipt.amount is not None else "-"
    vat_str = f"{receipt.vat_amount:,.2f}" if receipt.vat_amount is not None else "-"

    summary = (
        f"🧾 บันทึกบิลเข้าตารางตรวจสอบแล้ว\n"
        f"• ไซต์งาน: {site_folder_name}\n"
        f"• ประเภท: {receipt.doc_type}\n"
        f"• วันที่: {receipt.invoice_date or '-'}\n"
        f"• เล่มที่/เลขที่: {receipt.book_doc_no or '-'}\n"
        f"• ผู้ขาย: {receipt.vendor_name or '-'}\n"
        f"• เลขผู้เสียภาษี: {receipt.vendor_tax_id or '-'}\n"
        f"• ยอดก่อน VAT: {amount_str} บาท\n"
        f"• VAT 7%: {vat_str} บาท"
    )

    if receipt.is_complete:
        _reply_text(reply_token, f"✅ {summary}\n\nข้อมูลครบถ้วน ส่งต่อให้ธุรการตรวจสอบแล้วครับ")
    else:
        missing_txt = ", ".join(receipt.missing_fields) if receipt.missing_fields else "ข้อมูลบางส่วนไม่ชัดเจน"
        warning_msg = (
            f"⚠️ {summary}\n\n"
            f"หมายเหตุ: {missing_txt}\n"
            f"หากบิลถ่ายไม่ชัดสามารถกด 'ถ่ายรูปส่งใหม่' หรือกด 'ปล่อยให้ธุรการแก้' ได้ด้านล่างครับ"
        )
        qr = QuickReply(
            items=[
                QuickReplyItem(
                    action=PostbackAction(
                        label="📸 ถ่ายรูปส่งใหม่",
                        data=f"action=retake&row={saved.row_number}&file_id={saved.drive_file_id}",
                        display_text="ถ่ายรูปส่งใหม่",
                    )
                ),
                QuickReplyItem(
                    action=PostbackAction(
                        label="📝 ปล่อยให้ธุรการแก้",
                        data=f"action=admin_fix&row={saved.row_number}",
                        display_text="ปล่อยให้ธุรการแก้",
                    )
                ),
            ]
        )
        _reply_text(reply_token, warning_msg, quick_reply=qr)


@app.get("/")
@app.get("/health")
def health_check():
    return {"status": "ok", "service": "kangwan-receipt-bot"}


@app.post("/callback")
async def line_webhook(request: Request, x_line_signature: str = Header(None)):
    if not x_line_signature:
        raise HTTPException(status_code=400, detail="Missing X-Line-Signature")
    body = await request.body()
    try:
        handler.handle(body.decode("utf-8"), x_line_signature)
    except InvalidSignatureError:
        raise HTTPException(status_code=400, detail="Invalid signature")
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def handle_text_message(event: MessageEvent):
    _cleanup_expired_states()
    user_id = event.source.user_id
    text = event.message.text.strip()

    foreman_name = google_service.get_foreman_name(user_id)
    if not foreman_name:
        _reply_text(
            event.reply_token,
            f"⛔ บัญชีของคุณยังไม่ได้รับสิทธิ์ส่งบิล\nกรุณาส่งรหัสด้านล่างนี้ให้แอดมินเพิ่มสิทธิ์ในระบบ:\n{user_id}",
        )
        return

    sites = google_service.get_active_sites()
    code_candidate = text.upper()

    # ตรวจสอบว่าข้อความตรงกับรหัสไซต์งาน (เช่น A1, A2, A3) หรือชื่อโฟลเดอร์ไซต์หรือไม่
    matched_code = None
    if code_candidate in sites:
        matched_code = code_candidate
    else:
        for code, folder_name in sites.items():
            if text == folder_name or text.upper().startswith(code + "_"):
                matched_code = code
                break

    if matched_code:
        # กรณี A: โฟร์แมนเพิ่งส่งรูปเข้ามาก่อนหน้า และพิมพ์รหัสไซต์ตามหลัง
        if user_id in pending_site_receipts:
            pending_data = pending_site_receipts.pop(user_id)
            _finalize_receipt_to_workspace(
                reply_token=event.reply_token,
                file_id=pending_data["file_id"],
                receipt=pending_data["receipt"],
                site_code=matched_code,
                site_folder_name=sites[matched_code],
                foreman_name=foreman_name,
            )
            return

        # กรณี B: โฟร์แมนพิมพ์รหัสไซต์ไว้ล่วงหน้าก่อนส่งรูป
        preselected_sites[user_id] = {"site_code": matched_code, "ts": time.time()}
        _reply_text(
            event.reply_token,
            f"📍 เลือกไซต์งาน {sites[matched_code]} เรียบร้อยครับ\nส่งรูปถ่ายใบเสร็จ/ใบกำกับภาษีเข้ามาได้เลย (ภายใน 10 นาที)",
        )
        return

    site_list_str = "\n".join([f"• พิมพ์ {c} = {name}" for c, name in sites.items()])
    _reply_text(
        event.reply_token,
        f"สวัสดีครับคุณ{foreman_name} 👷‍♂️\nวิธีส่งบิลเข้าบัญชี:\n1. ส่งรูปถ่ายใบเสร็จเข้ามาในแชทนี้ได้เลย แล้วจิ้มปุ่มเลือกไซต์งาน\n2. หรือพิมพ์รหัสไซต์ก่อนส่งรูป:\n{site_list_str}",
    )


@handler.add(MessageEvent, message=ImageMessageContent)
def handle_image_message(event: MessageEvent):
    _cleanup_expired_states()
    user_id = event.source.user_id

    foreman_name = google_service.get_foreman_name(user_id)
    if not foreman_name:
        _reply_text(
            event.reply_token,
            f"⛔ บัญชีของคุณยังไม่ได้รับสิทธิ์ส่งบิล\nกรุณาส่งรหัสด้านล่างนี้ให้แอดมินเพิ่มสิทธิ์ในระบบ:\n{user_id}",
        )
        return

    # 1. ดาวน์โหลดรูปภาพจากเซิร์ฟเวอร์ LINE
    with ApiClient(configuration) as api_client:
        blob_api = MessagingApiBlob(api_client)
        image_bytes = bytes(blob_api.get_message_content(event.message.id))

    # 2. อัปโหลดพักไว้ในโฟลเดอร์ _Pending_Site และส่งให้ AI อ่านข้อมูล
    temp_filename = f"pending_{event.message.id}.jpg"
    file_id = google_service.upload_to_pending(image_bytes, temp_filename, "image/jpeg")

    try:
        receipt = extract_receipt_from_bytes(image_bytes, "image/jpeg")
    except Exception as e:
        google_service.delete_drive_file(file_id)
        _reply_text(event.reply_token, f"❌ ระบบ AI อ่านภาพไม่สำเร็จ กรุณาลองส่งใหม่อีกครั้ง ({e})")
        return

    # 3. ตรวจสอบว่าเป็นรูปบิลหรือไม่
    if receipt.doc_type == "ไม่ใช่บิล":
        google_service.delete_drive_file(file_id)
        _reply_text(event.reply_token, "❌ ภาพนี้ไม่ใช่ใบเสร็จรับเงินหรือใบกำกับภาษี ระบบไม่บันทึกข้อมูลครับ")
        return

    sites = google_service.get_active_sites()

    # 4. กรณีโฟร์แมนพิมพ์รหัสไซต์ไว้ล่วงหน้าแล้ว -> จัดเก็บทันที
    if user_id in preselected_sites:
        chosen_code = preselected_sites.pop(user_id)["site_code"]
        if chosen_code in sites:
            _finalize_receipt_to_workspace(
                reply_token=event.reply_token,
                file_id=file_id,
                receipt=receipt,
                site_code=chosen_code,
                site_folder_name=sites[chosen_code],
                foreman_name=foreman_name,
            )
            return

    # 5. กรณียังไม่ระบุไซต์งาน -> พักสถานะไว้และส่งปุ่ม Quick Reply ให้โฟร์แมนจิ้มเลือก
    pending_site_receipts[user_id] = {
        "file_id": file_id,
        "receipt": receipt,
        "foreman": foreman_name,
        "ts": time.time(),
    }

    qr_items = [
        QuickReplyItem(
            action=PostbackAction(
                label=folder_name[:20],
                data=f"action=select_site&site_code={code}",
                display_text=folder_name,
            )
        )
        for code, folder_name in list(sites.items())[:13]
    ]

    vendor_preview = receipt.vendor_name or "ไม่ระบุชื่อร้าน"
    amount_preview = f"{receipt.amount:,.2f} บาท" if receipt.amount is not None else "-"
    _reply_text(
        event.reply_token,
        f"📄 อ่านข้อมูลบิลเบื้องต้นแล้ว:\n• ร้านค้า: {vendor_preview}\n• ยอดเงิน: {amount_preview}\n\n👇 กรุณาจิ้มเลือกไซต์งานด้านล่างเพื่อบันทึกข้อมูลครับ:",
        quick_reply=QuickReply(items=qr_items),
    )


@handler.add(PostbackEvent)
def handle_postback(event: PostbackEvent):
    _cleanup_expired_states()
    user_id = event.source.user_id
    params = parse_qs(event.postback.data)
    action = params.get("action", [""])[0]

    foreman_name = google_service.get_foreman_name(user_id)
    if not foreman_name:
        return

    # 1. กดเลือกไซต์งานจากปุ่ม Quick Reply
    if action == "select_site":
        site_code = params.get("site_code", [""])[0].upper()
        sites = google_service.get_active_sites()
        if user_id not in pending_site_receipts or site_code not in sites:
            _reply_text(event.reply_token, "⚠️ รายการบิลหมดเวลาหรือถูกบันทึกไปแล้ว กรุณาส่งรูปใหม่อีกครั้งครับ")
            return

        pending_data = pending_site_receipts.pop(user_id)
        _finalize_receipt_to_workspace(
            reply_token=event.reply_token,
            file_id=pending_data["file_id"],
            receipt=pending_data["receipt"],
            site_code=site_code,
            site_folder_name=sites[site_code],
            foreman_name=foreman_name,
        )

    # 2. กดปุ่ม "ถ่ายรูปส่งใหม่" (ลบรูปใน Drive + ลบแถวร่างใน Sheets)
    elif action == "retake":
        row_num = int(params.get("row", ["0"])[0])
        file_id = params.get("file_id", [""])[0]
        if row_num > 1 and file_id:
            google_service.rollback_pending_receipt(row_num, file_id)
        _reply_text(event.reply_token, "🗑️ ลบรายการร่างและรูปภาพเดิมเรียบร้อยครับ\nสามารถถ่ายรูปใบเสร็จที่ชัดเจนส่งเข้ามาใหม่ได้เลย")

    # 3. กดปุ่ม "ปล่อยให้ธุรการแก้"
    elif action == "admin_fix":
        row_num = int(params.get("row", ["0"])[0])
        if row_num > 1:
            google_service.confirm_admin_fix(row_num)
        _reply_text(event.reply_token, "✅ บันทึกสถานะส่งต่อให้ฝ่ายธุรการตรวจสอบและแก้ไขจากรูปภาพต้นฉบับแล้วครับ")