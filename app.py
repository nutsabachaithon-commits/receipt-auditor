import streamlit as st
import sqlite3
import pandas as pd
from PIL import Image
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
import json
from datetime import datetime

# ==========================================
# 1. ตั้งค่าหน้าเว็บและเชื่อมต่อ Gemini API
# ==========================================
st.set_page_config(
    page_title="ระบบตรวจสอบเอกสารเบิกจ่ายและใบเสร็จหน้างานอัตโนมัติ",
    page_icon="🧾",
    layout="wide"
)

# ใส่ API ของคุณ 
API_KEY = st.secrets["GEMINI_API_KEY"]
client = genai.Client(api_key=API_KEY)

# ==========================================
# 2. โครงสร้างข้อมูลที่ให้ AI สกัดจากใบเสร็จ
# ==========================================
class ReceiptItem(BaseModel):
    name: str = Field(description="ชื่อรายการสินค้าหรือบริการ")
    quantity: float = Field(description="จำนวนสินค้า (หากไม่ระบุให้ใส่ 1)")
    price: float = Field(description="ราคารวมของรายการนี้")

class ReceiptData(BaseModel):
    vendor_name: str = Field(description="ชื่อร้านค้า บริษัท หรือผู้ขาย")
    tax_id_vendor: str = Field(description="เลขประจำตัวผู้เสียภาษีของร้านค้า (หากไม่มีให้ใส่ 'ไม่ระบุ')")
    receipt_date: str = Field(description="วันที่ในใบเสร็จ รูปแบบ YYYY-MM-DD (แปลง พ.ศ. เป็น ค.ศ. เสมอ)")
    receipt_no: str = Field(description="เลขที่ใบเสร็จหรือเลขที่ใบกำกับภาษี (หากไม่มีให้ใส่ 'N/A')")
    is_full_tax_invoice: bool = Field(description="เป็นใบกำกับภาษีเต็มรูปที่มีชื่อ/ที่อยู่/เลขผู้เสียภาษีผู้ซื้อหรือไม่")
    items: list[ReceiptItem] = Field(description="รายการสินค้าทั้งหมดในใบเสร็จ")
    subtotal: float = Field(description="ยอดรวมก่อนภาษีมูลค่าเพิ่ม (หากไม่แยกให้ใส่เท่ากับยอดสุทธิ)")
    vat_amount: float = Field(description="ยอดภาษีมูลค่าเพิ่ม VAT 7% (หากไม่มีให้ใส่ 0)")
    total_amount: float = Field(description="ยอดเงินรวมสุทธิ")

# ==========================================
# 3. ระบบฐานข้อมูล SQLite
# ==========================================
DB_FILE = "expenses.db"

