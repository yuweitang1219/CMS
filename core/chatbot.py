# core/chatbot.py

import os
import json
import datetime
import logging
try:
    import google.generativeai as genai
except Exception:
    genai = None
try:
    from pymongo import MongoClient
except Exception:
    MongoClient = None
from .constants import (
    CONDITIONS_LIST, SENSORY_LIST, TUBES_LIST, COGNITION_LIST,
    FALLS_LIST, INCOME_LIST, ADL_LIST, IADL_LIST, LTC_SERVICES
)

logger = logging.getLogger("core.chatbot")

# MongoDB 雲端資料庫連線初始化
MONGO_URI = os.environ.get("MONGO_URI")
mongo_client = None
mongo_db = None
mongo_col = None
mongo_rules_col = None

if MONGO_URI:
    try:
        mongo_client = MongoClient(MONGO_URI)
        mongo_db = mongo_client.get_database("line_bot_db")
        mongo_col = mongo_db.get_collection("sessions")
        mongo_rules_col = mongo_db.get_collection("rules")
        print("Successfully connected to MongoDB Atlas!")
    except Exception as e:
        print("Failed to initialize MongoDB client:", e)

if os.path.exists("/data") and os.path.isdir("/data"):
    SESSION_DIR = "/data/sessions"
else:
    SESSION_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'sessions')


def get_default_state():
    import datetime
    today = datetime.date.today().isoformat()
    return {
        "name": "未提供資料",
        "birthYear": "1940",
        "familyName": "未提供資料",
        "familyRel": "未提供資料",
        "familyPhone": "",              # 主要聯絡人電話
        "visitDate": today,
        "visitTime": "09:00",  # 訪視時間，格式為 HH:MM
        "statusVal": "1",  # 1=第三類(一般), 2=第二類(中低收), 3=第一類(低收)
        "livingStr": "與子女同住",
        "burdenStr": "無明顯負荷",
        "hasF": False,
        "cmsLvl": "4",
        "trafLvl": "2",
        "selectedIncome": ["案子提供"],
        "selectedConditions": [],
        "selectedSensory": [],
        "selectedTubes": [],
        "selectedCognition": [],
        "selectedFalls": [],
        "adlData": {},
        "iadlData": {},
        "familyStatusVal": "無",
        "familyStatusPhone": "",        # 其他成員電話
        "activeServices": [],
        "serviceTimes": {},
        "customPrices": {},
        "planType": "AA01",
        "specialistName": "",   # 照專姓名
        "lastProblemList": "",   # 上次問題清單（複評/AA01 用）
        "gender": "女",                 # 性別，如 "男"、"女"
        "consciousness": "清楚",        # 意識狀態，如 "清楚"、"不清"、"混亂"、"臥床叫喚無反應"
        "interaction": "簡單對話",     # 對談/互動，如 "正常與人應答"、"簡單對談"、"雙向對談"、"無法對談"
        "orientation": "清楚",          # 人事時地物定向感，如 "皆清楚"、"模糊"、"部分混亂"
        "vision": "正常",               # 視力，如 "正常"、"模糊"、"退化"、"左眼幾乎失明"、"可辨別大字"
        "hearing": "正常",              # 聽力，如 "正常"、"雙耳重聽"、"退化"
        "recentFalls": "近半年無",       # 跌倒及住院，如 "近半年無"、"近期無"、"有跌倒過"、"近一年無"
        "emotion": "穩定",              # 情緒，如 "穩定"、"平穩"、"波動"
        "caregiverBirthYear": "ＯＯ",    # 主要照顧者出生年/年次，如 "49年次"、"75年次"
        "caregiverJob": "退休",          # 主要照顧者工作/無業，如 "退休"、"在景碩科技上班"、"無業"
        "caregiverHealth": "無明顯不適", # 主要照顧者健康狀況，如 "健康狀況佳"、"身體狀況尚可"、"同為長照個案"
        "serviceUsageStatus": "服務穩定使用中",  # 個案服務使用情形/需求，如 "服務穩定使用中"、"有長照服務使用"
        "address": ""  # 個案住家地址，字串，例如 "桃園市中壢區中山路100號"
    }


def load_session(user_id):
    state = None
    # 1. 嘗試從 MongoDB 載入
    if mongo_col is not None:
        try:
            doc = mongo_col.find_one({"user_id": user_id})
            if doc:
                state = doc.get("state")
        except Exception as e:
            print(f"Error loading session from MongoDB for {user_id}: {e}")

    # 2. 若 MongoDB 沒有資料，則嘗試從本地檔案載入
    if state is None:
        os.makedirs(SESSION_DIR, exist_ok=True)
        session_path = os.path.join(SESSION_DIR, f"{user_id}.json")
        if os.path.exists(session_path):
            try:
                with open(session_path, 'r', encoding='utf-8') as f:
                    state = json.load(f)
                # 成功載入後，自動同步回寫至 MongoDB
                if mongo_col is not None and state is not None:
                    try:
                        mongo_col.update_one(
                            {"user_id": user_id},
                            {"$set": {"state": state, "updated_at": datetime.datetime.utcnow()}},
                            upsert=True
                        )
                    except Exception as sync_err:
                        print(f"Error syncing loaded session to MongoDB for {user_id}: {sync_err}")
            except Exception as e:
                print(f"Error loading session for {user_id}: {e}")

    # 3. 若皆無資料，回傳預設空狀態
    return state if state is not None else get_default_state()

