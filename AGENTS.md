# คู่มือสำหรับ AI (โค้ด `etabs-mcp`)

กติกาสำหรับการพัฒนาแพ็กเกจ `etabs-mcp` (MCP server ควบคุม **CSI ETABS 22** บน Windows ผ่าน COM API `comtypes`)

> หากทำงานอยู่ใน workspace รวมที่มี `AGENTS.md` ที่โฟลเดอร์แม่ ให้ยึดกติกา workspace และ `HANDOFF.md` ที่ root ร่วมด้วย

## สภาพแวดล้อม

- **ETABS:** CSI ETABS 22.7.0 บน Windows
- **Python:** พัฒนาบน Python 3.14 (รองรับ `>=3.10` ใน `pyproject.toml`) จัดการด้วย `uv`
- **ภาษา:** เอกสาร/ข้อความสำหรับผู้ใช้เป็นภาษาไทย โค้ดเป็นภาษาอังกฤษ
- **การแจกจ่าย:** อัปขึ้น GitHub แบบ Private ให้ทีมใช้ผ่าน `uvx`

## คำสั่ง

รันจากโฟลเดอร์ `etabs-mcp/` (หรือใส่ `--directory etabs-mcp` ถ้ารันจาก root):

```powershell
uv run pytest
```

```powershell
uv run etabs-mcp doctor
```

## โครงสร้างแพ็กเกจ

| ไฟล์ / โฟลเดอร์ | หน้าที่ |
|---|---|
| `src/etabs_mcp/com.py` | shim ส่งต่อ `etabs_client` (worker/session/api) ให้ tool เดิม · โค้ดใหม่ import จาก `etabs_client` ตรง |
| `src/etabs_mcp/app.py` | FastMCP, decorator `@tool`, read-only mode |
| `src/etabs_mcp/conventions/` | มาตรฐานการเรียกชื่อชิ้นส่วนโครงสร้าง (`naming.md`) |
| `src/etabs_mcp/tools/` | `session` `query` `conventions` `model` `lateral` `audit` `analysis` `design` `export` `view` `script` `oapi` |
| `src/etabs_mcp/etabs_client/oapi_index.py` | index ของ OAPI จาก `ETABSv1.tlb` ในเครื่อง (ใช้กับ `search_oapi`/`describe_oapi`/`call_oapi`) · ส่วนอ่าน typelib ดัดแปลงจากโค้ด MIT ดู `THIRD_PARTY_NOTICES.md` |
| `src/etabs_mcp/etabs_client/oapi_docs.py` | คำอธิบายเมธอด/พารามิเตอร์จาก `CSI API ETABS v1.chm` ของเครื่องผู้ใช้ (แตกด้วย `hh.exe` แคชเฉพาะข้อความ) · ห้าม commit เนื้อหา CHM ลง repo (เทสต์ใช้หน้าที่เขียนเอง) |
| `src/etabs_mcp/server.py` | entry point และ `doctor` |
| `tests/` | เทสต์ที่ไม่ต้องเปิด ETABS |

## กติกาโค้ด

- เรียก COM ผ่าน `@tool` เท่านั้น (วิ่งบน thread เดียว) ห้ามเรียก COM จาก thread อื่น
- ค่าที่ `comtypes` คืนคือ `[out..., return_code]` ให้ตรวจด้วย `com.check`
- อย่าเดา signature ของ API ให้ดูจาก `comtypes.gen.ETABSv1` หรือ `CSI API ETABS v1.chm` ในโฟลเดอร์ ETABS 22
- ตัวเลขเป็น **kN, m, C** โดยใช้ `com.kn_m`
- tool ที่แก้ข้อมูลต้องใส่ `writes=True` และถ้าลบหรือทับของเดิมได้ ใส่ `destructive=True`
- `run_python_script` ปิดเป็นค่าเริ่มต้น (`opt_in="ETABS_MCP_ALLOW_SCRIPT"`) อย่าเปลี่ยนค่าเริ่มต้นเว้นแต่ผู้ใช้สั่ง และงานที่ทีมต้องใช้อย่าพึ่ง tool นี้
- stdout เป็นช่องของ MCP ห้าม `print` ในเส้นทางของ server
- คง `mcp>=1.12,<2` ไว้ (2.x เปลี่ยน API และยังไม่ได้ย้าย)
- เพิ่มหรือลบ tool แล้วต้องแก้ตารางใน `README.md` ด้วย

## การเทสกับ ETABS จริง

- ถามผู้ใช้ก่อนเปิด ETABS (ใช้ license)
- ใช้ ETABS ทีละตัวเท่านั้น AI สองตัวห้ามสั่ง ETABS instance เดียวกันพร้อมกัน
- ใช้โมเดลทดลองใหม่เท่านั้น ห้ามเปิดหรือบันทึกทับไฟล์งานจริง

## Git

- commit หรือ push เมื่อผู้ใช้สั่งเท่านั้น
- ห้าม commit ไฟล์โมเดลของ ETABS (`*.edb`, `*.e2k`, `*.$et`, `*.ebk`), token หรือข้อมูลโครงการจริง