def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS receipts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_name TEXT,
            category TEXT,
            requester TEXT,
            vendor_name TEXT,
            receipt_date TEXT,
            receipt_no TEXT,
            is_tax_invoice TEXT,
            subtotal REAL,
            vat_amount REAL,
            total_amount REAL,
            audit_status TEXT,
            audit_notes TEXT,
            items_json TEXT,
            created_at TEXT
        )
    ''')
    conn.commit()
    conn.close()

def check_duplicate(receipt_no, vendor_name, total_amount):
    if receipt_no == "N/A":
        return False
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute(
        "SELECT id FROM receipts WHERE receipt_no = ? AND vendor_name = ? AND total_amount = ?",
        (receipt_no, vendor_name, total_amount)
    )
    result = c.fetchone()
    conn.close()
    return result is not None

def save_receipt(data_dict):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''
        INSERT INTO receipts (
            event_name, category, requester, vendor_name, receipt_date,
            receipt_no, is_tax_invoice, subtotal, vat_amount, total_amount,
            audit_status, audit_notes, items_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        data_dict["event_name"], data_dict["category"], data_dict["requester"],
        data_dict["vendor_name"], data_dict["receipt_date"], data_dict["receipt_no"],
        data_dict["is_tax_invoice"], data_dict["subtotal"], data_dict["vat_amount"],
        data_dict["total_amount"], data_dict["audit_status"], data_dict["audit_notes"],
        data_dict["items_json"], datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ))
    conn.commit()
    conn.close()

def load_all_receipts():
    conn = sqlite3.connect(DB_FILE)
    df = pd.read_sql_query("SELECT * FROM receipts ORDER BY id DESC", conn)
    conn.close()
    return df

init_db()

# ==========================================
# 4. ฟังก์ชันตรวจสอบความถูกต้องทางบัญชี (Audit Engine)
# ==========================================
def audit_receipt(parsed):
    notes = []
    status = "✅ ผ่านการตรวจสอบ"

    # กฎข้อ 1: ตรวจสอบใบเสร็จเบิกซ้ำ
    if check_duplicate(parsed["receipt_no"], parsed["vendor_name"], parsed["total_amount"]):
        notes.append("❌ พบเลขที่ใบเสร็จและยอดเงินซ้ำในระบบ (เสี่ยงเบิกซ้ำ)")
        status = "🚨 ไม่ผ่าน (พบรายการซ้ำ)"

    # กฎข้อ 2: ตรวจสอบผลรวมรายการย่อยเทียบกับยอดสุทธิ
    calc_sum = sum(item["price"] for item in parsed["items"])
    if calc_sum > 0 and abs((calc_sum + parsed["vat_amount"]) - parsed["total_amount"]) > 1.0 and abs(calc_sum - parsed["total_amount"]) > 1.0:
        notes.append(f"⚠️ ผลรวมรายการย่อย ({calc_sum:,.2f} บ.) ไม่ตรงกับยอดสุทธิ ({parsed['total_amount']:,.2f} บ.)")
        if "ไม่ผ่าน" not in status:
            status = "⚠️ รอตรวจสอบเพิ่มเติม"

    # กฎข้อ 3: ตรวจสอบใบกำกับภาษี (กรณีบิลเกิน 1,000 บาท ควรมีใบกำกับภาษีเต็มรูป)
    if parsed["total_amount"] >= 1000 and not parsed["is_full_tax_invoice"]:
        notes.append("⚠️ ยอดเกิน 1,000 บาท แต่ไม่ใช่ใบกำกับภาษีเต็มรูป (ไม่สามารถขอคืน VAT ได้)")
        if "ไม่ผ่าน" not in status:
            status = "⚠️ รอตรวจสอบเพิ่มเติม"

    if not notes:
        notes.append("ข้อมูลครบถ้วน ยอดเงินถูกต้อง ไม่พบรายการซ้ำ")

    return status, " | ".join(notes)

# ==========================================
# 5. ส่วนแสดงผลหน้าเว็บ (Streamlit UI)
# ==========================================
st.title("🧾 ระบบตรวจสอบเอกสารเบิกจ่ายและใบเสร็จหน้างานอัตโนมัติ")
st.caption("Automated Expense & Receipt Auditor สำหรับธุรกิจรับจัดอีเว้นท์ (ขับเคลื่อนด้วย Gemini AI)")

# แถบด้านข้างสำหรับตั้งค่างานอีเว้นท์และงบประมาณ
with st.sidebar:
    st.header("📋 ข้อมูลโครงการอีเว้นท์")
    event_name = st.selectbox(
        "เลือกชื่องานอีเว้นท์",
        ["งานคอนเสิร์ต Korat Music Fest 2026", "งานเปิดตัวสินค้า Central Korat", "งานสัมมนาประจำปีบริษัทลูกค้า"]
    )
    event_budget = st.number_input("งบประมาณหน้างานที่ตั้งไว้ (บาท)", min_value=1000.0, value=50000.0, step=1000.0)
    st.divider()
    st.info("💡 **เกณฑ์การตรวจสอบอัตโนมัติ:**\n1. ตรวจจับเลขที่บิลซ้ำ\n2. คำนวณยอดรวมรายการย่อย\n3. คัดแยกใบกำกับภาษีเต็มรูป")

# แบ่งแท็บการทำงานเป็น 2 หน้าหลัก
tab1, tab2 = st.tabs(["📤 สแกนและตรวจสอบใบเสร็จหน้างาน", "📊 สรุปงบประมาณ & รายงานบัญชี"])

# ------------------------------------------
# แท็บที่ 1: อัปโหลดและสแกนใบเสร็จ
# ------------------------------------------
with tab1:
    col1, col2 = st.columns([1, 1.3])

    with col1:
        st.subheader("1. กรอกข้อมูลและอัปโหลดใบเสร็จ")
        requester = st.text_input("ชื่อผู้ขอเบิก / ทีมงานหน้างาน", value="ฝ่ายโปรดักชัน")
        category = st.selectbox(
            "หมวดหมู่ค่าใช้จ่ายหน้างาน",
            [
                "ค่าอาหารและเครื่องดื่มทีมงาน",
                "ค่าอุปกรณ์และวัสดุสิ้นเปลืองหน้างาน",
                "ค่าเดินทางและค่าน้ำมันรถ",
                "ค่าจ้างแรงงาน/สตาฟชั่วคราว",
                "ค่าใช้จ่ายเบ็ดเตล็ดอื่นๆ"
            ]
        )
        uploaded_file = st.file_uploader("เลือกรูปภาพใบเสร็จ (.jpg, .png)", type=["jpg", "jpeg", "png"])

        if uploaded_file is not None:
            image = Image.open(uploaded_file)
            st.image(image, caption="ตัวอย่างใบเสร็จที่อัปโหลด", use_container_width=True)

    with col2:
        st.subheader("2. ผลการวิเคราะห์และตรวจสอบจาก AI")
        if uploaded_file is not None:
            if st.button("🔍 เริ่มวิเคราะห์และตรวจสอบใบเสร็จ", type="primary", use_container_width=True):
                with st.spinner("กำลังอ่านข้อมูลใบเสร็จและตรวจสอบความถูกต้องทางบัญชี..."):
                    prompt = """
                    คุณคือผู้ตรวจสอบบัญชีมืออาชีพของบริษัทรับจัดอีเว้นท์ จงอ่านข้อมูลจากรูปใบเสร็จนี้ให้ครบถ้วนและแม่นยำที่สุด
                    - หากวันที่ในใบเสร็จเป็นปี พ.ศ. ให้ลบ 543 เพื่อแปลงเป็นปี ค.ศ. เสมอ
                    - ตรวจสอบว่าเป็นใบกำกับภาษีเต็มรูป (มีคำว่าใบกำกับภาษี และระบุชื่อ/ที่อยู่/เลขผู้เสียภาษีของผู้ซื้อ) หรือไม่
                    """
                    response = client.models.generate_content(
                        model="gemini-3.5-flash-lite",
                        contents=[image, prompt],
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            response_schema=ReceiptData,
                            temperature=0.1,
                        ),
                    )
                    parsed = json.loads(response.text)
                    status, notes = audit_receipt(parsed)
                    st.session_state["current_parsed"] = parsed
                    st.session_state["current_status"] = status
                    st.session_state["current_notes"] = notes

        # แสดงผลลัพธ์หลังกดวิเคราะห์
        if "current_parsed" in st.session_state:
            parsed = st.session_state["current_parsed"]
            status = st.session_state["current_status"]
            notes = st.session_state["current_notes"]

            if "✅" in status:
                st.success(f"**ผลการตรวจสอบ:** {status}\n\n{notes}")
            elif "⚠️" in status:
                st.warning(f"**ผลการตรวจสอบ:** {status}\n\n{notes}")
            else:
                st.error(f"**ผลการตรวจสอบ:** {status}\n\n{notes}")

            # แสดงรายละเอียดที่สกัดได้
            m1, m2, m3 = st.columns(3)
            m1.metric("ร้านค้า/ผู้ขาย", parsed["vendor_name"])
            m2.metric("วันที่ในบิล", parsed["receipt_date"])
            m3.metric("ยอดรวมสุทธิ", f"{parsed['total_amount']:,.2f} ฿")

            st.write(f"**เลขที่ใบเสร็จ:** `{parsed['receipt_no']}` | **ใบกำกับภาษีเต็มรูป:** `{'ใช่' if parsed['is_full_tax_invoice'] else 'ไม่ใช่ (บิลเงินสด/อย่างย่อ)'}`")

            # ตารางรายการสินค้าย่อย
            items_df = pd.DataFrame(parsed["items"])
            items_df.columns = ["รายการสินค้า/บริการ", "จำนวน", "ราคารวม (บาท)"]
            st.dataframe(items_df, use_container_width=True, hide_index=True)

            # ปุ่มบันทึกลงฐานข้อมูล
            if st.button("💾 บันทึกข้อมูลลงฐานข้อมูลบัญชี", use_container_width=True):
                record = {
                    "event_name": event_name,
                    "category": category,
                    "requester": requester,
                    "vendor_name": parsed["vendor_name"],
                    "receipt_date": parsed["receipt_date"],
                    "receipt_no": parsed["receipt_no"],
                    "is_tax_invoice": "เต็มรูป" if parsed["is_full_tax_invoice"] else "อย่างย่อ/บิลเงินสด",
                    "subtotal": parsed["subtotal"],
                    "vat_amount": parsed["vat_amount"],
                    "total_amount": parsed["total_amount"],
                    "audit_status": status,
                    "audit_notes": notes,
                    "items_json": json.dumps(parsed["items"], ensure_ascii=False)
                }
                save_receipt(record)
                st.toast("บันทึกใบเสร็จเข้าสู่ระบบเรียบร้อยแล้ว!", icon="🎉")
                del st.session_state["current_parsed"]
                st.rerun()

# ------------------------------------------
# แท็บที่ 2: Dashboard สรุปงบประมาณและรายงาน
# ------------------------------------------
with tab2:
    st.subheader(f"📊 สรุปค่าใช้จ่ายหน้างาน: {event_name}")
    df = load_all_receipts()

    if df.empty:
        st.info("ยังไม่มีข้อมูลใบเสร็จในระบบ กรุณาอัปโหลดใบเสร็จในแท็บแรกเพื่อเริ่มต้น")
    else:
        event_df = df[df["event_name"] == event_name]
        total_spent = event_df["total_amount"].sum()
        remaining_budget = event_budget - total_spent
        total_vat = event_df["vat_amount"].sum()

        # การ์ดตัวเลขสรุป
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("งบประมาณทั้งหมด", f"{event_budget:,.2f} ฿")
        k2.metric("เบิกจ่ายไปแล้ว", f"{total_spent:,.2f} ฿", delta=f"{(total_spent/event_budget)*100:.1f}% ของงบ", delta_color="inverse")
        k3.metric("งบประมาณคงเหลือ", f"{remaining_budget:,.2f} ฿")
        k4.metric("ภาษีซื้อ (VAT) สะสม", f"{total_vat:,.2f} ฿")

        st.divider()

        # กราฟสรุปตามหมวดหมู่ค่าใช้จ่าย
        c1, c2 = st.columns([1, 1.5])
        with c1:
            st.write("**สัดส่วนค่าใช้จ่ายแยกตามหมวดหมู่**")
            cat_summary = event_df.groupby("category")["total_amount"].sum()
            st.bar_chart(cat_summary)

        with c2:
            st.write("**รายการเอกสารเบิกจ่ายทั้งหมดในระบบ**")
            display_cols = ["id", "receipt_date", "vendor_name", "category", "total_amount", "is_tax_invoice", "audit_status", "audit_notes"]
            st.dataframe(event_df[display_cols], use_container_width=True, hide_index=True)

            # ปุ่ม Export ไฟล์ CSV สำหรับฝ่ายบัญชี
            csv_data = event_df.to_csv(index=False).encode("utf-8-sig")
            st.download_button(
                label="📥 ดาวน์โหลดรายงานบัญชี (ไฟล์ CSV / Excel)",
                data=csv_data,
                file_name=f"expense_report_{datetime.now().strftime('%Y%m%d')}.csv",
                mime="text/csv",
                type="primary"
            )