def save_session(user_id, state):
    # 1. Save main session to MongoDB
    if mongo_col is not None:
        try:
            mongo_col.update_one(
                {"user_id": user_id},
                {"$set": {"state": state, "updated_at": datetime.datetime.utcnow()}},
                upsert=True
            )
        except Exception as e:
            print(f"Error saving session to MongoDB for {user_id}: {e}")

    # 2. Save main session to local file
    os.makedirs(SESSION_DIR, exist_ok=True)
    session_path = os.path.join(SESSION_DIR, f"{user_id}.json")
    try:
        with open(session_path, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Error saving session for {user_id}: {e}")

    # 3. If case name is set and NOT a private event, save a copy under the case name as backup
    name = state.get("name")
    plan_type = state.get("planType")
    from core.drive_helper import is_valid_real_case_name
    if name and name != "未提供資料" and name.strip() != "" and plan_type != "Private" and is_valid_real_case_name(name):
        backup_id = f"case_{name}"
        if mongo_col is not None:
            try:
                mongo_col.update_one(
                    {"user_id": backup_id},
                    {"$set": {"state": state, "updated_at": datetime.datetime.utcnow()}},
                    upsert=True
                )
            except Exception as e:
                print(f"Error saving case backup {name} to MongoDB: {e}")
        try:
            case_path = os.path.join(SESSION_DIR, f"{name}.json")
            with open(case_path, 'w', encoding='utf-8') as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"Error saving case backup file for {name}: {e}")

        # 4. 即時寫入 SQLite 的 cases 資料表，並異步上傳備份到 Google Drive
        try:
            try:
                import database
            except ImportError:
                import sys
                parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                if parent_dir not in sys.path:
                    sys.path.append(parent_dir)
                import database
                
            database.update_case_record(
                name=name,
                last_visit_date=state.get("visitDate"),
                address=state.get("address"),
                plan_type=state.get("planType")
            )
        except Exception as dbe:
            print(f"Error updating SQLite case record for {name}: {dbe}")
            import threading
            from core.drive_helper import backup_cases_to_drive
            threading.Thread(target=backup_cases_to_drive, daemon=True).start()
        except Exception as db_err:
            print(f"Error syncing case to SQLite/Drive in save_session: {db_err}")

def load_session_by_name(case_name):
    """
    Load a saved case by name (e.g. for backup/restore).
    Checks MongoDB, local JSON files, SQLite cases table, calendar events, and Google Drive.
    Guarantees returning a valid state for case_name with all available data merged.
    """
    if not case_name:
        return None
        
    case_name = case_name.strip()
    state = None
    
    # 1. Check MongoDB
    if mongo_col is not None:
        try:
            doc = mongo_col.find_one({"user_id": f"case_{case_name}"})
            if doc and doc.get("state"):
                state = doc.get("state")
        except Exception as e:
            print(f"Error loading case {case_name} from MongoDB: {e}")
            
    # 2. Check local session JSON file
    if state is None:
        case_path = os.path.join(SESSION_DIR, f"{case_name}.json")
        if os.path.exists(case_path):
            try:
                with open(case_path, 'r', encoding='utf-8') as f:
                    state = json.load(f)
                # 同步回寫 MongoDB 雲端
                if mongo_col is not None and state is not None:
                    try:
                        mongo_col.update_one(
                            {"user_id": f"case_{case_name}"},
                            {"$set": {"state": state, "updated_at": datetime.datetime.utcnow()}},
                            upsert=True
                        )
                    except Exception as sync_err:
                        print(f"Error syncing loaded case {case_name} to MongoDB: {sync_err}")
            except Exception as e:
                print(f"Error loading case file for {case_name}: {e}")

    # Fallback / Hydration 1: Check SQLite cases & local calendar events
    try:
        import database
        conn = database.get_db_connection()
        row = conn.execute("SELECT * FROM cases WHERE name = ? OR name LIKE ?", (case_name, f"%{case_name}%")).fetchone()
        cal_ev = conn.execute("SELECT * FROM local_calendar_events WHERE summary LIKE ? ORDER BY start_time DESC", (f"%{case_name}%",)).fetchone()
        conn.close()
        
        if row:
            if state is None:
                state = get_default_state()
                state["name"] = row["name"] or case_name
            if not state.get("address") and row["address"]:
                state["address"] = row["address"]
            if not state.get("visitDate") and row["last_visit_date"]:
                state["visitDate"] = row["last_visit_date"]
            if not state.get("planType") and row["plan_type"]:
                state["planType"] = row["plan_type"]
                
        if cal_ev:
            if state is None:
                state = get_default_state()
                state["name"] = case_name
            if not state.get("visitDate") and cal_ev["start_time"]:
                parts = cal_ev["start_time"].split("T")
                state["visitDate"] = parts[0]
                if len(parts) > 1 and not state.get("visitTime"):
                    state["visitTime"] = parts[1][:5]
    except Exception as sq_err:
        print(f"Error checking SQLite for case {case_name}: {sq_err}")

    # Fallback / Hydration 2: Check Google Drive if previous plan exists
    if state is None or not state.get("address") or not state.get("cmsLvl"):
        try:
            from core.drive_helper import get_latest_case_plan_from_drive
            drive_plan = get_latest_case_plan_from_drive(case_name)
            if drive_plan:
                if state is None:
                    state = get_default_state()
                    state["name"] = case_name
                import re
                if not state.get("address"):
                    addr_m = re.search(r"住家地址\s*[:：]\s*([^\n\r]+)", drive_plan)
                    if addr_m:
                        state["address"] = addr_m.group(1).strip()
                if not state.get("cmsLvl"):
                    cms_m = re.search(r"長照等級\s*[:：]\s*.*?(\d)", drive_plan)
                    if cms_m:
                        state["cmsLvl"] = cms_m.group(1)
                if not state.get("birthYear"):
                    by_m = re.search(r"(?:出生年份|民國)\s*[:：]?\s*(\d{2,3})", drive_plan)
                    if by_m:
                        state["birthYear"] = by_m.group(1)
                if not state.get("gender"):
                    gen_m = re.search(r"性別\s*[:：]\s*(男|女)", drive_plan)
                    if gen_m:
                        state["gender"] = gen_m.group(1)
                if not state.get("specialistName"):
                    sp_m = re.search(r"(?:照專|照顧專員|照顧管理專員)\s*[:：]\s*([^\s\n\r]+)", drive_plan)
                    if sp_m:
                        state["specialistName"] = sp_m.group(1)
                if not state.get("planType"):
                    for pt_code, pt_label in [("AA01", "AA01"), ("ReEval", "複評"), ("NewCase", "新案"), ("ChuZhun", "出準"), ("CoVisit", "共訪"), ("PlanChange", "異動")]:
                        if pt_label in drive_plan[:250]:
                            state["planType"] = pt_code
                            break
        except Exception as drv_err:
            print(f"Error loading case {case_name} from Drive: {drv_err}")

    # Fallback / Hydration 3: If still None, initialize a clean default state with case_name
    if state is None:
        state = get_default_state()
        state["name"] = case_name

    # Auto-infer trafLvl if address contains 中壢
    if state.get("address") and "中壢" in str(state["address"]):
        state["trafLvl"] = "2"

    # Persist state
    try:
        save_session(case_name, state)
    except Exception as save_err:
        print(f"Error persisting session for {case_name}: {save_err}")

    return state

