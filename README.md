# etabs-mcp

MCP server สำหรับควบคุม **CSI ETABS 22** บน Windows ผ่าน COM API (comtypes)

> ทำขึ้นเพื่อ**ทดลองใช้ภายใน Oriental Consultants (Thailand) Co., Ltd.** ผลทุกอย่างต้องให้วิศวกรตรวจก่อนใช้งาน

## ติดตั้งเร็วสุด: ให้ Claude ติดตั้งให้

1. ขอสิทธิ์เข้า repo จากผู้สร้าง (repo เป็น private ต้องมีบัญชี GitHub ที่ได้รับเชิญ)
2. เปิด Claude Code (แท็บ Code ในแอป Claude หรือคำสั่ง `claude`) แล้วพิมพ์:

> ติดตั้ง etabs-mcp จาก https://github.com/KobHanbumraj/etabs-mcp ตาม README หัวข้อ "ติดตั้งจาก GitHub" ให้ Claude Desktop และ Claude Code ใช้ได้ ตั้ง `ETABS_MCP_READ_ONLY=1` ถ้าขาด uv หรือ Git ให้ลงให้ด้วย แล้วรัน doctor

Claude จะลง uv/Git ที่ขาด ให้คุณ login GitHub ในหน้าต่างที่เด้งขึ้น แล้วตั้งค่า client ให้ เสร็จแล้วปิด-เปิด Claude ใหม่

### ทางเลือก: ไม่มีบัญชี GitHub

