# ติดตั้ง etabs-mcp (ทีม Oriental Consultants (Thailand))

etabs-mcp ทำขึ้นเพื่อ**ทดลองใช้ภายใน Oriental Consultants (Thailand) Co., Ltd.** ให้ Claude อ่านโมเดล ETABS 22 ที่เปิดอยู่ (ผลวิเคราะห์ แรงในชิ้นส่วน ตาราง ภาพหน้าจอ) ช่วงทดลองตั้งเป็น **อ่านอย่างเดียว** ไม่แก้และไม่บันทึกโมเดล

## ต้องมี

- Windows + ETABS 22 พร้อม license
- Claude Desktop (แอป Claude บนเครื่อง)
- อินเทอร์เน็ต (ครั้งแรกจะดาวน์โหลด uv และ Python ให้เอง)

ไม่ต้องมีบัญชี GitHub ไม่ต้องลง Git หรือ Python เอง และไม่ต้องใช้สิทธิ์ administrator

## ติดตั้ง (ประมาณ 3 นาที)

1. เปิด ETABS ไว้หนึ่งหน้าต่าง (เปิดโมเดลอะไรก็ได้)
2. ในโฟลเดอร์นี้ **ดับเบิลคลิก `install.cmd`** รอจนขึ้น `Done.` แล้วกดปุ่มใดก็ได้เพื่อปิด
3. ปิด Claude ให้สนิท (คลิกขวาไอคอน Claude มุมขวาล่างของจอ > Quit) แล้วเปิดใหม่
4. พิมพ์ใน Claude ว่า **"เรียก get_context ของ etabs"** ถ้าตอบชื่อไฟล์โมเดลที่เปิดอยู่ แปลว่าใช้ได้

ถ้า Windows เตือน "Windows protected your PC" ให้กด More info > Run anyway

## ลองใช้

- "สรุปโมเดลที่เปิดอยู่: กี่ชั้น กี่คาน กี่เสา รันวิเคราะห์แล้วหรือยัง"
- "คานไหนรับโมเมนต์มากสุดใน combo ULS แล้วจับภาพแปลนชั้นนั้นให้ดู"
- "เสาต้นไหนรับแรงอัดมากสุด"

ผลทุกอย่างต้องให้วิศวกรตรวจก่อนใช้งาน และใช้กับ**สำเนา**ของไฟล์งานเสมอ

## อยากได้ความสามารถใหม่

บอก Claude ว่า **"อยากขอ tool ใหม่"** แล้วเล่าสิ่งที่อยากให้ทำ Claude จะถามทีละข้อจนชัด แล้วสร้างไฟล์ `etabs-mcp-request-....md` ให้ **ส่งไฟล์นั้นให้ผู้สร้าง MCP ทางแชตหรืออีเมล** (ห้ามใส่ชื่อโครงการหรือข้อมูลลูกค้าในไฟล์)

## อัปเดต

เมื่อมีเวอร์ชันใหม่ในโฟลเดอร์นี้ ดับเบิลคลิก `install.cmd` อีกครั้ง แล้วปิด-เปิด Claude ใหม่

## แก้ปัญหา

| อาการ | วิธีแก้ |
|---|---|
| ติดตั้ง uv ไม่ผ่าน (เน็ตบริษัทบล็อก) | เปิด PowerShell พิมพ์ `winget install astral-sh.uv` แล้วดับเบิลคลิก `install.cmd` ใหม่ |
| Claude ไม่เห็น tool ของ etabs | ปิด Claude ให้สนิทจาก tray แล้วเปิดใหม่ · ดูว่าใน Settings > Developer มี `etabs` สถานะ running |
| `No running ETABS instance found` | เปิด ETABS ก่อน และอย่าเปิด ETABS หรือ Claude แบบ Run as administrator ฝั่งเดียว |
| `Cannot load the ETABS API` | ให้ IT รัน `RegisterETABS.exe` ในโฟลเดอร์ ETABS 22 แบบ administrator |
| แถบเมนูของ ETABS หาย | ปิด ETABS แล้วเปิดไฟล์ใหม่ |

## ใช้ Claude Code

ถ้ามีคำสั่ง `claude` ใน terminal ตัวติดตั้งเพิ่มให้เองแล้ว ถ้าไม่มี (ใช้แท็บ Code ในแอป) ให้พิมพ์บอก Claude Code ว่า:

> เพิ่ม MCP server ชื่อ etabs ระดับ user คำสั่ง `%USERPROFILE%\.local\bin\etabs-mcp.exe` env `ETABS_MCP_READ_ONLY=1`