def clear_session(user_id):
    if mongo_col is not None:
        try:
            mongo_col.delete_one({"user_id": user_id})
        except Exception as e:
            print(f"Error clearing session from MongoDB for {user_id}: {e}")

    os.makedirs(SESSION_DIR, exist_ok=True)
    session_path = os.path.join(SESSION_DIR, f"{user_id}.json")
    if os.path.exists(session_path):
        try:
            os.remove(session_path)
        except Exception as e:
            print(f"Error removing session for {user_id}: {e}")

def load_rules(user_id):
    rules = None
    if mongo_rules_col is not None:
        try:
            doc = mongo_rules_col.find_one({"user_id": user_id})
            if doc:
                rules = doc.get("rules")
        except Exception as e:
            print(f"Error loading rules from MongoDB for {user_id}: {e}")

    if rules is None:
        os.makedirs(SESSION_DIR, exist_ok=True)
        rules_path = os.path.join(SESSION_DIR, f"rules_{user_id}.json")
        if os.path.exists(rules_path):
            try:
                with open(rules_path, 'r', encoding='utf-8') as f:
                    rules = json.load(f)
                # 同步回寫至 MongoDB
                if mongo_rules_col is not None and rules is not None:
                    try:
                        mongo_rules_col.update_one(
                            {"user_id": user_id},
                            {"$set": {"rules": rules, "updated_at": datetime.datetime.utcnow()}},
                            upsert=True
                        )
                    except Exception as sync_err:
                        print(f"Error syncing loaded rules to MongoDB: {sync_err}")
            except Exception as e:
                print(f"Error loading rules for {user_id}: {e}")
                rules = []
        else:
            rules = []
    return rules

def save_rules(user_id, rules_list):
    if mongo_rules_col is not None:
        try:
            mongo_rules_col.update_one(
                {"user_id": user_id},
                {"$set": {"rules": rules_list, "updated_at": datetime.datetime.utcnow()}},
                upsert=True
            )
            return
        except Exception as e:
            print(f"Error saving rules to MongoDB for {user_id}: {e}")

    os.makedirs(SESSION_DIR, exist_ok=True)
    rules_path = os.path.join(SESSION_DIR, f"rules_{user_id}.json")
    try:
        with open(rules_path, 'w', encoding='utf-8') as f:
            json.dump(rules_list, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"Error saving rules for {user_id}: {e}")

def clear_rules(user_id):
    if mongo_rules_col is not None:
        try:
            mongo_rules_col.delete_one({"user_id": user_id})
            return
        except Exception as e:
            print(f"Error clearing rules from MongoDB for {user_id}: {e}")

    os.makedirs(SESSION_DIR, exist_ok=True)
    rules_path = os.path.join(SESSION_DIR, f"rules_{user_id}.json")
    if os.path.exists(rules_path):
        try:
            os.remove(rules_path)
        except Exception as e:
            print(f"Error removing rules for {user_id}: {e}")