ผู้ดูแลวางไฟล์ไว้ในโฟลเดอร์กลาง (ดู [ปล่อยเวอร์ชันให้ทีม](#ปล่อยเวอร์ชันให้ทีม)) แล้วเพื่อนเปิดโฟลเดอร์นั้น **ดับเบิลคลิก `install.cmd`** และปิด-เปิด Claude ใหม่ รายละเอียดสำหรับผู้ใช้อยู่ใน [`install/INSTALL_TH.md`](install/INSTALL_TH.md) · ตัวติดตั้งลง uv (ถ้ายังไม่มี) ติดตั้ง wheel ล่าสุดในโฟลเดอร์ด้วย `uv tool install` ตั้งค่า Claude Desktop (สำรองไฟล์ config ก่อน) และ Claude Code ถ้ามีคำสั่ง `claude` แล้วรัน `doctor` · ตั้ง **`ETABS_MCP_READ_ONLY=1`** ให้เสมอ ยกเว้นรัน `install.cmd -AllowEdit`

## ขอ tool ใหม่

ผู้ใช้บอก AI ว่าอยากได้งานที่ tool ปัจจุบันทำไม่ได้ → AI เรียก `get_tool_request_guide` แล้วสัมภาษณ์ทีละคำถาม (แบบ grill-me) จนได้ตัวอย่างข้อมูลเข้า/ผลที่ต้องการ/เกณฑ์ว่าเสร็จ แล้วสร้างไฟล์ `etabs-mcp-request-YYYYMMDD-<หัวข้อ>.md` ให้ผู้ใช้ **ส่งกลับหาผู้สร้าง MCP ทางแชตหรืออีเมล** · แนวคำถามและแม่แบบอยู่ใน `src/etabs_mcp/conventions/tool_request.md` (resource `etabs://feedback/tool-request`)

## ติดตั้งจาก GitHub

repo: https://github.com/KobHanbumraj/etabs-mcp (private) · เวอร์ชันล่าสุดดูที่ tag

### สิ่งที่ต้องมี (ทุกเครื่อง)

1. Windows และ ETABS 22 พร้อม license
2. [uv](https://docs.astral.sh/uv/): `winget install astral-sh.uv`
3. [Git for Windows](https://git-scm.com/): `winget install Git.Git`
4. สิทธิ์เข้าถึง private repo นี้

### ติดตั้ง

รันคำสั่งนี้ใน PowerShell **หนึ่งครั้งก่อนตั้งค่า client** เพื่อ login GitHub (หน้าต่างของ Git Credential Manager จะเด้งขึ้น) และให้ uv ดาวน์โหลด dependency ไว้ใน cache

```powershell
uvx --from git+https://github.com/KobHanbumraj/etabs-mcp@v0.2.2 etabs-mcp doctor
```

เปิด ETABS ไว้ด้วย ถ้าทุกบรรทัดเป็น `[ok]` แปลว่าพร้อมใช้

ถ้าใช้ SSH key ให้เปลี่ยน URL เป็น `git+ssh://git@github.com/KobHanbumraj/etabs-mcp@v0.2.2`

## ตั้งค่า client

ตั้งค่าเสร็จแล้วให้ restart client

### Claude Desktop

Settings > Developer > Edit Config (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "etabs": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/KobHanbumraj/etabs-mcp@v0.2.2", "etabs-mcp"],
      "env": { "ETABS_MCP_READ_ONLY": "1" }
    }
  }
}
```

ช่วงนำร่องให้ใส่ `"env": { "ETABS_MCP_READ_ONLY": "1" }` ไว้เสมอ (client อื่นด้านล่างก็เช่นกัน)

ถ้าขึ้นว่าหา `uvx` ไม่เจอ ให้ใส่ path เต็ม เช่น `C:\\Users\\<ชื่อ>\\.local\\bin\\uvx.exe` (ดูได้จาก `(Get-Command uvx).Source`)

### Claude Code

```powershell
claude mcp add etabs --scope user -e ETABS_MCP_READ_ONLY=1 -- uvx --from git+https://github.com/KobHanbumraj/etabs-mcp@v0.2.2 etabs-mcp
```

### OpenAI Codex (GPT)

`%USERPROFILE%\.codex\config.toml`

```toml
[mcp_servers.etabs]
command = "uvx"
args = ["--from", "git+https://github.com/KobHanbumraj/etabs-mcp@v0.2.2", "etabs-mcp"]
startup_timeout_sec = 120
tool_timeout_sec = 600
```

ใช้ได้กับ Codex ที่รันบนเครื่องเดียวกับ ETABS เท่านั้น (ChatGPT บนเว็บต่อ server แบบ stdio ไม่ได้)

### Cursor

`%USERPROFILE%\.cursor\mcp.json` ใช้ JSON เดียวกับ Claude Desktop

### VS Code

`.vscode/mcp.json` (หรือคำสั่ง **MCP: Open User Configuration**) ใช้ key `servers` ไม่ใช่ `mcpServers`

```json
{
  "servers": {
    "etabs": {
      "type": "stdio",
      "command": "uvx",
      "args": ["--from", "git+https://github.com/KobHanbumraj/etabs-mcp@v0.2.2", "etabs-mcp"]
    }
  }
}
```

### Antigravity

เปิดหน้า MCP Servers > Manage MCP Servers > View raw config แล้ววาง JSON เดียวกับ Claude Desktop

## Environment variables

| ตัวแปร | ใช้ทำอะไร |
|---|---|
| `ETABS_MCP_READ_ONLY=1` | ซ่อน tool ที่แก้โมเดล (`modifies_model` ทั้งหมด รวมถึง open/new/save, unlock, รัน analysis/design และ `run_python_script` แม้เปิด `ETABS_MCP_ALLOW_SCRIPT=1`) แต่**คง** tool อ่านข้อมูล, แตะมุมมอง/GUI (`touches_gui`) และส่งออกรายงาน (`writes_disk`: `export_model`, `capture_report_pack`) ไว้สำหรับนำร่องโหมด read-only |
| `ETABS_MCP_NO_EXPORT=1` | ซ่อน tool ที่เขียนไฟล์ส่งออกลงดิสก์ (`writes_disk`: `export_model`, `capture_report_pack`) ใช้ร่วมกับ `ETABS_MCP_READ_ONLY=1` ได้เมื่อต้องการห้ามทั้งแก้โมเดลและเขียนไฟล์ |
| `ETABS_MCP_METRICS=0` | ปิดการบันทึกสถิติการเรียก tool แบบ local (`%LOCALAPPDATA%\etabs-mcp\metrics\`) เก็บเฉพาะชื่อ tool, เวลา, สถานะ, ชื่อคลาส error และขนาด response ไม่เก็บ path หรือข้อมูลโมเดล |
| `ETABS_MCP_ALLOW_SCRIPT=1` | เปิด `run_python_script` (**ปิดเป็นค่าเริ่มต้น** เพราะรันโค้ด Python อะไรก็ได้บนเครื่องและข้ามตัวกันของ tool อื่น) โหมด `ETABS_MCP_READ_ONLY=1` จะซ่อนเสมอ |
| `ETABS_MCP_PID` | เลือก ETABS instance ด้วย process ID เมื่อเปิดหลายหน้าต่าง (หรือเลือกระหว่างใช้งานด้วย `get_context(select_pid=...)`) |
| `ETABS_MCP_CONTEXT_TIMEOUT_S` | เวลารอ ETABS ตอบใน `get_context` (ค่าเริ่มต้น 10 วินาที) เกินแล้วตอบด้วยข้อมูลวินิจฉัยแทน |
| `ETABS_MCP_READ_TIMEOUT_S` | เวลารอสูงสุดของ tool อ่านอย่างเดียว (ค่าเริ่มต้น 150 วินาที ต่ำกว่าที่ client ส่วนใหญ่รอ ~180 วินาที) เกินแล้วคืน error ว่า ETABS ไม่ตอบ (เช่นติด dialog) ให้เรียก `get_context` ดูต่อ · ใส่ `0` เพื่อปิด · tool ที่แก้โมเดล (เช่น `run_analysis`) ไม่ถูกจำกัดเวลา |
| `ETABS_MCP_TLB_PATH` | path ของ `ETABSv1.tlb` สำหรับ `search_oapi`/`describe_oapi`/`call_oapi` (ปกติหาเองจาก registry หรือ `ETABS 2x\NativeAPI\x64\`) · index เก็บแคชที่ `%LOCALAPPDATA%\etabs-mcp\oapi\` |
| `ETABS_MCP_CHM_PATH` | path ของ `CSI API ETABS v1.chm` สำหรับคำอธิบายใน `search_oapi`/`describe_oapi` (ปกติหาเองในโฟลเดอร์ ETABS) · แคชเฉพาะข้อความที่ `%LOCALAPPDATA%\etabs-mcp\oapi\docs-*.json` |
| `ETABS_EXE_PATH` | path ของ `ETABS.exe` ที่ `start_etabs` จะเปิด |

ใส่ใน config ของ client ผ่าน key `env` (Codex: `env = { ETABS_MCP_READ_ONLY = "1" }`)

## สิทธิ์ 3 แกนและ ToolAnnotations

ทุก tool ประกาศสิทธิ์แยก 3 แกน และส่ง MCP `ToolAnnotations` ครบทั้ง 4 ฟิลด์ (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint=false`):

| แกนสิทธิ์ | ความหมาย | `ETABS_MCP_READ_ONLY=1` | `ETABS_MCP_NO_EXPORT=1` | `ToolAnnotations` |
|---|---|---|---|---|
| อ่านอย่างเดียว (ไม่มีแกนผลข้างเคียง) | อ่านข้อมูลจากโมเดลหรือเอกสารโดยไม่เปลี่ยนสถานะใน ETABS | ลงทะเบียน | ลงทะเบียน | `readOnlyHint=true`, `destructiveHint=false`, `idempotentHint=true` |
| `touches_gui` | เปลี่ยน viewport, selection หรือตาราง/เคสที่แสดงบนหน้าจอโดยไม่แก้โมเดล | ลงทะเบียน | ลงทะเบียน | `readOnlyHint=false`, `destructiveHint=false`, `idempotentHint=true` |
| `writes_disk` | เขียนไฟล์ส่งออก PNG/CSV/XLSX/E2K ลงดิสก์ (`export_model`, `capture_report_pack`) | ลงทะเบียน | **ซ่อน** | `readOnlyHint=false`, `destructiveHint=true` (ไม่ทับไฟล์เดิมโดยค่าเริ่มต้น แต่รองรับ `overwrite=true`) |
| `modifies_model` | แก้ `.EDB` ในหน่วยความจำ, open/new/save, ปลดล็อก, รัน analysis/design, รันสคริปต์ | **ซ่อนทั้งหมด** | ลงทะเบียน | `readOnlyHint=false`, `destructiveHint` และ `idempotentHint` ตามพฤติกรรมจริง |

## Tools

จำนวนลงทะเบียน: ค่าเริ่มต้น **50** ตัว · `ALLOW_SCRIPT=1` **51** ตัว · `READ_ONLY=1` **26** ตัว · `NO_EXPORT=1` **48** ตัว · `READ_ONLY=1` + `NO_EXPORT=1` **24** ตัว

ป้ายย่อ: `R` = `readOnlyHint` · `D` = `destructiveHint` · `I` = `idempotentHint` (ทุกตัว `openWorldHint=false`)

| กลุ่ม | แกนสิทธิ์ | Tools | ป้าย / หมายเหตุ |
|---|---|---|---|
| อ่านอย่างเดียว (Pure Read-Only) | — | `get_context` `get_status` `get_naming_convention` `get_tool_request_guide` `get_stories` `list_objects` `list_properties` `list_loads` `get_selection` `list_tables` `table_fields` `audit_model` `preview_model_changes` `get_case_status` `get_results` `get_design_summary` | `R I` (`get_naming_convention` และ `get_tool_request_guide` ทำงานออฟไลน์ไม่ต้องต่อ ETABS; `get_results` คืนการเลือก output เดิมให้ และ `kind="frame_force_max"` จัดอันดับชิ้นส่วนที่รับแรงสูงสุดบน server คืนชิ้นละแถว (ค่าสูงสุดของ P V2 V3 T M2 M3 พร้อม combo และตำแหน่ง) ใช้หาคาน/เสาที่รับแรงมากที่สุดโดยไม่ต้องดึงข้อมูลดิบทุกจุด; `get_design_summary` แบบ pier/spandrel ต้องรัน Shear Wall Design ใน ETABS เองก่อน (MCP สั่งไม่ได้) ถ้ายังไม่รันจะแจ้ง error ทันที และอ่านผลจากตาราง `Shear Wall Pier/Spandrel Design Summary` (ระบุใน `source_table`) ไม่เรียก `GetPierSummaryResults` ที่เคยทำ server แครช; `get_context` เปลี่ยนได้แค่ pin ของ session ไม่แตะโมเดล) |
| ค้นและอ่าน OAPI โดยตรง | — | `search_oapi` `describe_oapi` `call_oapi` | `R I` (`search_oapi`/`describe_oapi` ทำงานออฟไลน์ อ่าน signature จาก `ETABSv1.tlb` และคำอธิบายจาก `CSI API ETABS v1.chm` ที่ติดตั้งในเครื่อง ไม่ต้องเปิด ETABS; `call_oapi` เรียกได้เฉพาะเมธอดอ่าน `Results.*` / `Get*` / `Count*` บนโมเดลที่ pin ไว้ หน่วย kN-m-C ไม่มีทางเขียนแบบอิสระ ปฏิเสธเมธอดที่เขียนไฟล์ (`*CSVFile*`) และปิดกลุ่ม `Design*` ทั้งหมดไว้ก่อน (บางตัวเคยทำ ETABS ค้าง/แครชเมื่อยังไม่มีผลออกแบบ ใช้ `get_design_summary` แทน); `GetPresentUnits` อ่านหน่วยบนจอโดยไม่สลับหน่วย; `Results.*` ใส่ `load_cases`/`load_combinations` แล้วคืนการเลือก output เดิมให้) |
| มุมมอง & เลือกแสดงในหน้าต่าง | `touches_gui` | `select_frames` `get_table` `set_etabs_view` `display_etabs_results` `capture_etabs_view` | `I` (`capture_etabs_view` refresh หน้าต่างและบันทึก PNG ได้ผ่าน `save_path`; คงไว้ทั้งใน `READ_ONLY=1` และ `NO_EXPORT=1` เพื่อใช้วินิจฉัย; ไม่แก้โมเดล, คงไว้ใน `READ_ONLY=1`, เปลี่ยน selection/viewport/display ในหน้าต่าง ETABS) |
| ส่งออกรายงาน & ไฟล์ | `touches_gui` + `writes_disk` | `export_model` `capture_report_pack` | `D` (ไม่แก้โมเดล, คงไว้ใน `READ_ONLY=1`, ซ่อนเมื่อ `NO_EXPORT=1`; ค่าเริ่มต้น `overwrite=false` ไม่ทับไฟล์เดิม แต่ติด `D` เพราะรองรับ `overwrite=true`) |
| จัดการ Session / ไฟล์โมเดล | `modifies_model` | `start_etabs` (`I`), `open_model` (`D`), `new_grid_model` (`D`), `save_model` (`D`) | ซ่อนใน `READ_ONLY=1` |
| แก้โครงสร้าง, คุณสมบัติ & แรงกระทำ | `modifies_model` | เพิ่มใหม่: `add_frames` `add_areas` `add_load_pattern` · กำหนดค่าซ้ำได้ (`D I`): `assign_frame_section` `set_restraints` `configure_lateral_and_mass` · แก้/ลบ/ทับได้ (`D`): `set_grids_stories` `define_properties` `rename_properties` `delete_objects` `edit_geometry` `assign_object_properties` `add_load_combos` `assign_frame_uniform_load` `assign_frame_loads` `assign_area_uniform_load` | ซ่อนใน `READ_ONLY=1` |
| Analysis & ออกแบบ คสล. | `modifies_model` | `set_concrete_design_options` (`I`), `unlock_model` (`D I`), `run_analysis` (`D`), `run_concrete_design` (`D`) | ซ่อนใน `READ_ONLY=1`; `run_analysis` และ `run_concrete_design` ติด `D` เพราะเขียนทับผลวิเคราะห์/ผลออกแบบและชุด strength combo เดิม |
| สคริปต์ (ปิดเป็นค่าเริ่มต้น) | `modifies_model` + `opt_in` | `run_python_script` | `D` เปิดเฉพาะ `ETABS_MCP_ALLOW_SCRIPT=1` และซ่อนเสมอเมื่อ `ETABS_MCP_READ_ONLY=1` |

ตัวเลขเข้า/ออกเป็น **kN, m, C** (server สลับหน่วยชั่วคราวแล้วคืนหน่วยเดิมบนหน้าจอ)

### `get_context` และ pin

- เรียก `get_context` ก่อนเริ่มงาน: บอกหน้าต่าง ETABS ที่เปิดอยู่, ไฟล์ที่ server ผูกไว้ (pin), lock, สถานะบันทึก, หน่วยบนหน้าจอ และ operation ล่าสุด
- ETABS หน้าต่างเดียว → pin ให้เอง · หลายหน้าต่าง → ไม่ pin จนกว่าจะส่ง `select_pid` · pin ไม่สลับเองเงียบ ๆ
- tool อ่านไม่ pin และแนบ `model_file` ในผล · tool เขียนตอนยังไม่ pin จะ pin หน้าต่างเดียวที่เปิดอยู่ (รายงาน `pinned_model`) · pin แล้วไฟล์ที่เปิดไม่ตรง → error ไม่แก้อะไร
- ถ้า ETABS ไม่ตอบ (dialog ค้าง/รันวิเคราะห์อยู่) `get_context` ตอบด้วยข้อมูลวินิจฉัยแบบไม่ใช้ COM: `worker_busy`, งานที่ค้าง, dialog ที่เปิดอยู่

### ค้น OAPI เมื่อไม่มี tool ตรงงาน

- `search_oapi("FrameObj Section")` → รายชื่อเมธอดพร้อม signature สรุปหนึ่งบรรทัด และบอกว่า `call_oapi` เรียกได้ไหม · ค้นด้วยคำในคำอธิบายได้ด้วย เช่น `search_oapi("story drift")` (ผลที่ตรงชื่อขึ้นก่อน ผลที่ตรงคำอธิบายตามหลัง)
- `describe_oapi("Results.JointDispl")` → ลำดับพารามิเตอร์ ทิศ in/ref/out ค่า default และค่าของ enum (`describe_oapi("eItemTypeElm")`) ตรงกับที่ `comtypes` เรียกจริง พร้อมความหมายของแต่ละพารามิเตอร์ ค่าที่คืน และ remarks
- คำอธิบายอ่านจาก `CSI API ETABS v1.chm` ของเครื่องผู้ใช้เอง ครั้งแรกแตกไฟล์ด้วย `hh.exe` ของ Windows (ราว 10 วินาที) แล้วเก็บเฉพาะข้อความไว้ในแคช ไม่แจกเนื้อหาคู่มือไปกับแพ็กเกจ · ถ้าอ่านไม่ได้ ผลยังมี signature ครบ และมี `docs_note` บอกเหตุผล
- `call_oapi("Results.JointDispl", {"Name": "12", "ItemTypeElm": "ObjectElm"}, load_combinations=["ULS1"])` → ค่า ref/out แยกตามชื่อ (array ยาวถูกตัดที่ `max_items` และบอกความยาวจริงใน `truncated`)
- ค่า ref (เช่น `FieldKeyList` ของ `DatabaseTables.GetTableForDisplayArray`) ส่งเข้าตามชื่อได้หรือละไว้ก็ได้ ส่วนค่า out ส่งเข้าไม่ได้ · ใส่ชนิดผิดจะได้ error บอกชื่อพารามิเตอร์
- งานที่ต้องแก้โมเดลให้ใช้ tool จริง หรือขอ tool ใหม่ (`get_tool_request_guide`)
- โค้ดอ่าน type library ดัดแปลงจาก david-mamani/etabs-mcp (MIT) และแนวคิดอ่าน CHM ด้วย `hh.exe` มาจาก rclab-auth/csi-mcp (MIT) ดู `THIRD_PARTY_NOTICES.md`

## ข้อควรระวัง

- **ทำงานบนสำเนาของไฟล์เสมอ** การแก้ผ่าน API อาจ undo ไม่ได้
- `unlock_model` ลบผล analysis ทั้งหมด
- `get_table` และ `export_model` จะเปลี่ยนการเลือก case/combo สำหรับแสดงตารางใน ETABS (ส่วน `get_results` คืนการเลือก output เดิมให้หลังอ่านเสร็จ)
- `export_model(mode="text_e2k")` ทำให้ ETABS รายงานไฟล์ `.e2k` เป็นชื่อโมเดล server ยังถือว่าโมเดลที่เปิดคือ `.EDB` เดิม (pin ไม่หลุด และ `save_model` แบบไม่ใส่ path เซฟลง `.EDB` พร้อม `saved_to_edb_after_export`) แต่ถ้าสั่ง File > Save ใน ETABS เองอาจเซฟไปที่ไฟล์ `.e2k` ให้ใช้ `save_model` หรือ Save As `.EDB`
- `configure_lateral_and_mass` ส่วน `auto_seismic` (ASCE 7-16): `ct_type` เป็นชื่อ (`steel_mf` `concrete_mf` `ebf` `other`, ค่าเริ่ม `concrete_mf`) · ช่วงแรงด้วย `top_story` (ค่าเริ่มชั้นบนสุด) และ `bottom_story` (ค่าเริ่ม `Base`) ตรวจชื่อชั้นก่อนเขียนทุกส่วน แล้วอ่านค่ากลับจาก ETABS มาเทียบ · ถ้าส่วนหลังล้มหลังเขียนส่วนก่อนแล้วได้ `outcome="PARTIAL"` พร้อม `done`/`failed_section` · **pattern แผ่นดินไหวที่ตั้งด้วย v0.2.0 ทิศผิดและไม่มีช่วงชั้น (base shear = 0) ต้องตั้งใหม่**
- `audit_model` นับปลายคาน/เสาที่อยู่บนกำแพง (area แบบ Wall: อยู่ในระนาบกำแพงไม่เกิน 5 ซม. และอยู่ในหรือบนขอบแผ่น) ว่ามีที่รองรับ ไม่แสดงใน `floating_frame_ends` แต่นับใน `counts.wall_supported_ends` · พื้นไม่นับเป็นที่รองรับ · `wall_check.source` บอกว่าอ่านกำแพงได้หรือไม่ (`unavailable` = ตรวจแบบเดิมไม่ดูกำแพง)
- คำสั่งแบบหลายรายการไม่มี rollback ถ้าพังกลางทางจะรายงานว่าทำสำเร็จไปแล้วอะไรบ้าง
- การถามยืนยันก่อนทำงานอันตรายอาศัย AI และหน้าอนุมัติ tool ของ client อย่าตั้ง auto-approve ให้ tool ที่แก้ model
- ข้อมูลจาก model จะถูกส่งให้ผู้ให้บริการ AI ที่ client ใช้ ตรวจข้อกำหนดของงานก่อน
- ผลลัพธ์ต้องให้วิศวกรตรวจสอบก่อนใช้งานเสมอ

## แก้ปัญหา

| อาการ | วิธีแก้ |
|---|---|
| `No running ETABS instance found` | เปิด ETABS และให้ ETABS กับ client รันสิทธิ์ระดับเดียวกัน (ไม่ใช่ฝั่งหนึ่ง Run as administrator) |
| `Cannot load the ETABS API` | รัน `RegisterETABS.exe` ในโฟลเดอร์ ETABS 22 แบบ administrator |
| client ขึ้น timeout ตอนเริ่ม | รันคำสั่ง `doctor` ด้านบนใน terminal ก่อน |
| `run_analysis` timeout (Claude Code) | ตั้ง env `MCP_TOOL_TIMEOUT=600000` |

## สำหรับผู้พัฒนา

```powershell
uv run pytest
```

```powershell
uv run etabs-mcp doctor
```

`tests/test_com_marshaling.py` ใช้ type library ของ ETABS จริง จึงถูกข้ามบนเครื่องที่ไม่มี ETABS (รวมถึง CI)

ออกเวอร์ชันใหม่: แก้ version ใน `pyproject.toml` และ `src/etabs_mcp/__init__.py`, แก้ tag ใน README, แล้ว `git tag vX.Y.Z` (และ `git push --tags` ถ้าใช้ GitHub)

### ปล่อยเวอร์ชันให้ทีม

สร้าง wheel แล้วคัดลอกพร้อมตัวติดตั้งไปโฟลเดอร์กลาง (shared drive ที่ทีมอ่านได้) แทน `<โฟลเดอร์กลาง>` ด้วย path จริง

```powershell
uv build --wheel
```

```powershell
Copy-Item dist\etabs_mcp-*.whl, install\install.cmd, install\install.ps1, install\INSTALL_TH.md "<โฟลเดอร์กลาง>"
```

ตัวติดตั้งเลือก wheel เวอร์ชันสูงสุดในโฟลเดอร์ เก็บ wheel เก่าไว้ได้ถ้าต้องถอยเวอร์ชัน (ลบ wheel ใหม่ออกแล้วให้ทีมรันซ้ำ)