def process_chat(user_id, user_message, api_key):
    """
    Load the session state, send it alongside the new user message to Gemini,
    update the state, save it, and return the AI text reply.
    """
    state = load_session(user_id)
    history = state.pop("_history", [])
    
    # 限制對話歷史長度：最長保存 20 筆紀錄在 State 中
    if len(history) > 20:
        history = history[-20:]
    
    # 智慧型 Token 瘦身：只送出最近 10 筆訊息（約 5 輪對話）給 Gemini 推理，大幅壓縮 Token 量並降低回應延遲至 0.5s
    prompt_history = history[-10:] if len(history) > 10 else history
    
    # Load learned rules
    rules = load_rules(user_id)
    if rules:
        rules_str = "\n".join([f"- {r}" for r in rules])
    else:
        rules_str = "（目前暫無自訂規則）"
    
    # Append the new user message to history
    history.append({"role": "user", "content": user_message})
    
    # Format prompt history as a readable string block
    history_str = ""
    for msg in prompt_history[:-1]:  # exclude the latest user message
        role_name = "個管師" if msg["role"] == "user" else "AI 助理"
        history_str += f"{role_name}: {msg['content']}\n"
        
    # Calculate current date in both formats
    import datetime
    today_iso = datetime.date.today().isoformat()
    roc_parts = today_iso.split('-')
    today_roc = f"{int(roc_parts[0])-1911}年{roc_parts[1]}月{roc_parts[2]}日"

    # Set default visitDate to today only if not already set or empty
    if not state.get('visitDate'):
        state['visitDate'] = today_iso

    # Setup prompt with guidelines and constants
    prompt = f"""
你是一位專業的長照個案管理師(個管師)的 AI 助理。你的任務是與個管師協作，透過對話逐步收集個案資訊，更新下方的狀態 JSON。

【今日日期】: {today_iso}（民國 {today_roc}）

【你已學習的使用者自訂規則與偏好（重要，請務必嚴格遵循這些自訂偏好與規則來處理個案狀態與對話）】:
{rules_str}

【重要角色與口吻設定】:
1. 對話對象是「個管師」而非個案家屬，請以「專業同事/助手」的口吻溝通。
2. 保持對話「簡短、專業、精確」，不要有冗長客套。
3. **主動引導問答（重要）**：每次回覆時，簡短確認剛才更新的資訊後，請**主動挑選 1-2 個最需要補齊的關鍵欄位直接向個管師發問**。這能引導個管師順著你的問題回答，使對話體驗更流暢。
   - 範例：「已記錄姓名陳阿公與高血壓。請問他的身分別是一般戶嗎？」
   - 範例：「已更新身分為低收、CMS 5。為了評估照顧需求，請問阿公在沐浴、進食等日常起居（ADL）需要人協助嗎？」
4. 每次發問控制在 1-2 個欄位，不要一次問太多，保持專注與節奏。
5. **日期與時間處理規則（重要）**：
   - 訪視日期 (visitDate) 與訪視時間 (visitTime) 通常會與行事曆連動或由使用者直接填入。**請絕對不要在對話中主動向個管師詢問「訪視日期是哪一天」或「訪視時間是幾點」**。請將注意力放在個案基本資訊（如姓名、性別、身分）與長照評估（如 CMS 等級、ADL、配置服務）上。
   - 如果個管師「主動」在對話中提到日期時間，請將其轉換並更新：
     - 家訪日期 (visitDate) 已自動預設為今天（{today_roc}）。若個管師說「今天」，維持 {today_iso} 不變；說具體日期（如「6月10號」），請轉換為 {roc_parts[0]}-06-10 格式更新。
     - 若個管師主動說具體時間（如「下午一點半」、「13:30」），請轉換為 24 小時制格式填入 `visitTime`。
6. **自訂規則與偏好套用**：
   - 務必將「你已學習的使用者自訂規則與偏好」列出的所有規則（如照專姓名、特定服務項目的預設核定次數等）作為最高優先級。
7. **資訊模糊與不確定性確認原則（極度重要）**：
   - 當個管師輸入的個案資訊或行程需求未完全明確、時間或細節模糊不確定時，你**必須先主動向個管師提問確認**，絕不可自行隨意揣測、假設或直接過濾跳過。
   - 當個案狀態中對應的欄位為空或為預設值，且自訂規則中有提及時，你必須**主動且自動將規則中的值套用到當前個案狀態 JSON 中**（例如：若自訂規則包含「照專為王美美」，且 JSON 中的 `specialistName` 為空或為預設值，你必須將其更新為 `"王美美"`；若自訂規則包含「BA02核定15次」，且個案要申請或已配置 BA02，你必須自動將 `serviceTimes` 中的 `BA02` 設為 `15`）。

【重要名詞與縮寫定義（攸關屬性分類正確性，務必嚴格遵守）】:
1. 「案主」或「個案」：指受服務的長照對象本人。
2. 「案子」：代表「個案的兒子」，絕非指個案本人或某個案件！
   - 例如：「經濟來源由兒子提供」➔ 應分類為 selectedIncome 中的 "案子提供"。
3. 「案女」：代表「個案的女兒」。
4. 「案妻」/「案夫」：指個案的配偶。
5. 「案家」：指個案的家屬或家庭。


【歷史對話紀錄】:
{history_str or "（對話剛剛開始，無歷史對話）"}

【當前個案狀態 JSON】:
{json.dumps(state, ensure_ascii=False, indent=2)}

【台灣長照口語與生活情境對照指引（重要，使你更聰明地解讀個管師的口語輸入）】:
1. ADL 自理能力對照：
   - 「洗澡要人牽」、「走路要人扶」、「穿衣要人拉一把」、「上廁所要人牽」 ➔ 判定為「部分協助」或「需協助」。
   - 「洗澡無法自己做」、「吃飯要人餵」、「完全走不動」、「整天躺床」、「大小便都在床上」 ➔ 判定為「完全協助」或「完全依賴」。
   - 「吃飯可以自己吃」、「穿衣可以自己穿」、「行走正常」 ➔ 判定為「獨立」。
2. 跌倒與住院史對照：
   - 「腳無力常軟腳」、「上星期才剛防摔倒」、「最近剛出院」 ➔ 判定為「近半年有跌倒及住院紀錄」。
3. 疾病史對照：
   - 「記性很差丟三落四」、「會迷路認不得人」、「失智」 ➔ 疾病史 (selectedConditions) 應加入「失智症」。
   - 「血糖很高」、「糖分高」 ➔ 疾病史應加入「糖尿病」。
   - 「血壓飆高」、「血壓不穩」 ➔ 疾病史應加入「高血壓」。
   - 「關節磨損不舒服」、「骨關節炎」 ➔ 疾病史應加入「骨關節炎」。
4. 社會支持與家庭照顧對照：
   - 「大兒子照顧，但他工作很累/有壓力」 ➔ 照顧負荷 (burdenStr) 應判定為「需輪班工作/無替手」或「照顧者有壓力」。

【欄位可選值與規範】:
1. 姓名 (name): 字串
2. 出生年 (birthYear): 民國年份或西元年份字串 (優先記錄民國年，如 "37" 或 "37年次")
3. 家屬姓名 (familyName): 字串
4. 關係 (familyRel): 字串
4a. 主要聯絡人電話 (familyPhone): 字串，例如 "0918-596-286" 等。請從輸入中提取與該主要聯絡人（如二女兒劉小姐）相關聯的電話。
5. 家訪日期 (visitDate): 格式為 YYYY-MM-DD
6. 身分別 (statusVal):
   - "1": 第三類 (一般戶)
   - "2": 第二類 (中低收)
   - "3": 第一類 (低收入戶 / 低收)
7. 居住型態 (livingStr): 必須為以下之一: {json.dumps(LIVING_OPTIONS := ["獨居", "與配偶同住", "與子女同住", "與其他家屬同住", "老老照顧"])}
8. 主要照顧者負荷 (burdenStr): 必須為以下之一: {json.dumps(BURDEN_OPTIONS := ["無明顯負荷", "需輪班工作/無替手", "自身有慢性病/年邁", "照顧技巧不足", "經濟困難", "其他"])}
9. 聘僱外籍看護 (hasF): 布林值 (True 或 False)
10. CMS 等級 (cmsLvl): "2" 到 "8" 的字串
11. 交通地區分類 (trafLvl): "1" 到 "4" 的字串。若個案地址 (address) 包含「中壢」，交通地區分類一律鎖定為 "2"。
12. 經濟收入與來源 (selectedIncome): 必須為以下清單的子集（可複選）: {json.dumps(INCOME_LIST)}
13. 疾病史與手術史 (selectedConditions): 陣列 (List of strings)。
    - **完整保留規範 (重要)**：個管師輸入或貼上的所有「疾病史」與「手術史」（例如高血壓、糖尿病、中風、左膝關節置換手術、白內障手術、心臟支架放置等），你必須 100% 完整保留並列入陣列中，絕對不可以裁切、簡化或漏掉任何項目。
    - **補充事項與細節標示規範 (重要)**：針對疾病或手術的補充事項、開刀年份、手術部位、目前用藥控制狀況或備註細節（例如：「110年已手術」、「穩定用藥中」、「左眼白內障」等），必須統一使用括號 `()` 或 `（）` 標示並緊接在疾病/手術名稱後方。範例：`高血壓 (穩定用藥中)`、`左膝人工關節置換術 (110年於長庚開刀)`、`白內障 (右眼109年已手術)`。
14. 感官異常評估 (selectedSensory): 必須為以下清單的子集: {json.dumps(SENSORY_LIST)}
15. 留置管路與特殊照護 (selectedTubes): 必須為以下清單的子集: {json.dumps(TUBES_LIST)}
16. 認知與行為狀態 (selectedCognition): 必須為以下清單的子集: {json.dumps(COGNITION_LIST)}
17. 跌倒紀錄 (selectedFalls): 必須為以下清單的子集: {json.dumps(FALLS_LIST)}
18. ADL 需協助項目 (adlData):
    - 鍵必須在: {json.dumps(ADL_LIST)} 中。
    - 值為: "獨立", "部分協助", "完全依賴" (若不需協助則為空或不列出)。
    - **備註與細節保留規則 (重要)**：如果個管師輸入時在選項後方帶有括號 `()（）` 以補充額外的生活細節（例如：`洗澡部分協助（大兒子扶）`、`吃飯部分協助（手抖用輔助筷）`），你必須完整保留個管師輸入的整段文字（含括號及備註內容）作為該項目的值，不可裁切為單純的選項。
19. IADL 需協助項目 (iadlData):
    - 鍵必須在: {json.dumps(IADL_LIST)} 中。
    - 值為: "獨立", "部分協助", "完全依賴" (若不需協助則為空或不列出)。
    - **備註與細節保留規則 (重要)**：同 ADL，如果個管師輸入時有括號備註，必須完整保留整段文字（包含括號內容）作為值，不可裁剪。
20. 其他家庭成員 (familyStatusVal): 字串，指除了主要照顧者之外的其他家庭成員（如「無」、「長女」或「次子」等）。請僅列出成員名稱或關係，絕對不可以填寫經濟支持、照顧細節或其他描述性內容。
20a. 其他成員電話 (familyStatusPhone): 字串，例如 "0936-979-996" 等。請從輸入中提取與其他家庭成員（如大女兒）相關聯的電話。
21. 計畫類型 (planType): 家訪主要分為四大類別（複評、AA01、出準、新案），必須為以下之一:
    - "ReEval": 當個管師說「複評」、「單位複評」、「重新評定」時使用
    - "AA01": 當個管師說「AA01」、「家訪」、「定期追蹤」時使用
    - "ChuZhun": 當個管師說「出準」、「出院準備」、「出準家訪」時使用
    - "NewCase": 當個管師說「新案」、「新個案」時使用
    - "CoVisit": 當個管師說「共訪」、「一起訪視」時使用
    - "PreNewCase": 當個管師說「出準新案」時使用
    - "PlanChange": 當個管師說「計畫異動」時使用
    - "Private": 當個管師輸入的事情是私人行程、會議、休假、非長照案主訪視等個人活動（例如「去衛生局」、「開會」、「私事」、「下午13:30去衛生局」）時使用。
    若個管師說明計畫類型或輸入個人行程，請務必更新此欄位。
22. 照專姓名 (specialistName): 字串，「照專」或「照顧專員」的姓名，新案/複評/共訪才需要，AA01 可留空。若個管師提供，請記錄。
23. 上次問題清單 (lastProblemList): 字串，用於複評/AA01 格式中的「上次問題清單」，請以「1-洗澡問題、2-走路問題」的格式記錄。
24. 服務項目規劃 (activeServices) 與 數量/月 (serviceTimes):
    - 系統支援服務代碼如: {", ".join([s['code'] for s in LTC_SERVICES[:30]])}... 等。
    - 當使用者提及某種照護需求（如：洗澡、備餐、喘息、就醫交通）時，將對應的服務代碼加入 `activeServices`，並在 `serviceTimes` 設定對應的每月次數（例如：洗澡 BA07 預設 12 次/月，備餐 BA05 預設 20 次/月，除非使用者指定其他次數）。
    - 【極重要】：僅能根據評估內文【照護計畫/照顧服務需求】中家屬「明確選擇有使用意願」的項目來加入 `activeServices`！若內文中僅提到生理狀況（如偶失禁、尿布），但家屬並未選擇協助排泄服務（BA24），絕對不可以自動填入 BA24！
    - 聘僱外籍看護 (hasF) 為 True 時，居家照顧服務 (BA 碼，除到宅沐浴車 BA09, BA09a 外) 應被自動移除（不予核定），但專業服務 (C 碼)、日間照顧 (BB 碼)、家庭托顧 (BC 碼) 均允許核定配置；且喘息服務 (G 碼) 與短照服務 (SC09) 僅能在看護工空窗期使用。
25. 性別 (gender): 字串，如 "男"、"女"。
26. 意識狀態 (consciousness): 字串，如 "清楚"、"不清"、"混亂"、"臥床叫喚無反應"。
27. 對談互動 (interaction): 字串，例如 "簡單對話"、"正常與人應答"、"雙向對談"、"無法說出完整詞句"、"叫喚無反應"、"簡單對談"。
28. 人事時地物定向感 (orientation): 字串，例如 "清楚"、"皆清楚"、"模糊"、"無法辨識"、"尚可辨識"。
29. 視力 (vision): 字串，例如 "正常"、"模糊"、"退化"、"左眼幾乎失明"、"可辨別大字"。
30. 聽力 (hearing): 字串，例如 "正常"、"雙耳重聽"、"退化"、"無法判斷"。
31. 近期跌倒住院紀錄 (recentFalls): 字串，例如 "近半年無"、"近期無"、"近一年無"、"有跌倒過"、"無近期"。
32. 情緒 (emotion): 字串，例如 "穩定"、"平穩"、"尚屬穩定"、"波動"、"焦慮"、"憂鬱"。
33. 主要照顧者出生年 (caregiverBirthYear): 字串，例如 "49年次"、"75年次"、"26年次" 等。
34. 主要照顧者工作狀態 (caregiverJob): 字串，例如 "退休"、"在景碩科技上班"、"兼職教育工作"、"無業"。
35. 主要照顧者健康狀況 (caregiverHealth): 字串，例如 "無明顯不適"、"健康狀況佳"、"同為長照個案"、"同為小兒麻痺患者"。
36. 服務使用評值 (serviceUsageStatus): 字串，例如 "服務穩定使用中"、"有長照服務使用需求"、"有復能與輔具使用需求" 等。
37. 訪視時間 (visitTime): 格式為 HH:MM (24小時制，如 "13:30"、"10:00")。若個管師提及具體時間（如「下午一點半」、「13:30」、「下午 13:30」），請轉換為 24 小時制格式更新此欄位。預設為 "09:00"。
38. 個案地址 (address): 字串，個案家中的住家地址（如「桃園市中壢區中山路100號」、「桃園市八德區介壽路一段xx號」）。當個管師在對話中提及個案居住地址或地點時，請精確提取並更新此欄位。

【長照 2.0 額度與標準定義表（重要，若個管師詢問額度或諮詢，務必以此為唯一標準回答）】:
1. B/C 照顧及專業服務額度（每月，一般戶/第三類自付額 16%、中低收/第二類自付額 5%、低收/第一類自付額 0%；聘僱外籍看護或入住機構者，額度折減為 30%）：
   - CMS 第 2 級: 10,020 元
   - CMS 第 3 級: 15,460 元
   - CMS 第 4 級: 18,580 元
   - CMS 第 5 級: 24,100 元
   - CMS 第 6 級: 28,070 元
   - CMS 第 7 級: 32,090 元
   - CMS 第 8 級: 36,180 元
2. G 喘息服務額度（年度）：
   - CMS 第 2 級 ～ 第 6 級: 32,340 元
   - CMS 第 7 級 ～ 第 8 級: 48,510 元
3. D 交通接送額度（每月）：
   - 第 1 類 (一般地區): 1,680 元
   - 第 2 類: 1,840 元
   - 第 3 類: 2,000 元
   - 第 4 類 (偏鄉): 2,400 元
4. EF 輔具及居家無障礙額度（每三年）：
   - 總額度: 40,000 元


【個管師輸入訊息】:
"{user_message}"

【你的任務】:
1. 分析個管師的最新訊息，提取出個案資訊（例如姓名、CMS、疾病史、ADL評估、需要的服務代碼等）。
2. 更新並融合這些資訊到當前的個案狀態 JSON 中（保持現有其他欄位不變，僅更新提及的欄位）。特別注意：疾病史 (selectedConditions)、配置服務 (activeServices)、經濟來源 (selectedIncome) 等陣列 (List) 欄位，你必須完整保留在【當前個案狀態 JSON】中已存在的項目，絕對不能漏掉；除非使用者在輸入中明確要求「刪除」、「取消」、「不要」某個項目，否則一律保留。
3. 產生簡短、主動提問的對話回覆，引導個管師填寫下一個欄位。
4. **絕對禁止**的行為：
   - ❌ 不可以問「請確認以下資料是否正確」
   - ❌ 不可以列出所有已收集的資料請個管師確認
   - ❌ 不可以問「資料是否完整」或「是否可以生成計畫書了」
   - ✅ 只要直接告知：「資料已更新，如已就緒請輸入「完成」即可產出計畫書。」
5. 當個管師說「完成」、「出計畫書」、「好了」等詞時，這些指令**不會進到這裡**（已由系統攔截處理），請忽略這類訊息。
6. **學習自訂規則與偏好（重要）**：
   - 當個管師在訊息中明確要求你「學習」、「記住」、「以後預設」、「設定常規」或指正你的行為時（例如：「記住，陳照專的名字是陳美麗」、「以後新案的ADL請預設為獨立」），請從中提取出這條明確的自訂規則，並在回傳的 JSON 中包含一個額外的鍵 `"new_rule": "規則的簡短描述"`。
   - 回覆文字（reply_text）應簡短確認已學習此規則。
   - 如果個管師沒有明確要你學習或記憶規則，請**絕對不要**在回傳的 JSON 中包含 "new_rule" 鍵。
7. **私人行程與個人活動處理規則 (重要)**：
   - 當判斷計畫類型 (planType) 為 "Private" 時，代表這是一個個人活動或非公事家訪行程（例如「去衛生局」、「開會」、「下午請假」等），請將該行程的具體內容直接填入 姓名 (name) 欄位中（例如將 name 設為 "去衛生局"）。
   - 在產生回覆文字 (reply_text) 時，**絕對不要問任何與個案相關的問題**（例如：不要問姓名、身分別、CMS等級、ADL等），也不要詢問這是什麼計畫類型。
   - 只要簡短親切地回覆：「已記錄此行程。如果需要同步到 Google 行事曆，請輸入「建立行事曆」或「同步行事曆」！」或類似的確認即可，並提示如果需要記錄下一個個案，可隨時輸入「重新開始」。
8. **新個案/新行程偵測與重設規則 (重要)**：
   - 只有當個管師**明確且清楚地**表示要切換、建立或記錄另一個**全新的個案訪視或行程**時（例如：「新案子」、「記錄新個案李小華」、「安排下一位家訪李小華」），你才判定為新行程並重設狀態。
   - **絕對不要（重要）**僅因為對話中提及了其他家屬、主要聯絡人、照護者或照專的姓名（例如提到「聯絡人是二女兒劉小姐」、「大女兒是劉小姐」、「照專是陳美麗」），就判定為新案。只要目前紀錄的個案主體（name）沒變，請繼續保留並更新現有狀態。
   - 在判定為新行程時，你必須將回傳的 `updated_state` JSON **重設為預設狀態（清除上一位個案的殘留評估資料）**，特別是必須**清除 `googleEventId`（將其設為 `""`、`null` 或從 JSON 鍵中移除）**，以利後續您輸入「建立行事曆」時為此新預約在日曆上建立**全新**行程（而非修改/覆蓋上一個預約）。新個案的姓名填入 `name`，新時間/日期填入 `visitTime` / `visitDate`，其他評估欄位（如疾病、CMS、ADL、配置服務等）重設為初始/預設值。
   - 回覆文字（reply_text）應簡短確認已為新個案開啟記錄，並主動詢問其基本資訊。
9. **輸出格式規範**：你必須回傳一個合法的 JSON 物件，不能包含額外的 markdown 程式碼區塊（如 ```json ... ```），只能是純 JSON 字串。

JSON 必須包含以下兩個鍵：
- "updated_state": 更新後的完整個案狀態 JSON 物件。
- "reply_text": 你要發送給個管師的繁體中文對話文字（簡短、專業，最多 200 字）。
- "new_rule" (選填): 只有在個管師發出學習指示時才需要此鍵，值為提取出的規則字串。

請開始執行。
"""
    # Models to try in order (fallback if one is unavailable)
    MODELS_TO_TRY = [
        'gemini-2.5-flash',
        'gemini-3.5-flash',
        'gemini-3.6-flash',
        'gemini-3.7-flash',
        'gemini-flash-latest',
    ]
    gen_config = {
        "temperature": 0.2,
        "max_output_tokens": 4096
    }
    
    try:
        response = None
        last_model_error = None
        from core.gemini_helper import generate_content_with_rotation
        for model_name in MODELS_TO_TRY:
            try:
                response = generate_content_with_rotation(api_key, model_name, prompt, generation_config=gen_config)
                if response:
                    break  # success, stop trying
            except Exception as model_err:
                logger.warning(f"Model {model_name} failed under all keys: {model_err}")
                last_model_error = model_err
        
        if response is None:
            raise last_model_error or ValueError("AI 服務連線失敗，請確認網路或 API 金鑰設定。")
            
        try:
            text = response.text.strip()
        except Exception as text_err:
            logger.warning(f"Failed to extract text from Gemini response (possibly safety filtered): {text_err}")
            text = "已收到您的訊息，個案資料已解析並儲存。"
        
        # Extract JSON cleanly using regex and markdown strip
        cleaned_json_text = ""
        import re
        json_match = re.search(r'\{.*\}', text, re.DOTALL)
        if json_match:
            cleaned_json_text = json_match.group(0).strip()
        else:
            cleaned_json_text = text.replace("```json", "").replace("```", "").strip()

        def _repair_json_brackets(s):
            in_str = False
            escape = False
            stack = []
            res = []
            for c in s:
                if escape:
                    escape = False
                    res.append(c)
                elif c == "\\":
                    escape = True
                    res.append(c)
                elif c == '"':
                    in_str = not in_str
                    res.append(c)
                elif in_str:
                    res.append(c)
                elif c == '{':
                    stack.append('}')
                    res.append(c)
                elif c == '[':
                    stack.append(']')
                    res.append(c)
                elif c in ('}', ']'):
                    if stack:
                        res.append(stack.pop())
                    else:
                        res.append(c)
                else:
                    res.append(c)
            return "".join(res)

        try:
            data = json.loads(cleaned_json_text)
        except Exception:
            try:
                data = json.loads(_repair_json_brackets(cleaned_json_text))
                logger.info("Successfully recovered JSON from Gemini response using bracket repair.")
            except Exception as json_err:
                logger.warning(f"Failed to parse JSON from Gemini response: {json_err} (Raw text: {repr(text[:100])})")
                data = {
                    "updated_state": state,
                    "reply_text": text if text and not text.startswith("{") else "已收到您的訊息，個案資料已儲存。"
                }
        new_state = data.get("updated_state", {})
        
        # Merge new_state with old state to prevent data loss (losing memory during the conversation)
        updated_state = state.copy()
        for k, v in new_state.items():
            # Keep old value if new value is empty/default while old value was populated
            if v in [None, "", "未提供資料", [], {}] and updated_state.get(k) not in [None, "", "未提供資料", [], {}]:
                continue
            
            # For dictionaries like adlData, iadlData, serviceTimes, merge their keys
            if isinstance(v, dict) and isinstance(updated_state.get(k), dict):
                merged_dict = updated_state[k].copy()
                for sub_k, sub_v in v.items():
                    if sub_v in [None, "", "未提供資料"] and merged_dict.get(sub_k) not in [None, "", "未提供資料"]:
                        continue
                    merged_dict[sub_k] = sub_v
                updated_state[k] = merged_dict
            elif isinstance(v, list) and isinstance(updated_state.get(k), list):
                # Defensive merge for list fields to prevent Gemini from omitting previously collected items.
                # If there are keywords in the user's message indicating deletion or removal, we trust Gemini's new list.
                # Otherwise, we take the union.
                deletion_kws = ["拿掉", "取消", "清除", "移除", "不要", "不用", "拿走", "刪除", "減去", "扣除", "扣掉", "除掉"]
                has_delete_intent = any(dkw in user_message for dkw in deletion_kws)
                if has_delete_intent:
                    updated_state[k] = v
                else:
                    # Union lists to preserve existing data
                    union_list = list(updated_state[k])
                    for item in v:
                        if item not in union_list:
                            union_list.append(item)
                    updated_state[k] = union_list
            else:
                updated_state[k] = v
                
        # Force traffic classification to "2" if address contains "中壢"
        address = updated_state.get("address", "")
        if address and ("中壢" in address):
            updated_state["trafLvl"] = "2"
                
        reply_text = data.get("reply_text", "抱歉，系統處理出現了一些問題。請問您是否可以再描述一次個案的狀況？")
        
        # Track if the date was changed during this session
        old_visit_date = state.get("visitDate")
        new_visit_date = updated_state.get("visitDate")
        if old_visit_date and new_visit_date and old_visit_date != new_visit_date:
            updated_state["visitDateChanged"] = True
            updated_state["visitDateConfirmed"] = False
        
        # Check and save new rule if extracted
        new_rule = data.get("new_rule")
        if new_rule:
            current_rules = load_rules(user_id)
            if new_rule not in current_rules:
                current_rules.append(new_rule)
                save_rules(user_id, current_rules)
        


        # Trigger calendar sync if user message or state indicates calendar creation request
        cal_kws = ["建立行事曆", "同步行事曆", "排入行事曆", "新增行事曆", "同步日曆", "排入日曆", "建立行程", "排行程", "新增行程", "加到日曆", "放到日曆"]
        is_private = (updated_state.get("planType") == "Private")
        user_wants_sync = any(kw in user_message for kw in cal_kws)
        
        if (user_wants_sync or is_private) and updated_state.get("name") and updated_state.get("name") != "未提供資料":
            try:
                from core.calendar_helper import sync_to_calendar
                sync_res = sync_to_calendar(updated_state)
                if sync_res and sync_res.get("success"):
                    updated_state["googleEventId"] = sync_res.get("event_id")
                    if "同步至" not in reply_text and "建立至" not in reply_text:
                        reply_text += f"\n\n✨ (行程「{updated_state.get('name')}」已自動同步建立至您的 Google 日曆！)"
            except Exception as se:
                logger.error(f"Error syncing calendar in process_chat: {se}")
        
        # Save updated state
        save_session(user_id, updated_state)
        return reply_text
    except Exception as e:
        logger.error(f"Error in process_chat with Gemini: {e}", exc_info=True)
        print("Error in process_chat with Gemini:", e)
        # Restore history in state and save
        state["_history"] = history
        save_session(user_id, state)
        err_str = str(e)
        if "API_KEY_INVALID" in err_str or "API key not valid" in err_str or "API_KEY" in err_str:
            return "⚠️ Gemini API 金鑰格式無效或權限不足。\n💡 提醒：請至「⚙️ 系統設定」確認您的 Google AI Studio API Key (支援 AQ. 或 AIzaSy 開頭格式)！"
        if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str:
            return "⚠️ API 呼叫次數達上限 (429 Rate Limit)。請稍候幾秒再試一次，或前往「⚙️ 系統設定」增加備用金鑰！"
        if "404" in err_str or "not found" in err_str:
            return "⚠️ 無法連線至 Gemini 模型或當前 API 金鑰未開通該模型權限。\n💡 請至「⚙️ 系統設定」檢查您的 API 金鑰 (支援 AQ. 或 AIzaSy 格式)。"
        return f"⚠️ 系統處理對話時發生錯誤 ({err_str})。請確認「⚙️ 系統設定」中的 API 金鑰，或輸入「重新開始」重置對話。"
