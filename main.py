import logging
from datetime import datetime, timedelta
from typing import Optional, List, Union
import os
from fastapi import FastAPI, Depends, HTTPException, status, Request, Form, Response, BackgroundTasks
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import database
import auth
import line_bot
import requests
import json
import urllib.parse

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# Import Line SDK v3 components
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    Configuration,
    ApiClient,
    MessagingApi,
    ReplyMessageRequest,
    TextMessage
)
from linebot.v3.webhooks import (
    MessageEvent,
    TextMessageContent,
    LocationMessageContent
)

# Import CarePlan Chatbot engine
from core.chatbot import process_chat, clear_session, load_session, load_rules, clear_rules
from core.engine import generate_plan

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("app")
LAST_ERRORS = []

app = FastAPI(title="Google Calendar & To-Do Dashboard")

# Keep-alive background thread to prevent Render sleep
import threading
import time
import requests

def keep_alive_ping():
    # Wait for the server to fully start
    time.sleep(15)
    
    render_url = os.environ.get("RENDER_EXTERNAL_URL")
    if not render_url:
        try:
            line_webhook = database.get_setting("line_webhook_url", "")
            if line_webhook and "https://" in line_webhook:
                render_url = line_webhook.split("/api/line/webhook")[0]
        except Exception:
            pass
            
    if not render_url:
        logger.info("Keep-alive task: RENDER_EXTERNAL_URL or line_webhook_url not found. Skipping self-pings.")
        return
        
    logger.info(f"Keep-alive task started. Target URL: {render_url}")
    while True:
        try:
            res = requests.get(render_url, timeout=15)
            logger.info(f"Keep-alive ping to {render_url} returned status: {res.status_code}")
        except Exception as e:
            logger.error(f"Keep-alive ping failed: {e}")
        # Sleep for 10 minutes (600 seconds)
        time.sleep(600)

def retrieve_and_push_fan_case():
    import time
    time.sleep(5)  # Wait for uvicorn/gunicorn to settle
    try:
        import os
        from pymongo import MongoClient
        import requests
        
        mongo_uri = os.environ.get("MONGO_URI")
        channel_access_token = database.get_setting("line_channel_access_token") or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
        user_id = database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID")
        
        if mongo_uri and channel_access_token and user_id:
            client = MongoClient(mongo_uri)
            db = client.get_database("line_bot_db")
            col = db.get_collection("sessions")
            
            # 1. Look for case named "范宏毅" in MongoDB backups or active session
            all_docs = col.find()
            target_state = None
            for d in all_docs:
                s = d.get("state", {})
                if s.get("name") == "范宏毅":
                    target_state = s
                    break
            
            push_url = "https://api.line.me/v2/bot/message/push"
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {channel_access_token}"
            }
            
            if target_state:
                # Format the case details nicely
                summary = f"📋 【個案「范宏毅」資料已尋回】\n\n"
                summary += f"• 姓名：范宏毅\n"
                if target_state.get("visitDate"):
                    summary += f"• 訪視日期：{target_state.get('visitDate')}\n"
                if target_state.get("visitTime"):
                    summary += f"• 訪視時間：{target_state.get('visitTime')}\n"
                if target_state.get("address"):
                    summary += f"• 地址：{target_state.get('address')}\n"
                
                # Check for major contact
                family_name = target_state.get("familyName")
                family_rel = target_state.get("familyRel")
                family_phone = target_state.get("familyPhone")
                if family_name and family_name != "未提供資料":
                    summary += f"• 主要聯絡人：{family_rel} {family_name}"
                    if family_phone:
                        summary += f" ({family_phone})"
                    summary += "\n"
                
                # Check for secondary contact
                family_status_val = target_state.get("familyStatusVal")
                family_status_phone = target_state.get("familyStatusPhone")
                if family_status_val and family_status_val != "無":
                    summary += f"• 其他成員/聯絡人：{family_status_val}"
                    if family_status_phone:
                        summary += f" ({family_status_phone})"
                    summary += "\n"
                    
                if target_state.get("cmsLvl"):
                    summary += f"• CMS 等級：{target_state.get('cmsLvl')} 級\n"
                if target_state.get("selectedConditions"):
                    summary += f"• 疾病史：{'、'.join(target_state.get('selectedConditions'))}\n"
                    
                payload = {
                    "to": user_id,
                    "messages": [{"type": "text", "text": summary}]
                }
                res = requests.post(push_url, headers=headers, json=payload, timeout=10)
                logger.info(f"Fan case details pushed successfully: {res.status_code}")
            else:
                # 2. If no direct case state found, check if "范宏毅" is in the history logs
                found_msg = ""
                all_docs = col.find()
                for d in all_docs:
                    s = d.get("state", {})
                    history = s.get("_history", [])
                    for msg in history:
                        if "范宏毅" in msg.get("content", ""):
                            role_zh = "個管師" if msg.get("role") == "user" else "AI"
                            found_msg += f"• {role_zh}：{msg.get('content')}\n"
                
                if found_msg:
                    summary = f"📋 【對話紀錄中提及「范宏毅」的內容】：\n\n{found_msg[:800]}"
                    payload = {
                        "to": user_id,
                        "messages": [{"type": "text", "text": summary}]
                    }
                    res = requests.post(push_url, headers=headers, json=payload, timeout=10)
                    logger.info(f"Fan case history segments pushed successfully: {res.status_code}")
                else:
                    payload = {
                        "to": user_id,
                        "messages": [{"type": "text", "text": "🔍 抱歉，系統在雲端資料庫（MongoDB）中未找到個案「范宏毅」的暫存紀錄。"}]
                    }
                    requests.post(push_url, headers=headers, json=payload, timeout=10)
                    logger.warning("No mention of 范宏毅 found in MongoDB.")
    except Exception as e:
        logger.error(f"Error in retrieve_and_push_fan_case: {e}")

def check_and_send_monthly_push_reminder(force=False):
    """
    每月家訪個案自動提醒功能已依使用者要求全面關閉。
    """
    return
        
    # 2. Check Google Calendar for marker event to handle ephemeral server resets
    sent_marker = f"📋 [系統紀錄] 已發送 {today.year}-{today.month:02d} 月份家訪提醒"
    from core.calendar_helper import get_oauth_service, get_calendar_service_from_env
    oauth_calendar_id = database.get_setting("google_calendar_id", "primary")
    service = get_oauth_service(oauth_calendar_id)
    if service:
        calendar_id = oauth_calendar_id
    else:
        service, calendar_id = get_calendar_service_from_env()
        
    if not force and service:
        try:
            # Query events this month
            time_min = f"{today.year}-{today.month:02d}-01T00:00:00Z"
            last_day = calendar.monthrange(today.year, today.month)[1]
            time_max = f"{today.year}-{today.month:02d}-{last_day:02d}T23:59:59Z"
            
            events_result = service.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                q=sent_marker,
                singleEvents=True
            ).execute()
            
            events = events_result.get('items', [])
            if events:
                logger.info(f"Monthly reminder already sent according to Calendar marker for {today.year}-{today.month:02d}")
                # Save to local setting so we don't query Calendar API on every loop iteration
                database.set_setting(setting_key, "1")
                return
        except Exception as ce:
            logger.error(f"Error checking calendar marker: {ce}")
            
    user_id = database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID")
    token = database.get_setting("line_channel_access_token") or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    
    if not user_id or not token:
        logger.warning("Missing LINE channel token or authorized user_id for monthly push reminder.")
        return
        
    due_cases = database.get_current_month_due_cases(today.year, today.month)
    roc_year = today.year - 1911
    
    msg_lines = [f"📅 【{roc_year} 年 {today.month} 月首個工作日 - 本月家訪個案自動提醒】", ""]
    if not due_cases:
        msg_lines.append("✅ 太棒了！本月目前尚無需家訪複評的個案。")
    else:
        msg_lines.append(f"📋 本月需完成家訪個案共 {len(due_cases)} 位：")
        msg_lines.append("")
        for idx, c in enumerate(due_cases, 1):
            v_month = database.format_roc_month(c.get("last_visit_date"))
            d_month = database.format_roc_month(c.get("due_date"))
            msg_lines.append(f"{idx}. 個案「{c['name']}」")
            msg_lines.append(f"   • 上次訪視：{v_month} ➔ 家訪月份：{d_month}")
            if c.get("address"):
                msg_lines.append(f"   • 住家地址：{c['address']}")
            msg_lines.append("")
        msg_lines.append("💡 請儘速提早安排家訪與約訪行程！祝您工作順手！")
        
    push_msg = "\n".join(msg_lines)
    
    try:
        from linebot.v3.messaging import Configuration, ApiClient, MessagingApi, PushMessageRequest, TextMessage
        config = Configuration(access_token=token)
        with ApiClient(config) as api_client:
            line_bot_api = MessagingApi(api_client)
            line_bot_api.push_message(
                PushMessageRequest(
                    to=user_id,
                    messages=[TextMessage(text=push_msg[:4500])]
                )
            )
        logger.info(f"Successfully sent monthly push reminder for {today.year}-{today.month:02d} to {user_id}")
        
        # 3. Save to local SQLite
        if not force:
            database.set_setting(setting_key, "1")
            
        # 4. Create Google Calendar marker event for persistence
        if not force and service:
            try:
                marker_event = {
                    'summary': sent_marker,
                    'description': '此活動為長照 CarePlan LINE 機器人自動產生的發送紀錄，用以防止重複發送提醒。請勿刪除。',
                    'start': {
                        'date': today.isoformat(),
                    },
                    'end': {
                        'date': today.isoformat(),
                    }
                }
                service.events().insert(calendarId=calendar_id, body=marker_event).execute()
                logger.info(f"Created Calendar marker event: {sent_marker}")
            except Exception as ce:
                logger.error(f"Failed to create Calendar marker event: {ce}")
                
    except Exception as e:
        logger.error(f"Error sending monthly push reminder: {e}")

def start_monthly_scheduler_loop():
    import time
    while True:
        try:
            check_and_send_monthly_push_reminder()
        except Exception as e:
            logger.error(f"Error in monthly scheduler loop: {e}")
        time.sleep(3600)

@app.on_event("startup")
def startup_event():
    t = threading.Thread(target=keep_alive_ping, daemon=True)
    t.start()
    
    t_fan = threading.Thread(target=retrieve_and_push_fan_case, daemon=True)
    t_fan.start()
    
    # t_monthly = threading.Thread(target=start_monthly_scheduler_loop, daemon=True)
    # t_monthly.start()
    
    # 自動連結日曆（如果資料庫設定為空，自動寫入預設金鑰憑證）
    try:
        if not database.get_setting("google_client_id"):
            database.set_setting("google_client_id", os.environ.get("GOOGLE_CLIENT_ID", "162813315978-mjm1ea744p7js7dvu2dbsh7hlo9o38ok.apps.googleusercontent.com"))
            database.set_setting("google_client_secret", os.environ.get("GOOGLE_CLIENT_SECRET", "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xp"))
            database.set_setting("google_calendar_id", os.environ.get("GOOGLE_CALENDAR_ID", "ec05c45be955200f25ca9d719205c4f0c583a86e2c4dd5bb65489d757ba6b332@group.calendar.google.com"))
            database.set_setting("google_refresh_token", os.environ.get("GOOGLE_REFRESH_TOKEN", "1//0eo5Sn9KaXBYGCgYIARAAGA4SNwF-L9IrQIDaw2UwrPIZq8HCUqdtK7orG0So0uOSNRCSh1P15FndN4LNexO9aBmnYYOSauNdij4N"))
            database.set_setting("google_starting_address", os.environ.get("GOOGLE_STARTING_ADDRESS", "中壢聯新診所"))
            database.set_setting("google_drive_folder_id", os.environ.get("GOOGLE_DRIVE_FOLDER_ID", "1if4r0fZAHAVityz34w1v0XCakLtcV4Cn"))
            database.set_setting("google_user_email", os.environ.get("GOOGLE_USER_EMAIL", "yuwei1112@gmail.com"))
            database.set_setting("google_token_expiry", os.environ.get("GOOGLE_TOKEN_EXPIRY", "1782958504"))
            
            # 同時寫入 LINE 憑證方便運作
            database.set_setting("line_channel_access_token", os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "fC+IsIlH1KHI6MdNt6mJlx1hUrwbeVlwUhQPa/NsYN/0tesEQtYAmmJh6miojwGS2m6cVSsXAL543XdfMj8k6yEzS4lqTqU+1nD32depM8UPBfPFy9zKD0cQMziChj/aNW2x6YOn2p8xTclfA6OKawdB04t89/1O/w1cDnyilFU="))
            database.set_setting("line_channel_secret", os.environ.get("LINE_CHANNEL_SECRET", "2f265dbfefcf28141f46f2db4f2c889d"))
            logger.info("Automatically populated Google Calendar and LINE credentials in database on startup.")
    except Exception as se_err:
        logger.error(f"Failed to auto-populate credentials: {se_err}")
        
    def restore_data_async():
        try:
            from core.drive_helper import restore_todos_from_drive, restore_cases_from_drive
            restore_todos_from_drive()
            restore_cases_from_drive()
        except Exception as r_err:
            logger.error(f"Error restoring data from Drive: {r_err}")
            
    threading.Thread(target=restore_data_async, daemon=True).start()

# Auto-populate admin user from environment variables if not present in DB
admin_user = os.environ.get("ADMIN_USERNAME", "yuwei1112")
admin_pass = os.environ.get("ADMIN_PASSWORD")
if admin_pass and not database.has_users():
    import auth
    hashed_pwd = auth.get_password_hash(admin_pass)
    database.create_user(admin_user, hashed_pwd)
    logger.info(f"Auto-populated admin user '{admin_user}' from environment variables.")

# Enable CORS for development
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex="https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Authentication dependency
async def get_current_user(request: Request) -> str:
    # 1. Try to get token from cookie
    token = request.cookies.get("session_token")
    
    # 2. Try to get token from Authorization header if cookie not present
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]
            
    if not token:
        return "default_user"
        
    payload = auth.verify_token(token)
    if not payload:
        return "default_user"
        
    return payload.get("sub", "default_user")

# Pydantic Schemas
class UserLogin(BaseModel):
    username: str
    password: str

class UserRegister(BaseModel):
    username: str
    password: str

class TodoCreate(BaseModel):
    title: str
    priority: str = "medium"
    due_date: Optional[str] = None

class TodoUpdate(BaseModel):
    title: Optional[str] = None
    priority: Optional[str] = None
    due_date: Optional[str] = None
    completed: Optional[bool] = None

class SettingsGoogle(BaseModel):
    client_id: Optional[str] = ""
    client_secret: Optional[str] = ""
    calendar_id: Optional[str] = "primary"
    drive_folder_id: Optional[str] = ""
    starting_address: Optional[str] = ""
    service_account_json: Optional[str] = ""

class SettingsLine(BaseModel):
    channel_access_token: str
    channel_secret: str
    authorized_line_user_id: str
    gemini_api_key: Optional[str] = ""

class SettingsGemini(BaseModel):
    gemini_api_key: str

class CalendarEventCreate(BaseModel):
    summary: str
    description: Optional[str] = None
    location: Optional[str] = None
    start_time: str # Format: "YYYY-MM-DDTHH:MM"
    end_time: str

class CalendarBatchEventCreate(BaseModel):
    events: Optional[List[CalendarEventCreate]] = None
    summary: Optional[str] = None
    description: Optional[str] = None
    location: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None

class CalendarParseRequest(BaseModel):
    text: str
    client_now: Optional[str] = None


# Helper: Google Token Manager
def get_valid_google_token() -> Optional[str]:
    client_id = database.get_setting("google_client_id")
    client_secret = database.get_setting("google_client_secret")
    refresh_token = database.get_setting("google_refresh_token")
    access_token = database.get_setting("google_access_token")
    expiry_str = database.get_setting("google_token_expiry")
    
    if not client_id or not client_secret or not refresh_token:
        return None
        
    # Check if expired (or expiring in 60s)
    is_expired = True
    if expiry_str:
        try:
            expiry = float(expiry_str)
            if expiry > datetime.utcnow().timestamp() + 60:
                is_expired = False
        except ValueError:
            pass
            
    if not is_expired:
        return access_token
        
    logger.info("Google access token expired. Attempting refresh...")
    
    # Refresh token request
    url = "https://oauth2.googleapis.com/token"
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token"
    }
    
    try:
        response = requests.post(url, data=payload, timeout=10)
        if response.status_code == 200:
            data = response.json()
            new_access_token = data.get("access_token")
            expires_in = data.get("expires_in", 3600)
            new_expiry = datetime.utcnow().timestamp() + expires_in
            
            database.set_setting("google_access_token", new_access_token)
            database.set_setting("google_token_expiry", str(new_expiry))
            
            if data.get("refresh_token"):
                database.set_setting("google_refresh_token", data.get("refresh_token"))
                
            logger.info("Google access token successfully refreshed.")
            return new_access_token
        else:
            logger.error(f"Failed to refresh Google token. Response: {response.text}")
            return None
    except Exception as e:
        logger.error(f"Network error refreshing Google token: {e}")
        return None

def get_calendar_service_from_env():
    import os
    import json
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    
    # Try Service Account JSON from env (or database fallback)
    service_account_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not service_account_json:
        service_account_json = database.get_setting("google_service_account_json")
        
    if not service_account_json:
        return None, None
        
    try:
        service_account_info = json.loads(service_account_json)
        SCOPES = ['https://www.googleapis.com/auth/calendar']
        credentials = service_account.Credentials.from_service_account_info(
            service_account_info, scopes=SCOPES
        )
        service = build('calendar', 'v3', credentials=credentials)
        
        calendar_id = os.environ.get("GOOGLE_CALENDAR_ID")
        if not calendar_id:
            calendar_id = database.get_setting("google_calendar_id", "primary")
            
        return service, calendar_id
    except Exception as e:
        logger.error(f"Error building Service Account calendar service: {e}")
        return None, None

@app.get("/api/debug/calendar-id")
def debug_calendar_id():
    import os
    env_cal_id = os.environ.get("GOOGLE_CALENDAR_ID")
    db_cal_id = database.get_setting("google_calendar_id")
    has_sa = bool(os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or database.get_setting("google_service_account_json"))
    return {
        "env_calendar_id": env_cal_id,
        "db_calendar_id": db_cal_id,
        "has_service_account": has_sa
    }

@app.get("/api/debug/calendar-events")
def debug_calendar_events():
    service, calendar_id = get_calendar_service_from_env()
    if not service:
        return {"error": "no_service_built"}
    try:
        from datetime import datetime, timedelta
        time_min = (datetime.utcnow() - timedelta(days=7)).isoformat() + "Z"
        events_result = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min,
            singleEvents=True,
            orderBy='startTime',
            maxResults=1000
        ).execute()
        items = events_result.get('items', [])
        return {
            "status": "success",
            "calendar_id": calendar_id,
            "event_count": len(items),
            "events_sample": [
                {
                    "summary": ev.get("summary"),
                    "start": ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                }
                for ev in items
            ]
        }
    except Exception as e:
        import traceback
        return {
            "status": "error",
            "calendar_id": calendar_id,
            "error_message": str(e),
            "traceback": traceback.format_exc()
        }

@app.get("/api/debug/inspect-session")
def inspect_session(name: str):
    """Retrieve session info from disk or MongoDB by name to check details like googleEventId."""
    try:
        from core.chatbot import load_session_by_name
        state = load_session_by_name(name)
        if state:
            return {
                "found": True,
                "name": name,
                "googleEventId": state.get("googleEventId"),
                "visitDate": state.get("visitDate"),
                "visitTime": state.get("visitTime"),
                "address": state.get("address"),
                "planType": state.get("planType")
            }
        else:
            return {"found": False, "error": "Session not found"}
    except Exception as e:
        return {"found": False, "error": str(e)}

@app.get("/api/debug/database-settings")
def debug_database_settings():
    """Debug SQLite & MongoDB settings status."""
    try:
        import database
        import os
        from datetime import datetime, timedelta
        
        local_now = datetime.utcnow() + timedelta(hours=8)
        today = local_now.date()
        setting_key = f"monthly_reminder_sent_{today.year}_{today.month:02d}"
        
        mongo_col_initialized = database._mongo_settings_col is not None
        has_mongo_uri = bool(os.environ.get("MONGO_URI"))
        
        db_val = database.get_setting(setting_key)
        
        # Test setting/getting a test key
        database.set_setting("debug_test_key", "test_val_123")
        read_test_val = database.get_setting("debug_test_key")
        
        return {
            "setting_key": setting_key,
            "setting_value": db_val,
            "has_mongo_uri": has_mongo_uri,
            "mongo_col_initialized": mongo_col_initialized,
            "test_key_write_read_success": read_test_val == "test_val_123",
            "is_first_working_day": database.is_first_working_day_of_month(today),
            "today": today.isoformat()
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/debug/list-all-sessions")
def list_all_sessions():
    """List all available session keys in MongoDB and files on disk."""
    try:
        from core.chatbot import mongo_col, SESSION_DIR
        import os
        
        mongo_keys = []
        if mongo_col is not None:
            for doc in mongo_col.find({}, {"user_id": 1}):
                mongo_keys.append(doc.get("user_id"))
                
        disk_files = []
        if os.path.exists(SESSION_DIR):
            disk_files = os.listdir(SESSION_DIR)
            
        return {
            "mongo_keys": mongo_keys,
            "disk_files": disk_files,
            "session_dir": SESSION_DIR
        }
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/debug/calendar-events-raw")
def debug_calendar_events_raw():
    service, calendar_id = get_calendar_service_from_env()
    if not service:
        return {"error": "no_service_built"}
    try:
        from datetime import datetime, timedelta
        time_min = (datetime.utcnow() - timedelta(days=7)).isoformat() + "Z"
        events_result = service.events().list(
            calendarId=calendar_id,
            timeMin=time_min,
            singleEvents=True,
            orderBy='startTime',
            maxResults=1000
        ).execute()
        return events_result
    except Exception as e:
        return {"error": "service_account_error", "details": str(e)}

js_errors = []

class JsErrorPayload(BaseModel):
    message: str
    source: str = None
    lineno: int = None
    colno: int = None
    stack: str = None

@app.post("/api/debug/js-error")
def report_js_error(payload: JsErrorPayload):
    global js_errors
    js_errors.append({
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "error": payload.dict()
    })
    if len(js_errors) > 50:
        js_errors.pop(0)
    logger.error(f"Client JS Error: {payload.message} at {payload.source}:{payload.lineno}")
    return {"status": "ok"}

@app.get("/api/debug/js-errors")
def get_js_errors():
    return js_errors

@app.get("/api/debug/test-drive")
def test_drive_upload():
    """Test endpoint to verify Google Drive upload is working."""
    try:
        import os
        import database
        from core.drive_helper import upload_plan_to_drive
        
        cid = database.get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID")
        sec = database.get_setting("google_client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET")
        ref = database.get_setting("google_refresh_token") or os.environ.get("GOOGLE_REFRESH_TOKEN")
        folder = database.get_setting("google_drive_folder_id") or os.environ.get("GOOGLE_DRIVE_FOLDER_ID")
        
        debug_info = {
            "has_client_id": bool(cid),
            "has_client_secret": bool(sec),
            "has_refresh_token": bool(ref),
            "folder_id": folder,
            "client_id_prefix": cid[:10] if cid else None,
            "refresh_token_prefix": ref[:10] if ref else None,
        }
        
        # Diagnose get_oauth_drive_service step by step
        oauth_trace = []
        oauth_service = None
        try:
            from datetime import timezone
            import requests
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build
            
            oauth_trace.append(f"client_id len={len(cid) if cid else 0}")
            oauth_trace.append(f"client_secret len={len(sec) if sec else 0}")
            oauth_trace.append(f"refresh_token len={len(ref) if ref else 0}")
            
            if cid and sec and ref:
                url = "https://oauth2.googleapis.com/token"
                payload = {
                    "client_id": cid,
                    "client_secret": sec,
                    "refresh_token": ref,
                    "grant_type": "refresh_token"
                }
                res = requests.post(url, data=payload, timeout=10)
                oauth_trace.append(f"Refresh HTTP status={res.status_code}")
                if res.status_code == 200:
                    res_data = res.json()
                    tok = res_data.get("access_token")
                    oauth_trace.append(f"Got access token len={len(tok) if tok else 0}")
                    creds = Credentials(
                        token=tok,
                        refresh_token=ref,
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=cid,
                        client_secret=sec
                    )
                    oauth_service = build('drive', 'v3', credentials=creds)
                    oauth_trace.append("Built OAuth service successfully")
                else:
                    oauth_trace.append(f"Refresh response: {res.text}")
            else:
                oauth_trace.append("Missing credentials for OAuth")
        except Exception as oee:
            oauth_trace.append(f"OAuth build exception: {str(oee)}")

        test_state = {
            "name": "測試個案",
            "visitDate": "2026-07-16",
            "planType": "AA01"
        }
        test_text = "【測試上傳】\n這是一份測試計畫書，用於驗證 Google Drive 自動上傳功能是否正常運作。\n如您看到這份文件，代表設定成功！"
        result = upload_plan_to_drive(test_state, test_text)
        return {
            "upload_result": result,
            "debug_info": debug_info,
            "oauth_trace": oauth_trace,
            "used_oauth": bool(oauth_service)
        }
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/debug/clear-db-tokens")
def clear_db_tokens():
    """Clear cached Google OAuth tokens from database to force fallback to environment variables."""
    try:
        import database
        database.set_setting("google_access_token", None)
        database.set_setting("google_refresh_token", None)
        database.set_setting("google_token_expiry", None)
        return {"success": True, "message": "Database tokens cleared. Server will now read from environment variables."}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/api/auth/status")
def auth_status(request: Request):
    return {
        "has_users": True,
        "logged_in": True,
        "username": "yuwei1112"
    }

@app.post("/api/auth/register")
def register_user(user: UserRegister):
    # Only allow registration if no users exist (first-time setup)
    if database.has_users():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Registration is locked. User already exists."
        )
    
    hashed_pwd = auth.get_password_hash(user.password)
    success = database.create_user(user.username, hashed_pwd)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create user."
        )
    return {"message": "User registered successfully"}

@app.post("/api/auth/login")
def login(user: UserLogin):
    db_user = database.get_user(user.username)
    if not db_user or not auth.verify_password(user.password, db_user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password"
        )
        
    access_token = auth.create_access_token(data={"sub": user.username})
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key="session_token",
        value=access_token,
        httponly=True,
        max_age=7 * 24 * 60 * 60, # 7 days
        samesite="lax"
    )
    return response

@app.post("/api/auth/logout")
def logout():
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("session_token")
    return response

# --- TODO API ENDPOINTS (PROTECTED) ---

@app.get("/api/todos")
def list_todos(current_user: str = Depends(get_current_user)):
    return database.get_todos()

@app.post("/api/todos")
def create_todo(todo: TodoCreate, background_tasks: BackgroundTasks, current_user: str = Depends(get_current_user)):
    todo_id = database.add_todo(todo.title, todo.priority, todo.due_date)
    from core.drive_helper import backup_todos_to_drive
    background_tasks.add_task(backup_todos_to_drive)
    return {"id": todo_id, "message": "Todo created successfully"}

@app.put("/api/todos/{todo_id}")
def update_todo(todo_id: int, todo: TodoUpdate, background_tasks: BackgroundTasks, current_user: str = Depends(get_current_user)):
    success = database.update_todo(
        todo_id,
        title=todo.title,
        priority=todo.priority,
        due_date=todo.due_date,
        completed=todo.completed
    )
    if not success:
        raise HTTPException(status_code=404, detail="Todo not found")
    from core.drive_helper import backup_todos_to_drive
    background_tasks.add_task(backup_todos_to_drive)
    return {"message": "Todo updated successfully"}

@app.delete("/api/todos/{todo_id}")
def delete_todo(todo_id: int, background_tasks: BackgroundTasks, current_user: str = Depends(get_current_user)):
    success = database.delete_todo(todo_id)
    if not success:
        raise HTTPException(status_code=404, detail="Todo not found")
    from core.drive_helper import backup_todos_to_drive
    background_tasks.add_task(backup_todos_to_drive)
    return {"message": "Todo deleted successfully"}

# --- SETTINGS API ENDPOINTS (PROTECTED) ---

@app.get("/api/settings")
def get_settings(request: Request, current_user: str = Depends(get_current_user)):
    g_client_id = database.get_setting("google_client_id", "")
    g_calendar_id = database.get_setting("google_calendar_id", "primary")
    g_drive_folder_id = database.get_setting("google_drive_folder_id", "")
    g_starting_address = database.get_setting("google_starting_address", "")
    g_service_account_json = database.get_setting("google_service_account_json", "")
    
    # Check if Google Calendar is connected (either via Service Account or OAuth)
    service, _ = get_calendar_service_from_env()
    g_connected = False
    g_email = ""
    
    if service:
        g_connected = True
        import os
        import json
        sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON") or database.get_setting("google_service_account_json", "")
        if sa_json:
            try:
                g_email = json.loads(sa_json).get("client_email", "服務帳號已連結")
            except:
                g_email = "服務帳號已連結"
        else:
            g_email = "服務帳號已連結"
    else:
        g_connected = bool(database.get_setting("google_refresh_token"))
        g_email = database.get_setting("google_user_email", "")
    
    l_token = database.get_setting("line_channel_access_token", "")
    l_secret = database.get_setting("line_channel_secret", "")
    l_user_id = database.get_setting("line_authorized_user_id", "")
    l_gemini_key = database.get_setting("gemini_api_key", "")
    
    # Generate webhook URL based on incoming request domain
    base_url = str(request.base_url).rstrip('/')
    webhook_url = f"{base_url}/api/line/webhook"
    
    return {
        "google": {
            "client_id": g_client_id,
            "calendar_id": g_calendar_id,
            "connected": g_connected,
            "email": g_email,
            "drive_folder_id": g_drive_folder_id,
            "starting_address": g_starting_address,
            "service_account_json": g_service_account_json
        },
        "line": {
            "webhook_url": webhook_url,
            "token_configured": bool(l_token),
            "secret_configured": bool(l_secret),
            "authorized_user_id": l_user_id,
            "gemini_api_key": l_gemini_key
        }
    }

@app.post("/api/settings/google")
def save_google_settings(settings: SettingsGoogle, request: Request, current_user: str = Depends(get_current_user)):
    old_client_id = database.get_setting("google_client_id", "")
    old_client_secret = database.get_setting("google_client_secret", "")
    
    client_id_val = settings.client_id.strip() if settings.client_id else ""
    client_secret_val = settings.client_secret.strip() if settings.client_secret else ""
    
    effective_client_id = client_id_val or old_client_id or os.environ.get("GOOGLE_CLIENT_ID", "")
    effective_client_secret = client_secret_val or old_client_secret or os.environ.get("GOOGLE_CLIENT_SECRET", "")
    
    if not effective_client_id or not effective_client_secret:
        raise HTTPException(
            status_code=400,
            detail="Google Client ID and Client Secret are missing. Please configure them in Render environment variables or settings."
        )
        
    # Only clear tokens if the client credentials themselves changed
    credentials_changed = (old_client_id != client_id_val and client_id_val != "") or (old_client_secret != client_secret_val and client_secret_val != "")
    
    import urllib.parse
    
    raw_cal_id = settings.calendar_id or "primary"
    clean_cal_id = raw_cal_id.strip()
    if clean_cal_id.startswith("http://") or clean_cal_id.startswith("https://"):
        try:
            parsed = urllib.parse.urlparse(clean_cal_id)
            query_params = urllib.parse.parse_qs(parsed.query)
            if 'src' in query_params:
                clean_cal_id = query_params['src'][0]
            else:
                path_parts = parsed.path.strip('/').split('/')
                if 'calendar' in path_parts:
                    idx = path_parts.index('calendar')
                    if idx + 1 < len(path_parts):
                        clean_cal_id = urllib.parse.unquote(path_parts[idx + 1])
        except Exception as e:
            logger.error(f"Error parsing calendar ID from URL: {e}")
            
    logger.info(f"DEBUG SAVE: raw calendar_id from settings: '{settings.calendar_id}'")
    logger.info(f"DEBUG SAVE: clean_cal_id: '{clean_cal_id}'")
    
    database.set_setting("google_client_id", client_id_val)
    database.set_setting("google_client_secret", client_secret_val)
    database.set_setting("google_calendar_id", clean_cal_id)
    database.set_setting("google_drive_folder_id", settings.drive_folder_id.strip() if settings.drive_folder_id else "")
    database.set_setting("google_starting_address", settings.starting_address.strip() if settings.starting_address else "")
    database.set_setting("google_service_account_json", settings.service_account_json.strip() if settings.service_account_json else "")
    
    if credentials_changed:
        # Clear old tokens
        database.set_setting("google_access_token", None)
        database.set_setting("google_refresh_token", None)
        database.set_setting("google_token_expiry", None)
        database.set_setting("google_user_email", None)
    
    # Generate Google Authorization URL
    base_url = str(request.base_url).rstrip('/')
    redirect_uri = f"{base_url}/oauth2callback"
    
    scopes = "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/drive.file"
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth?"
        f"client_id={effective_client_id}&"
        f"redirect_uri={redirect_uri}&"
        f"response_type=code&"
        f"scope={scopes}&"
        f"access_type=offline&"
        f"prompt=consent"
    )
    
    return {"auth_url": auth_url}

@app.get("/api/settings/service_account_email")
def get_service_account_email(current_user: str = Depends(get_current_user)):
    import json
    import os
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if sa_json:
        try:
            info = json.loads(sa_json)
            return {"email": info.get("client_email", "")}
        except Exception:
            pass
    return {"email": ""}

@app.post("/api/settings/line")
def save_line_settings(settings: SettingsLine, current_user: str = Depends(get_current_user)):
    database.set_setting("line_channel_access_token", settings.channel_access_token)
    database.set_setting("line_channel_secret", settings.channel_secret)
    database.set_setting("line_authorized_user_id", settings.authorized_line_user_id)
    if settings.gemini_api_key:
        database.set_setting("gemini_api_key", settings.gemini_api_key)
    return {"message": "Line settings saved successfully"}

@app.post("/api/settings/gemini")
def save_gemini_settings(settings: SettingsGemini, current_user: str = Depends(get_current_user)):
    database.set_setting("gemini_api_key", settings.gemini_api_key.strip())
    # Reset rotation index on key update
    database.set_setting("active_gemini_key_index", 0)
    return {"message": "Gemini API key saved successfully"}

# --- GOOGLE OAUTH REDIRECT ENDPOINT (PUBLIC) ---

@app.get("/auth/google")
def redirect_to_google_oauth(request: Request):
    client_id = database.get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID")
    if not client_id:
        return HTMLResponse("Error: Google Client ID not configured in settings.", status_code=400)
        
    base_url = str(request.base_url).rstrip('/')
    redirect_uri = f"{base_url}/oauth2callback"
    scopes = "https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/userinfo.email https://www.googleapis.com/auth/drive.file"
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth?"
        f"client_id={client_id}&"
        f"redirect_uri={redirect_uri}&"
        f"response_type=code&"
        f"scope={scopes}&"
        f"access_type=offline&"
        f"prompt=consent"
    )
    return RedirectResponse(url=auth_url)

# --- GOOGLE OAUTH CALLBACK ENDPOINT (PUBLIC) ---

@app.get("/oauth2callback", response_class=HTMLResponse)
def oauth2callback(code: str, request: Request):
    client_id = database.get_setting("google_client_id") or os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = database.get_setting("google_client_secret") or os.environ.get("GOOGLE_CLIENT_SECRET")
    
    if not client_id or not client_secret:
        return HTMLResponse("Error: Google Calendar settings missing in database or environment.", status_code=400)
        
    base_url = str(request.base_url).rstrip('/')
    redirect_uri = f"{base_url}/oauth2callback"
    
    # Token exchange request
    url = "https://oauth2.googleapis.com/token"
    payload = {
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code"
    }
    
    try:
        response = requests.post(url, data=payload, timeout=10)
        if response.status_code != 200:
            return HTMLResponse(f"OAuth exchange failed: {response.text}", status_code=400)
            
        data = response.json()
        access_token = data.get("access_token")
        refresh_token = data.get("refresh_token")
        expires_in = data.get("expires_in", 3600)
        expiry = datetime.utcnow().timestamp() + expires_in
        
        database.set_setting("google_access_token", access_token)
        database.set_setting("google_token_expiry", str(expiry))
        if refresh_token:
            database.set_setting("google_refresh_token", refresh_token)
            
        # Get user email
        email = ""
        user_info_url = "https://www.googleapis.com/oauth2/v2/userinfo"
        headers = {"Authorization": f"Bearer {access_token}"}
        user_response = requests.get(user_info_url, headers=headers, timeout=10)
        if user_response.status_code == 200:
            email = user_response.json().get("email", "")
            database.set_setting("google_user_email", email)
            
        # Show a helpful success screen if refresh token exists, else auto-redirect
        if refresh_token:
            return HTMLResponse(f"""
                <html>
                <head>
                    <meta charset="utf-8">
                    <title>Google 授權成功</title>
                    <style>
                        body {{
                            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
                            background: #0f0c1b;
                            color: #e2e8f0;
                            display: flex;
                            align-items: center;
                            justify-content: center;
                            height: 100vh;
                            margin: 0;
                        }}
                        .card {{
                            background: rgba(255, 255, 255, 0.03);
                            border: 1px solid rgba(255, 255, 255, 0.08);
                            border-radius: 16px;
                            padding: 30px;
                            max-width: 500px;
                            box-shadow: 0 8px 32px rgba(0,0,0,0.5);
                            backdrop-filter: blur(10px);
                            text-align: center;
                        }}
                        h2 {{
                            color: #06d6a0;
                            margin-top: 0;
                        }}
                        p {{
                            font-size: 0.95rem;
                            line-height: 1.6;
                            color: #a0aec0;
                        }}
                        .token-box {{
                            background: rgba(0,0,0,0.4);
                            border: 1px solid rgba(255,255,255,0.1);
                            padding: 12px;
                            border-radius: 8px;
                            font-family: monospace;
                            font-size: 0.85rem;
                            word-break: break-all;
                            margin: 20px 0;
                            color: #e0aaff;
                            user-select: all;
                            text-align: left;
                        }}
                        .btn {{
                            background: linear-gradient(135deg, #818cf8, #9d4ede);
                            color: white;
                            border: none;
                            padding: 12px 28px;
                            border-radius: 8px;
                            font-weight: 600;
                            cursor: pointer;
                            text-decoration: none;
                            display: inline-block;
                        }}
                        .btn:hover {{
                            opacity: 0.95;
                        }}
                    </style>
                </head>
                <body>
                    <div class="card">
                        <h2>🎉 Google 連結成功！</h2>
                        <p>為避免 Render 免費版重啟時需要重新授權，請複製下方的 <strong>Refresh Token</strong> 並設定至 Render 後台的環境變數：</p>
                        <div style="text-align: left; font-size: 0.85rem; color: #cbd5e0; margin-bottom: 5px;">名稱 (Key)：<strong>GOOGLE_REFRESH_TOKEN</strong></div>
                        <div class="token-box">{refresh_token}</div>
                        <p>（設定完成後，日曆與雲端硬碟即可永久同步運行！）</p>
                        <a href="/" class="btn">我已複製，返回儀表板</a>
                    </div>
                </body>
                </html>
            """)
        else:
            return HTMLResponse("""
                <html>
                    <body>
                        <p>Authorization successful! Redirecting to dashboard...</p>
                        <script>
                            window.location.href = '/';
                        </script>
                    </body>
                </html>
            """)
        
    except Exception as e:
        logger.error(f"Error during OAuth callback: {e}")
        return HTMLResponse(f"OAuth error: {e}", status_code=500)

def get_cleaned_summary(summary, location=""):
    if not summary:
        return None
    # Check if it has emoji or old format structure
    if not (summary.startswith("📋") or "家訪：" in summary or "家訪:" in summary or "私人行程" in summary):
        return None
        
    clean = summary.replace("📋", "").strip()
    
    # Private event cleanup
    if "私人行程：" in clean or "私人行程:" in clean:
        content = clean.replace("私人行程：", "").replace("私人行程:", "").strip()
        loc_str = f" ({location})" if location and location not in content else ""
        return f"私人 {content}{loc_str}"
        
    # Care plan event cleanup
    if "家訪：" in clean or "家訪:" in clean:
        part = clean.split("家訪：")[1] if "家訪：" in clean else clean.split("家訪:")[1]
        part = part.strip()
        name = part.split("(")[0].split(" ")[0].strip()
        
        type_code = "AA01"
        if "(" in part:
            inside = part.split("(")[1].split(")")[0]
            if "AA01" in inside: type_code = "AA01"
            elif "複評" in inside or "ReEval" in inside: type_code = "複評"
            elif "共訪" in inside or "CoVisit" in inside: type_code = "共訪"
            elif "新案" in inside or "NewCase" in inside: type_code = "新案"
            elif "準新案" in inside or "PreNewCase" in inside: type_code = "準新案"
            elif "計畫異動" in inside or "PlanChange" in inside: type_code = "異動"
            else:
                type_code = inside.split(" ")[0].strip()
        return f"{name} {type_code}"
    return None

def update_calendar_event_summary_bg(service, calendar_id, event_id, new_summary):
    try:
        service.events().patch(
            calendarId=calendar_id,
            eventId=event_id,
            body={"summary": new_summary}
        ).execute()
        logger.info(f"Background task: Automatically updated event {event_id} summary to '{new_summary}'")
    except Exception as e:
        logger.error(f"Failed to update event {event_id} in background: {e}")

def update_oauth_calendar_event_summary_bg(token, calendar_id, event_id, new_summary):
    url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{event_id}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    try:
        res = requests.patch(url, headers=headers, json={"summary": new_summary}, timeout=10)
        logger.info(f"Background OAuth task: Updated event {event_id} summary to '{new_summary}', status: {res.status_code}")
    except Exception as e:
        logger.error(f"Failed to update OAuth event {event_id} in background: {e}")

_CALENDAR_CACHE = {
    "data": None,
    "timestamp": 0
}

def invalidate_calendar_cache():
    global _CALENDAR_CACHE
    _CALENDAR_CACHE["timestamp"] = 0

@app.get("/api/calendar/events")
def list_calendar_events(background_tasks: BackgroundTasks, current_user: str = Depends(get_current_user)):
    global _CALENDAR_CACHE
    now_ts = time.time()
    if _CALENDAR_CACHE["data"] is not None and (now_ts - _CALENDAR_CACHE["timestamp"]) < 10:
        return _CALENDAR_CACHE["data"]

    local_events = database.get_local_calendar_events()
    google_items = []
    
    # 1. Try Service Account first (stateless env mode)
    service, calendar_id = get_calendar_service_from_env()
    if service:
        try:
            time_min = (datetime.utcnow() - timedelta(days=60)).isoformat() + "Z"
            time_max = (datetime.utcnow() + timedelta(days=90)).isoformat() + "Z"
            events_result = service.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy='startTime',
                maxResults=1000
            ).execute()
            google_items = events_result.get('items', [])
        except Exception as e:
            logger.error(f"Error listing events via Service Account: {e}")
    else:
        # 2. Fallback to Google OAuth
        token = get_valid_google_token()
        if token:
            time_min = (datetime.utcnow() - timedelta(days=60)).isoformat() + "Z"
            time_max = (datetime.utcnow() + timedelta(days=90)).isoformat() + "Z"
            g_cal_id = database.get_setting("google_calendar_id", "primary")
            url = f"https://www.googleapis.com/calendar/v3/calendars/{g_cal_id}/events"
            headers = {"Authorization": f"Bearer {token}"}
            params = {
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": 1000
            }
            try:
                response = requests.get(url, headers=headers, params=params, timeout=10)
                if response.status_code == 200:
                    events_data = response.json()
                    google_items = events_data.get('items', [])
            except Exception as e:
                logger.error(f"Network error calling Google Calendar: {e}")

    # Merge google_items and local_events
    seen_ids = set()
    merged = []
    for g_item in google_items:
        g_id = g_item.get("id")
        if g_id:
            seen_ids.add(g_id)
        merged.append(g_item)

    for loc in local_events:
        g_id = loc.get("google_event_id")
        loc_id = loc.get("id")
        if (g_id and g_id in seen_ids) or loc_id in seen_ids:
            continue
        merged.append(loc)

    res = {"items": merged, "events": merged}
    if google_items or not _CALENDAR_CACHE["data"]:
        _CALENDAR_CACHE["data"] = res
        _CALENDAR_CACHE["timestamp"] = now_ts
    elif _CALENDAR_CACHE["data"] and not google_items:
        # Fallback to last known good cache to avoid flickering empty list
        return _CALENDAR_CACHE["data"]

    return res

@app.post("/api/calendar/parse-event")
def parse_calendar_event(req: CalendarParseRequest, current_user: str = Depends(get_current_user)):
    from core.parser import parse_calendar_event_input
    parsed = parse_calendar_event_input(req.text, req.client_now)
    return parsed

@app.post("/api/calendar/events")
def create_calendar_event(req: CalendarBatchEventCreate, current_user: str = Depends(get_current_user)):
    raw_events = []
    if req.events and isinstance(req.events, list) and len(req.events) > 0:
        raw_events = req.events
    elif req.summary and req.start_time and req.end_time:
        raw_events = [req]
    else:
        raise HTTPException(status_code=400, detail="無效的行程內容")

    # Check Google Calendar credentials
    service, calendar_id = get_calendar_service_from_env()
    token = None
    if not service:
        token = get_valid_google_token()
        if token:
            calendar_id = database.get_setting("google_calendar_id", "primary")

    created_results = []
    for ev in raw_events:
        summary = (getattr(ev, 'summary', None) or (ev.get('summary') if isinstance(ev, dict) else '新行程') or '新行程').strip()
        description = getattr(ev, 'description', None) or (ev.get('description') if isinstance(ev, dict) else '') or ''
        location = getattr(ev, 'location', None) or (ev.get('location') if isinstance(ev, dict) else '') or ''
        start_dt = getattr(ev, 'start_time', None) or (ev.get('start_time') if isinstance(ev, dict) else '')
        end_dt = getattr(ev, 'end_time', None) or (ev.get('end_time') if isinstance(ev, dict) else '')

        # Enforce max 30 chars limit on event summary (title)
        if len(summary) > 30 or "\n" in summary:
            first_line = summary.split("\n")[0].strip()
            clean_summary = first_line[:30].strip() or "行程"
            if summary != clean_summary:
                description = f"{summary}\n\n{description}".strip() if description else summary
            summary = clean_summary

        if not start_dt or not end_dt:
            continue

        if len(start_dt.split("T")[-1].split(":")) == 2:
            start_dt = f"{start_dt}:00"
        if len(end_dt.split("T")[-1].split(":")) == 2:
            end_dt = f"{end_dt}:00"

        local_id = database.add_local_calendar_event(
            summary=summary,
            start_time=start_dt,
            end_time=end_dt,
            description=description,
            location=location
        )

        google_event_id = None
        synced_google = False

        # Attempt sync with Google Calendar
        payload = {
            "summary": summary,
            "description": description,
            "location": location,
            "start": {"dateTime": start_dt, "timeZone": "Asia/Taipei"},
            "end": {"dateTime": end_dt, "timeZone": "Asia/Taipei"}
        }

        if service:
            try:
                g_res = service.events().insert(calendarId=calendar_id, body=payload).execute()
                google_event_id = g_res.get("id")
                synced_google = True
            except Exception as e:
                logger.error(f"Error creating event via Service Account: {e}")
        elif token:
            url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
            headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            try:
                resp = requests.post(url, headers=headers, json=payload, timeout=10)
                if resp.status_code in [200, 201]:
                    g_res = resp.json()
                    google_event_id = g_res.get("id")
                    synced_google = True
                else:
                    logger.error(f"Google API Error {resp.status_code}: {resp.text}")
            except Exception as e:
                logger.error(f"Error posting event to Google OAuth API: {e}")

        if google_event_id:
            database.add_local_calendar_event(
                summary=summary,
                start_time=start_dt,
                end_time=end_dt,
                description=description,
                location=location,
                google_event_id=google_event_id,
                synced_google=1,
                event_id=local_id
            )

        created_results.append({
            "id": google_event_id or local_id,
            "local_id": local_id,
            "google_event_id": google_event_id,
            "summary": summary,
            "start_time": start_dt,
            "end_time": end_dt,
            "synced_google": synced_google
        })

    invalidate_calendar_cache()
    return {
        "success": True,
        "count": len(created_results),
        "events": created_results,
        "items": created_results
    }

@app.delete("/api/calendar/events/{event_id}")
def delete_calendar_event(event_id: str, current_user: str = Depends(get_current_user)):
    invalidate_calendar_cache()
    database.delete_local_calendar_event(event_id)
    service, calendar_id = get_calendar_service_from_env()
    if service:
        try:
            service.events().delete(calendarId=calendar_id, eventId=event_id).execute()
        except Exception as e:
            logger.error(f"Error deleting event via Service Account: {e}")
    else:
        token = get_valid_google_token()
        if token:
            g_cal_id = database.get_setting("google_calendar_id", "primary")
            url = f"https://www.googleapis.com/calendar/v3/calendars/{g_cal_id}/events/{event_id}"
            headers = {"Authorization": f"Bearer {token}"}
            try:
                requests.delete(url, headers=headers, timeout=10)
            except Exception as e:
                logger.error(f"Error deleting event via Google OAuth: {e}")

    return {"message": "Event deleted successfully"}

# --- LINE BOT HELPERS & ENDPOINTS ---

def format_state_summary(state):
    name = state.get("name", "未提供資料")
    age = "未提供"
    if state.get("birthYear") and state.get("birthYear") != "1940" and state.get("birthYear").isdigit():
        try:
            current_year = datetime.now().year
            age = f"{current_year - int(state['birthYear'])}歲 ({state['birthYear']}年次)"
        except:
            pass
    visit_date = state.get("visitDate", "未提供")
    cms = state.get("cmsLvl", "未提供")
    living = state.get("livingStr", "未提供")
    burden = state.get("burdenStr", "未提供")
    foreign = "有" if state.get("hasF") else "無"
    
    conds = "、".join(state.get("selectedConditions", [])) or "無明顯疾病"
    
    plan_type_map = {
        "AA01": "AA01家訪擬定照顧計畫",
        "ReEval": "單位複評計畫擬定",
        "CoVisit": "共訪",
        "NewCase": "新案",
        "PreNewCase": "出準新案",
        "PlanChange": "計畫異動"
    }
    plan_type = state.get("planType", "AA01")
    plan_type_name = plan_type_map.get(plan_type, plan_type)
    
    services = []
    active_services = state.get("activeServices", [])
    service_times = state.get("serviceTimes", {})
    for code in active_services:
        times = service_times.get(code, 1)
        services.append(f"{code}({times}次/月)")
    services_str = "、".join(services) or "尚未配置"
    
    summary = (
        "📋 【目前已收集個案資料摘要】\n"
        f"• 計畫類型：{plan_type_name}\n"
        f"• 個案姓名：{name}\n"
        f"• 年齡/年次：{age}\n"
        f"• 家訪日期：{visit_date}\n"
        f"• CMS 等級：{cms} 級\n"
        f"• 居住型態：{living}\n"
        f"• 照顧者負荷：{burden}\n"
        f"• 聘僱外籍看護：{foreign}\n"
        f"• 疾病史：{conds}\n"
        f"• 已配置服務：{services_str}\n\n"
        "💡 您可以隨時補充或修改資訊，或輸入「完成」來生成完整的照顧計畫書與費用試算。"
    )
    return summary

@app.get("/download/{user_id}")
def download_care_plan(user_id: str):
    state = load_session(user_id)
    if not state or state.get("name") == "未提供資料":
        raise HTTPException(status_code=404, detail="找不到該個案資料，請先在 LINE 上與 AI 進行對話以建立個案記錄！")
        
    result = generate_plan(state)
    plan_text = result.get("planText", "")
    
    html_content = f"""
    <html xmlns:o='urn:schemas-microsoft-com:office:office' xmlns:w='urn:schemas-microsoft-com:office:word' xmlns='http://www.w3.org/TR/REC-html40'>
    <head><meta charset='utf-8'><title>照護計畫書</title></head>
    <body>
        <div style="font-family: 'Microsoft JhengHei', sans-serif; font-size: 14pt; line-height: 1.8;">
            {plan_text.replace("\n", "<br>")}
        </div>
    </body>
    </html>
    """
    
    response_data = '\ufeff' + html_content
    name = state.get("name", "計畫書")
    visit_date = state.get("visitDate")
    
    plan_type_map = {
        "AA01": "AA01",
        "ReEval": "複評",
        "CoVisit": "共訪",
        "NewCase": "新案",
        "PreNewCase": "準新案",
        "PlanChange": "異動",
        "Private": "私人"
    }
    plan_type = state.get("planType", "AA01")
    plan_type_name = plan_type_map.get(plan_type, plan_type)
    
    if visit_date:
        try:
            parts = visit_date.split("-")
            roc_year = int(parts[0]) - 1911
            roc_str = f"{roc_year}{parts[1]}{parts[2]}"
        except Exception:
            roc_str = visit_date
    else:
        today = datetime.now().date()
        roc_year = today.year - 1911
        roc_str = f"{roc_year}{today.month:02d}{today.day:02d}"
        
    filename = f"{roc_str} {name}({plan_type_name}).doc"
    encoded_filename = urllib.parse.quote(filename)
    
    return Response(
        content=response_data.encode('utf-8'),
        media_type="application/msword",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{encoded_filename}"
        }
    )

def parse_calendar_modify_intent(user_text, gemini_api_key):
    import google.generativeai as genai
    import json
    from datetime import datetime, timedelta
    
    local_now = datetime.utcnow() + timedelta(hours=8)
    today_str = local_now.strftime("%Y-%m-%d")
    
    prompt = f"""
你是一個智慧型助理。請分析以下使用者輸入的繁體中文，判斷這是否是一個「修改/變更/調整已有 Google 行事曆行程（或日曆日程）」的指令。
當天日期是：{today_str}

如果是，請將指令中的參數解析出來並回傳 JSON 格式。如果不是，請回傳 {{"is_calendar_modify": false}}。

使用者的輸入："{user_text}"

請嚴格回傳以下 JSON 格式（不要有任何 markdown 包裹，也不要有其他文字）：
{{
  "is_calendar_modify": true,       // 判斷是否為修改行事曆指令。若不是，此鍵為 false 即可
  "target_name": "...",             // 欲修改的行程標題關鍵字/個案姓名（如「曾陳月子」）
  "target_date": "YYYY-MM-DD",     // 原行程的日期（指原本行程排在何時）。如果使用者有指明原本的日期（例如「08/13 曾陳月子...」），請轉換為 YYYY-MM-DD 格式。若未提及原行程的日期（例如「曾陳月子 改到 08/13 13:30」），請填 null
  "new_date": "YYYY-MM-DD",        // 欲修改成的新日期（例如「改到 08/13」或「改到明天」）。若未提及變更後的新日期，請填 null
  "new_time": "HH:MM"              // 欲修改成的新時間（24小時制，如「15:00」、「09:30」）。若未提及變更時間，請回傳 null
}}
"""
    try:
        from core.gemini_helper import generate_content_with_rotation
        response = generate_content_with_rotation(gemini_api_key, "gemini-2.5-flash", prompt)
        text = response.text.strip()
        if text.startswith("```"):
            first_nl = text.find("\n")
            last_bt = text.rfind("```")
            if first_nl != -1 and last_bt != -1:
                text = text[first_nl:last_bt].strip()
        
        # Try to extract JSON if there's extra text around it
        if not text.startswith("{"):
            import re
            json_match = re.search(r'\{.*\}', text, re.DOTALL)
            if json_match:
                text = json_match.group(0)
                
        return json.loads(text)
    except Exception as e:
        logger.error(f"Error parsing modify intent: {e}")
        return {"is_calendar_modify": False}

def parse_batch_calendar_intent(user_text, gemini_api_key):
    import google.generativeai as genai
    import json
    from datetime import datetime, timedelta
    
    local_now = datetime.utcnow() + timedelta(hours=8)
    today_str = local_now.strftime("%Y-%m-%d")
    
    prompt = f"""
你是一個智慧型助理。請分析以下使用者輸入的繁體中文，判斷這是否是一個「批次建立/同步多個 Google 行事曆行程（或日曆日程）」的指令，或者是單一私人日程（如值班、開會等）。
當天日期是：{today_str}

如果是，請將指令中包含的所有日程參數解析出來並回傳 JSON 格式。
如果不是，請回傳 {{"is_batch_calendar": false}}。

請注意：
1. 使用者可能會提供多個行程（例如多個值班、多筆會議、或者多個個案的家訪）。
2. 對於每一個行程，請精確解析出：
   - title: 行程的標題（例如「值班」、「開會」或個案姓名如「李小美」）。如果標題包含個管師私人行程（如「值班」、「開會」、「請假」），請標記計畫類型為 Private。
   - date: 日期（格式為 YYYY-MM-DD）。若使用者只說了「8/10」或「今天」，請根據當天日期 {today_str} 計算出 YYYY-MM-DD 格式。
   - start_time: 開始時間（24小時制，如「08:30」、「13:30」）。若未提及時間，請預設為「09:00」。
   - end_time: 結束時間（24小時制，如「12:30」、「17:30」）。若未提及結束時間，且此行程包含明確的起迄範圍（如「08:30-12:30」），請解析為「12:30」；若未提及且無起迄，請預設為開始時間加 1 小時。
   - plan_type: 計畫類型。如果是私人行程或非個案訪視，為 "Private"；如果是個案家訪，請優先判定為 "ReEval" (複評)、"AA01" (AA01)、"ChuZhun" (出準/出院準備)、"NewCase" (新案)。
   - address: 個案家中的住家地址（字串，若有提及則提取，否則為 null）。

使用者輸入："{user_text}"

請嚴格回傳以下 JSON 格式（不要有任何 markdown 包裹，也不要有其他文字）：
{{
  "is_batch_calendar": true,
  "events": [
    {{
      "title": "...",
      "date": "YYYY-MM-DD",
      "start_time": "HH:MM",
      "end_time": "HH:MM",
      "plan_type": "...",
      "address": "..."
    }}
  ]
}}
"""
    try:
        from core.gemini_helper import generate_content_with_rotation
        response = generate_content_with_rotation(gemini_api_key, "gemini-2.5-flash", prompt)
        text = response.text.strip()
        if text.startswith("```"):
            first_nl = text.find("\n")
            last_bt = text.rfind("```")
            if first_nl != -1 and last_bt != -1:
                text = text[first_nl:last_bt].strip()
        
        if not text.startswith("{"):
            import re
            json_match = re.search(r'\{.*\}', text, re.DOTALL)
            if json_match:
                text = json_match.group(0)
                
        return json.loads(text)
    except Exception as e:
        logger.error(f"Error parsing batch calendar intent: {e}")
        return {"is_batch_calendar": False}

def execute_calendar_modify(intent, user_id):
    from core.calendar_helper import get_oauth_service, get_calendar_service_from_env
    import database
    from datetime import datetime, timedelta
    
    target_name = intent.get("target_name")
    target_date = intent.get("target_date")
    new_date = intent.get("new_date")
    new_time = intent.get("new_time")
    
    if not target_name:
        return "⚠️ 解析修改指令失敗，找不到行程對象。"
        
    oauth_calendar_id = database.get_setting("google_calendar_id", "primary")
    service = get_oauth_service(oauth_calendar_id)
    if service:
        calendar_id = oauth_calendar_id
    else:
        service, calendar_id = get_calendar_service_from_env()
        if not service:
            return "❌ 無法連結您的 Google 行事曆，請檢查設定是否正確。"
            
    try:
        matched_events = []
        
        # 1. Search on target_date if provided
        if target_date:
            time_min = f"{target_date}T00:00:00Z"
            time_max = f"{target_date}T23:59:59Z"
            events_result = service.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy='startTime'
            ).execute()
            events = events_result.get('items', [])
            matched_events = [ev for ev in events if target_name.lower() in ev.get("summary", "").lower()]
            
        # 2. Fallback: Search a wider range if target_date was not provided OR no event matched on target_date
        if not matched_events:
            local_now = datetime.utcnow() + timedelta(hours=8)
            today = local_now.date()
            start_date = today - timedelta(days=14)
            end_date = today + timedelta(days=60)
            time_min = f"{start_date.isoformat()}T00:00:00Z"
            time_max = f"{end_date.isoformat()}T23:59:59Z"
            
            events_result = service.events().list(
                calendarId=calendar_id,
                timeMin=time_min,
                timeMax=time_max,
                singleEvents=True,
                orderBy='startTime'
            ).execute()
            events = events_result.get('items', [])
            matched_events = [ev for ev in events if target_name.lower() in ev.get("summary", "").lower()]
            
        if not matched_events:
            if target_date:
                return f"🔍 找不到 {target_date} 上（或前後 14 天到 60 天內）標題含有「{target_name}」的行事曆行程。"
            else:
                return f"🔍 找不到近期內（前後 14 天到 60 天內）標題含有「{target_name}」的行事曆行程。"
                
        if len(matched_events) > 1:
            event_strs = []
            for ev in matched_events:
                start_dateTime = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                if start_dateTime:
                    dt_part = start_dateTime.split("T")[0]
                    time_part = ""
                    if "T" in start_dateTime:
                        time_part = " " + start_dateTime.split("T")[1][:5]
                    event_strs.append(f"「{ev.get('summary')}」({dt_part}{time_part})")
                else:
                    event_strs.append(f"「{ev.get('summary')}」")
            titles = "、".join(event_strs)
            return f"⚠️ 找到多筆相符的行程：{titles}，請提供更明確的標題或日期以便修改。"
            
        event = matched_events[0]
        event_id = event["id"]
        original_summary = event.get("summary", "")
        
        # Calculate new time bounds
        start_time_iso = None
        end_time_iso = None
        
        # Get original event times
        orig_start = event.get("start", {}).get("dateTime")
        orig_end = event.get("end", {}).get("dateTime")
        
        if not orig_start:
            # All day event, skip time calculations
            return f"⚠️ 行程「{original_summary}」為整天活動，暫不支援變更時間。"
            
        # Determine actual new date (keep original if not specified)
        orig_date = orig_start.split("T")[0] if "T" in orig_start else orig_start
        new_date = new_date or orig_date
        
        try:
            # Parse duration
            if orig_start.endswith("Z"):
                start_dt = datetime.fromisoformat(orig_start[:-1])
                end_dt = datetime.fromisoformat(orig_end[:-1])
            else:
                start_dt = datetime.fromisoformat(orig_start)
                end_dt = datetime.fromisoformat(orig_end)
            duration = end_dt - start_dt
        except Exception:
            duration = timedelta(hours=1)
            
        # Parse new start datetime
        if new_time:
            new_start_dt = datetime.fromisoformat(f"{new_date}T{new_time}:00")
        else:
            # Keep original time but change date
            if orig_start.endswith("Z"):
                orig_time_part = orig_start.split("T")[1][:-1] # e.g. 09:00:00
            else:
                orig_time_part = orig_start.split("T")[1].split("+")[0].split("-")[0]
            new_start_dt = datetime.fromisoformat(f"{new_date}T{orig_time_part}")
            
        new_end_dt = new_start_dt + duration
        
        # Update body
        event_body = {
            'summary': event.get('summary'),
            'description': event.get('description'),
            'location': event.get('location'),
            'start': {
                'dateTime': new_start_dt.isoformat(),
                'timeZone': 'Asia/Taipei',
            },
            'end': {
                'dateTime': new_end_dt.isoformat(),
                'timeZone': 'Asia/Taipei',
            }
        }
        
        # Patch/update the event
        updated_event = service.events().patch(
            calendarId=calendar_id,
            eventId=event_id,
            body=event_body
        ).execute()
        
        # Format date for response
        try:
            # Display ROC year
            parts = new_date.split("-")
            roc_year = int(parts[0]) - 1911
            display_date = f"民國 {roc_year} 年 {parts[1]} 月 {parts[2]} 日"
        except Exception:
            display_date = new_date
            
        display_time = new_time if new_time else new_start_dt.strftime("%H:%M")
        
        # Also update the active session!
        from core.chatbot import load_session, save_session, load_session_by_name
        state = load_session(user_id)
        if state:
            if state.get("name") != target_name:
                loaded_state = load_session_by_name(target_name)
                if loaded_state:
                    # Merge loaded state into current state
                    for k, v in loaded_state.items():
                        if k != "_history":
                            state[k] = v
                state["name"] = target_name
                
            state["visitDate"] = new_date
            if new_time:
                state["visitTime"] = new_time
            state["googleEventId"] = event_id
            save_session(user_id, state)
            
        return f"📅 成功更新 Google 行事曆行程！\n\n• 行程：「{original_summary}」\n• 新日期：{display_date}\n• 新時間：{display_time}"
        
    except Exception as e:
        logger.error(f"Error executing calendar modify: {e}")
        return f"❌ 修改行事曆行程時發生錯誤：{str(e)}"

@app.post("/api/line/webhook")
async def line_webhook(request: Request):
    body = await request.body()
    body_str = body.decode('utf-8')
    signature = request.headers.get("x-line-signature", "")
    
    # Retrieve configuration settings: DB first, then env var fallback
    channel_secret = database.get_setting("line_channel_secret") or os.environ.get("LINE_CHANNEL_SECRET")
    channel_access_token = database.get_setting("line_channel_access_token") or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    authorized_user_id = database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID")
    gemini_api_key = database.get_setting("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
    
    if not channel_secret or not channel_access_token:
        logger.warning("Line webhook received, but Line settings are not configured.")
        return {"status": "Line configuration missing"}
        
    handler = WebhookHandler(channel_secret)
    configuration = Configuration(access_token=channel_access_token)
    configuration.verify_ssl = False
    
    # Retrieve host base URL dynamically for the doc download link
    base_url = str(request.base_url).rstrip('/')
    
    @handler.add(MessageEvent, message=TextMessageContent)
    def handle_message(event):
        user_text = event.message.text.strip()
        user_id = event.source.user_id
        
        # Check if user is the authorized supervisor
        if authorized_user_id and user_id != authorized_user_id:
            logger.warning(f"Line message from unauthorized user ID: {user_id}")
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text="⚠️ 系統錯誤：此帳號未獲得授權，無法使用本長照 AI 助理。")]
                    )
                )
            return

        def run_calendar_sync_flow():
            target_state = load_session(user_id)
            if target_state.get("name") == "未提供資料":
                return "⚠️ 尚未開始建立個案，請先輸入個案的姓名（如「個案名字是張三」）或行程內容（如「去衛生局開會」）以開始建立資料！"
            elif not target_state.get("visitDate"):
                return "⚠️ 尚未設定訪視日期，請先設定日期時間（例如輸入：「家訪時間為 10/24 14:00」），然後再同步行事曆。"
            
            try:
                # Check for same-day preceding events first (within 1.5 hours)
                from core.calendar_helper import get_oauth_service, get_calendar_service_from_env
                oauth_calendar_id = database.get_setting("google_calendar_id", "primary")
                service = get_oauth_service(oauth_calendar_id)
                if service:
                    calendar_id = oauth_calendar_id
                else:
                    service, calendar_id = get_calendar_service_from_env()
                    
                preceding_event = None
                address = target_state.get("address")
                
                if service and target_state.get("visitDate") and address:
                    try:
                        visit_date = target_state.get("visitDate")
                        visit_time = target_state.get("visitTime", "09:00")
                        current_dt = datetime.fromisoformat(f"{visit_date}T{visit_time}:00")
                        
                        time_min = f"{visit_date}T00:00:00Z"
                        time_max = f"{visit_date}T23:59:59Z"
                        events_result = service.events().list(
                            calendarId=calendar_id,
                            timeMin=time_min,
                            timeMax=time_max,
                            singleEvents=True,
                            orderBy='startTime'
                        ).execute()
                        events = events_result.get('items', [])
                        
                        min_diff = None
                        for ev in events:
                            if ev.get("id") == target_state.get("googleEventId"):
                                continue
                            ev_start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                            if not ev_start:
                                continue
                            try:
                                if ev_start.endswith("Z"):
                                    ev_dt = datetime.fromisoformat(ev_start[:-1])
                                else:
                                    ev_dt = datetime.fromisoformat(ev_start)
                                ev_dt = ev_dt.replace(tzinfo=None)
                                
                                diff_sec = (current_dt - ev_dt).total_seconds()
                                if 0 <= diff_sec <= 90 * 60: # Within 1.5 hours
                                    if min_diff is None or diff_sec < min_diff:
                                        min_diff = diff_sec
                                        preceding_event = ev
                            except Exception:
                                pass
                    except Exception as se:
                        logger.error(f"Error checking preceding event: {se}")

                type_str = "私人行程" if target_state.get("planType") == "Private" else "家訪行程"
                addr_str = f"\n• 地點：{address}" if address else ""
                action_str = "更新" if target_state.get("googleEventId") else "新增"
                
                travel_str = ""
                # Clear previous overrides
                target_state["override_start_address"] = None
                target_state["override_source_name"] = None
                target_state["preceding_info"] = None
                
                if address:
                    # 1. Try preceding case within 1.5 hours first
                    if preceding_event and preceding_event.get("location"):
                        preceding_addr = preceding_event.get("location")
                        preceding_summary = preceding_event.get("summary", "")
                        preceding_name = preceding_summary
                        if preceding_summary:
                            parts = preceding_summary.strip().split()
                            if len(parts) >= 2 and not preceding_summary.startswith("📋"):
                                preceding_name = parts[0]
                            elif "家訪：" in preceding_summary:
                                preceding_name = preceding_summary.split("家訪：")[1].split(" ")[0].split("(")[0]
                            elif "家訪:" in preceding_summary:
                                preceding_name = preceding_summary.split("家訪:")[1].split(" ")[0].split("(")[0]
                        
                        target_state["preceding_info"] = {
                            "addr": preceding_addr,
                            "name": preceding_name
                        }
                        
                        try:
                            from core.calendar_helper import get_travel_time
                            t_preceding = get_travel_time(preceding_addr, address)
                            if t_preceding:
                                min_p = t_preceding["minutes"]
                                km_p = t_preceding["distance"]
                                travel_str = f"\n• 🚗 預估交通車程：約 {min_p} 分鐘 ({km_p} 公里，自前一個案「{preceding_name}」出發)"
                                target_state["override_start_address"] = preceding_addr
                                target_state["override_source_name"] = f"個案「{preceding_name}」家"
                        except Exception as te:
                            logger.error(f"Error calculating preceding travel time: {te}")
                    
                    # 2. Fallback to starting address (clinic) if no preceding event or calculation failed
                    if not travel_str:
                        starting_addr = database.get_setting("google_starting_address", "")
                        if starting_addr:
                            try:
                                from core.calendar_helper import get_travel_time
                                t_starting = get_travel_time(starting_addr, address)
                                if t_starting:
                                    min_s = t_starting["minutes"]
                                    km_s = t_starting["distance"]
                                    travel_str = f"\n• 🚗 預估交通車程：約 {min_s} 分鐘 ({km_s} 公里，自服務起點出發)"
                                    target_state["override_start_address"] = starting_addr
                                    target_state["override_source_name"] = "服務起點"
                            except Exception as te:
                                logger.error(f"Error calculating starting travel time: {te}")
                
                target_state["pending_calendar_confirm"] = True
                from core.chatbot import save_session
                save_session(user_id, target_state)
                
                msg = (
                    f"📅 確認要將以下行程{action_str}至 Google 行事曆嗎？\n\n"
                    f"• 類型：{type_str}\n"
                    f"• 對象：{target_state.get('name')}\n"
                    f"• 時間：{target_state.get('visitDate')} {target_state.get('visitTime', '09:00')}"
                    f"{addr_str}"
                    f"{travel_str}\n\n"
                    f"👉 請回覆「是」確認，或「否」取消。"
                )
                return msg
            except Exception as e:
                logger.error(f"Error building calendar: {e}")
                return f"❌ 同步行事曆時發生錯誤：{str(e)}"
            
        # Check if there is a pending plan date confirmation (是/否)
        state = load_session(user_id)
        pending_plan_date_confirm = state.get("pending_plan_date_confirm")
        if pending_plan_date_confirm and user_text in ["是", "好", "確認", "對", "yes", "YES", "確定"]:
            state["pending_plan_date_confirm"] = None
            state["visitDateConfirmed"] = True
            state["visitDateChanged"] = False  # Reset
            from core.chatbot import save_session as _save
            _save(user_id, state)
            
            try:
                result = generate_plan(state)
                fee_preview = result['feeStr']
                plan_preview = result['planText']
                download_url = f"{base_url}/download/{user_id}"
                
                drive_msg = ""
                try:
                    from core.drive_helper import upload_plan_to_drive
                    drive_res = upload_plan_to_drive(state, plan_preview)
                    if isinstance(drive_res, dict) and drive_res.get("success"):
                        drive_url = drive_res.get("link")
                        drive_msg = f"\n\n☁️ 已自動存檔至您的 Google 雲端硬碟！\n點此開啟/編輯線上版：\n{drive_url}"
                    else:
                        err_detail = drive_res.get('error') if isinstance(drive_res, dict) else (str(drive_res) if drive_res else "無法取得雲端存檔狀態")
                        drive_msg = f"\n\n⚠️ 雲端存檔失敗：{err_detail}"
                except Exception as de:
                    logger.error(f"Error in automatic Google Drive upload: {de}")
                    drive_msg = f"\n\n⚠️ 雲端存檔失敗 (例外錯誤)：{str(de)}"
                    
                plan_intro = plan_preview[:800] + "\n...（完整內容請下載 Word 檔）" if len(plan_preview) > 800 else plan_preview
                reply_msg = (
                    f"{fee_preview}\n\n"
                    "====================\n"
                    f"📄 計畫書預覽（前段）：\n{plan_intro}\n"
                    "====================\n"
                    f"⬇️ 點此下載完整 Word 檔：\n{download_url}"
                    f"{drive_msg}"
                )
            except Exception as e:
                logger.error(f"Error generating plan: {e}")
                reply_msg = f"生成計畫書時發生錯誤：{str(e)}\n請確認個案資料是否完整，或輸入「重新開始」重試。"
                
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return
        elif pending_plan_date_confirm and user_text in ["否", "不用", "不要", "取消", "no", "NO", "算了"]:
            state["pending_plan_date_confirm"] = None
            from core.chatbot import save_session as _save
            _save(user_id, state)
            reply_msg = "✅ 已暫停生成計畫書。您可以輸入「更改日期為 10/24」來調整日期，或再次輸入「完成」來產出計畫書。"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return

        # Check if there is a pending batch calendar confirmation (是/否)
        pending_batch_confirm = state.get("pending_batch_confirm")
        if pending_batch_confirm and user_text in ["是", "好", "確認", "對", "yes", "YES", "加入", "同步", "確定"]:
            state["pending_batch_confirm"] = None
            pending_events = state.get("pending_batch_events", [])
            state["pending_batch_events"] = []
            
            from core.chatbot import save_session as _save
            
            # If it is a single event, automatically initialize/set it as the active session state
            if len(pending_events) == 1:
                ev = pending_events[0]
                from core.chatbot import load_session_by_name
                title = ev.get("title")
                loaded_state = load_session_by_name(title)
                if loaded_state:
                    # Merge loaded state into current state
                    for k, v in loaded_state.items():
                        if k != "_history":
                            state[k] = v
                
                state["name"] = title
                state["visitDate"] = ev.get("date")
                state["visitTime"] = ev.get("start_time", "09:00")
                state["planType"] = ev.get("plan_type", "AA01")
                if ev.get("address"):
                    state["address"] = ev.get("address")
            
            _save(user_id, state)
            
            success_count = 0
            fail_count = 0
            results_list = []
            
            try:
                from core.calendar_helper import sync_to_calendar
                import os
                
                for ev in pending_events:
                    title = ev.get("title")
                    date_str = ev.get("date")
                    start_time = ev.get("start_time", "09:00")
                    end_time = ev.get("end_time")
                    plan_type = ev.get("plan_type", "Private")
                    address = ev.get("address")
                    
                    case_state = None
                    if plan_type != "Private":
                        session_path = os.path.join(os.path.dirname(__file__), "sessions", f"{title}.json")
                        if os.path.exists(session_path):
                            try:
                                with open(session_path, "r", encoding="utf-8") as f:
                                    case_state = json.load(f)
                            except Exception as le:
                                logger.error(f"Error loading session file for {title}: {le}")
                                
                    if not case_state:
                        case_state = {
                            "name": title,
                            "visitDate": date_str,
                            "visitTime": start_time,
                            "planType": plan_type,
                            "address": address or ""
                        }
                    else:
                        case_state["visitDate"] = date_str
                        case_state["visitTime"] = start_time
                        if address:
                            case_state["address"] = address
                        if plan_type:
                            case_state["planType"] = plan_type
                            
                    sync_res = sync_to_calendar(
                        case_state,
                        override_end_time=end_time
                    )
                    
                    if sync_res.get("success"):
                        success_count += 1
                        results_list.append(f"• {date_str} {start_time}-{end_time or ''} {title} (成功)")
                        if len(pending_events) == 1:
                            state["googleEventId"] = sync_res.get("event_id")
                    else:
                        fail_count += 1
                        results_list.append(f"• {date_str} {start_time} {title} (失敗: {sync_res.get('error')})")
                
                # Save session again to persist googleEventId
                _save(user_id, state)
            except Exception as e:
                logger.error(f"Error in batch calendar sync: {e}")
                reply_msg = f"❌ 同步批次行事曆時發生錯誤：{str(e)}"
            else:
                reply_msg = f"📅 批次行事曆同步完成！\n• 成功：{success_count} 筆\n• 失敗：{fail_count} 筆\n\n詳細明細：\n" + "\n".join(results_list)
                
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return
            
        elif pending_batch_confirm and user_text in ["否", "不用", "不要", "取消", "no", "NO", "算了"]:
            state["pending_batch_confirm"] = None
            state["pending_batch_events"] = []
            from core.chatbot import save_session as _save
            _save(user_id, state)
            reply_msg = "✅ 已取消，行程不會加入 Google 行事曆。"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return

        # Check if there is a pending calendar confirmation (是/否)
        pending_confirm = state.get("pending_calendar_confirm")
        if pending_confirm and user_text in ["..."]:  # just placeholder to ensure match
            pass
        elif pending_confirm and user_text in ["是", "好", "確認", "對", "yes", "YES", "加入", "同步", "確定"]:
            # User confirmed — proceed with calendar sync
            state["pending_calendar_confirm"] = None
            try:
                from core.calendar_helper import sync_to_calendar
                from core.chatbot import save_session as _save
                has_event = bool(state.get("googleEventId"))
                sync_res = sync_to_calendar(
                    state,
                    override_start_address=state.get("override_start_address"),
                    override_source_name=state.get("override_source_name")
                )
                if sync_res.get("success"):
                    state["googleEventId"] = sync_res.get("event_id")
                    # Clear overrides from state now that they are applied
                    state["override_start_address"] = None
                    state["override_source_name"] = None
                    _save(user_id, state)
                    action_str = "更新" if has_event else "建立"
                    type_str = "私人行程" if state.get("planType") == "Private" else "家訪行程"
                    addr_str = f"\n地點：{state.get('address')}" if state.get('address') else ""
                    travel_str = f"\n🚗 預估車程：{sync_res.get('travel_time')}" if sync_res.get("travel_time") else ""
                    reply_msg = f"📅 已成功在 Google 行事曆{action_str}此{type_str}！\n\n個案：{state.get('name')}\n時間：{state.get('visitDate')} {state.get('visitTime', '09:00')}{addr_str}{travel_str}"
                else:
                    _save(user_id, state)
                    reply_msg = f"❌ 同步行事曆失敗：{sync_res.get('error')}"
            except Exception as e:
                logger.error(f"Error confirming calendar sync: {e}")
                reply_msg = f"❌ 同步行事曆時發生錯誤：{str(e)}"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return
        elif pending_confirm and any(k in user_text for k in ["診所", "起點", "起點出發"]):
            # Override starting point to starting address (clinic)
            address = state.get("address")
            starting_addr = database.get_setting("google_starting_address", "")
            if not starting_addr:
                reply_msg = "⚠️ 系統尚未設定「服務起點地址」，無法改自服務起點出發。請至儀表板系統設定頁面設定。"
            else:
                try:
                    from core.calendar_helper import get_travel_time
                    t_starting = get_travel_time(starting_addr, address)
                    if t_starting:
                        min_s = t_starting["minutes"]
                        km_s = t_starting["distance"]
                        state["override_start_address"] = starting_addr
                        state["override_source_name"] = "服務起點"
                        from core.chatbot import save_session as _save
                        _save(user_id, state)
                        reply_msg = (
                            f"🚗 已手動將車程起點改為【服務起點】！\n"
                            f"• 預估交通車程：約 {min_s} 分鐘 ({km_s} 公里)\n\n"
                            f"👉 請回覆「是」確認加入行事曆，或「否」取消。"
                        )
                    else:
                        reply_msg = "❌ 無法估算車程（可能地圖服務超時），請再試一次或直接輸入「是」同步行事曆。"
                except Exception as te:
                    logger.error(f"Error overriding start point to clinic: {te}")
                    reply_msg = f"❌ 變更起點時發生錯誤：{str(te)}"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return

        elif pending_confirm and any(k in user_text for k in ["前案", "前一案", "前個案", "上一個"]):
            # Override starting point to preceding event
            address = state.get("address")
            preceding_info = state.get("preceding_info")
            if not preceding_info or not preceding_info.get("addr"):
                reply_msg = "⚠️ 本次行程前 1.5 小時內，無偵測到其他日曆行程，無法改自前個案出發。"
            else:
                preceding_addr = preceding_info["addr"]
                preceding_name = preceding_info["name"]
                try:
                    from core.calendar_helper import get_travel_time
                    t_preceding = get_travel_time(preceding_addr, address)
                    if t_preceding:
                        min_p = t_preceding["minutes"]
                        km_p = t_preceding["distance"]
                        state["override_start_address"] = preceding_addr
                        state["override_source_name"] = f"個案「{preceding_name}」家"
                        from core.chatbot import save_session as _save
                        _save(user_id, state)
                        reply_msg = (
                            f"🚗 已手動將車程起點改為【前一個案「{preceding_name}」家】！\n"
                            f"• 預估交通車程：約 {min_p} 分鐘 ({km_p} 公里)\n\n"
                            f"👉 請回覆「是」確認加入行事曆，或「否」取消。"
                        )
                    else:
                        reply_msg = "❌ 無法估算車程（可能地圖服務超時），請再試一次或直接輸入「是」同步行事曆。"
                except Exception as te:
                    logger.error(f"Error overriding start point to preceding: {te}")
                    reply_msg = f"❌ 變更起點時發生錯誤：{str(te)}"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return

        elif pending_confirm and user_text in ["否", "不用", "不要", "取消", "no", "NO", "算了"]:
            # User cancelled
            state["pending_calendar_confirm"] = None
            from core.chatbot import save_session as _save
            _save(user_id, state)
            reply_msg = "✅ 已取消，行程不會加入 Google 行事曆。"
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text=reply_msg)]
                    )
                )
            return

        reply_msg = ""
        
        # Process command keyword matching
        if user_text in ["重新開始", "reset", "清空", "清除", "重新開始擬定"]:
            clear_session(user_id)
            reply_msg = "🧹 已清除目前的紀錄！我們可以開始為新個案填寫資料了。請輸入個案姓名或基本概況開始。"
        elif user_text in ["自訂規則", "學習清單", "記憶", "rules"]:
            rules = load_rules(user_id)
            if rules:
                reply_msg = "🧠 【已學習的自訂規則清單】：\n" + "\n".join([f"• {r}" for r in rules]) + "\n\n💡 提示：輸入「清除記憶」即可清空這些自訂規則。"
            else:
                reply_msg = "🧠 目前暫無自訂學習規則。您可以直接對話告訴我，例如：「記住，陳照專的名字是陳美麗」，我會自動學習並套用。"
        elif user_text in ["清除記憶", "忘記規則", "重新學習", "forget"]:
            clear_rules(user_id)
            reply_msg = "🧹 已成功清除所有已學習的自訂規則與記憶！恢復出廠設定。"
        elif user_text in ["目前資料", "狀態", "資料", "status"]:
            state = load_session(user_id)
            reply_msg = format_state_summary(state)
        elif user_text in ["個案清單", "清單", "list"]:
            from core.chatbot import SESSION_DIR, mongo_db
            import os
            os.makedirs(SESSION_DIR, exist_ok=True)
            files = os.listdir(SESSION_DIR)
            cases = set()
            for f in files:
                if f.endswith(".json"):
                    name = f[:-5]
                    if not (name.startswith("U") and len(name) > 30) and name != "test_user_999" and not name.startswith("rules_"):
                         cases.add(name)
            
            # Read MongoDB cases
            if mongo_db is not None:
                try:
                    docs = mongo_db.get_collection("sessions").find({"user_id": {"$regex": "^case_"}})
                    for doc in docs:
                        name = doc["user_id"].replace("case_", "")
                        cases.add(name)
                except Exception as e:
                    logger.error(f"Error querying cases from MongoDB: {e}")
                    
            cases_list = sorted(list(cases))
            if cases_list:
                reply_msg = "📂 系統中可用的個案資料有：\n" + "\n".join([f"• {c}" for c in cases_list]) + "\n\n💡 輸入「載入 <個案姓名>」即可載入資料！\n例如：載入 張惠美"
            else:
                reply_msg = "📂 目前沒有已解析的個案資料。"
        elif user_text.startswith("載入") or user_text.lower().startswith("load "):
            from core.chatbot import load_session_by_name, save_session
            case_name = ""
            if user_text.startswith("載入 "):
                case_name = user_text[3:].strip()
            elif user_text.startswith("載入"):
                case_name = user_text[2:].strip()
            elif user_text.lower().startswith("load "):
                case_name = user_text[5:].strip()
                
            if not case_name:
                reply_msg = "⚠️ 請指定要載入的個案姓名，例如「載入 張惠美」。"
            else:
                loaded_state = load_session_by_name(case_name)
                if loaded_state:
                    try:
                        save_session(user_id, loaded_state)
                        summary = format_state_summary(loaded_state)
                        reply_msg = f"✅ 已成功載入個案「{case_name}」的資料！\n\n{summary}"
                    except Exception as e:
                        reply_msg = f"❌ 載入個案資料時發生錯誤: {str(e)}"
                else:
                    reply_msg = f"❌ 找不到個案「{case_name}」的資料檔。您可輸入「個案清單」查詢可用個案。"
        elif user_text in ["完成", "生成計畫書", "生成", "確認", "出計畫書", "產出", "產出計畫書", "直接生成", "ok", "OK", "好了", "搞定"]:
            state = load_session(user_id)
            if state.get("name") == "未提供資料":
                reply_msg = "⚠️ 尚未開始建立個案，請先輸入個案的姓名（如「個案名字是張三」）以開始建立資料！"
            elif state.get("visitDateChanged") and not state.get("visitDateConfirmed"):
                visit_date = state.get("visitDate")
                try:
                    parts = visit_date.split("-")
                    roc_year = int(parts[0]) - 1911
                    roc_date_str = f"{roc_year} 年 {parts[1]} 月 {parts[2]} 日"
                except Exception:
                    roc_date_str = visit_date
                
                state["pending_plan_date_confirm"] = True
                from core.chatbot import save_session as _save
                _save(user_id, state)
                
                reply_msg = (
                    f"📅 偵測到訪視日期已修改為：民國 {roc_date_str}。\n"
                    f"請問確定以此修改後的日期生成計畫書嗎？\n\n"
                    f"👉 請回覆「是」確認生成，或「更改日期為 7/10」以進行修改。"
                )
            else:
                try:
                    result = generate_plan(state)
                    fee_preview = result['feeStr']
                    plan_preview = result['planText']
                    download_url = f"{base_url}/download/{user_id}"
                    
                    # Try to upload to Google Drive if configured
                    drive_msg = ""
                    try:
                        from core.drive_helper import upload_plan_to_drive
                        drive_res = upload_plan_to_drive(state, plan_preview)
                        if isinstance(drive_res, dict) and drive_res.get("success"):
                            drive_url = drive_res.get("link")
                            drive_msg = f"\n\n☁️ 已自動存檔至您的 Google 雲端硬碟！\n點此開啟/編輯線上版：\n{drive_url}"
                        else:
                            err_detail = drive_res.get('error') if isinstance(drive_res, dict) else (str(drive_res) if drive_res else "無法取得雲端存檔狀態")
                            drive_msg = f"\n\n⚠️ 雲端存檔失敗：{err_detail}"
                    except Exception as de:
                        logger.error(f"Error in automatic Google Drive upload: {de}")
                        drive_msg = f"\n\n⚠️ 雲端存檔失敗 (例外錯誤)：{str(de)}"
                        
                    plan_intro = plan_preview[:800] + "\n...（完整內容請下載 Word 檔）" if len(plan_preview) > 800 else plan_preview
                    reply_msg = (
                        f"{fee_preview}\n\n"
                        "====================\n"
                        f"📄 計畫書預覽（前段）：\n{plan_intro}\n"
                        "====================\n"
                        f"⬇️ 點此下載完整 Word 檔：\n{download_url}"
                        f"{drive_msg}"
                    )
                except Exception as e:
                    logger.error(f"Error generating plan: {e}")
                    reply_msg = f"生成計畫書時發生錯誤：{str(e)}\n請確認個案資料是否完整，或輸入「重新開始」重試。"
        elif any(kw in user_text for kw in [
            "建立行事曆", "新增行事曆", "增加行事曆", "加入行事曆", "加行事曆", 
            "建立日程", "排入行事曆", "同步行事曆", "排行程", "同步到行事曆", 
            "建立行程", "新增行程", "加入行程", "排程", "加行程", "增加行程", 
            "排入行程", "排行程", "加入日曆", "同步日曆", "建立日曆", "新增日曆", 
            "排日曆", "排入日曆", "同步到日曆"
        ]) and len(user_text) < 12:
            calendar_flow_res = run_calendar_sync_flow()
            if calendar_flow_res == "__HANDLED__":
                return
            reply_msg = calendar_flow_res
        elif any(user_text.lower().startswith(prefix) for prefix in [
            "待辦事項", "新增待辦", "待辦",
            "代辦事項", "新增代辦", "代辦",
            "todo"
        ]) and not any(kw in user_text for kw in ["代購", "代買"]):
            import re
            
            # Find the matching prefix to extract content
            todo_title = ""
            for prefix in [
                "待辦事項：", "待辦事項:", "待辦事項 ", "待辦事項",
                "新增待辦：", "新增待辦:", "新增待辦 ", "新增待辦",
                "待辦：", "待辦:", "待辦 ", "待辦",
                "代辦事項：", "代辦事項:", "代辦事項 ", "代辦事項",
                "新增代辦：", "新增代辦:", "新增代辦 ", "新增代辦",
                "代辦：", "代辦:", "代辦 ", "代辦",
                "todo:", "todo：", "todo "
            ]:
                if user_text.lower().startswith(prefix):
                    todo_title = user_text[len(prefix):].strip()
                    todo_title = todo_title.lstrip(" :：")
                    break
            
            if not todo_title:
                reply_msg = "⚠️ 請提供待辦事項的內容！\n例如：\n• 待辦：下午兩點與陳照專開會\n• todo: 買感冒藥"
            else:
                try:
                    priority = 'medium'
                    # Check for priority prefixes
                    if todo_title.startswith("高：") or todo_title.startswith("高:") or todo_title.lower().startswith("high:") or todo_title.lower().startswith("high："):
                        priority = 'high'
                        for p_prefix in ["高：", "高:", "high:", "high："]:
                            if todo_title.lower().startswith(p_prefix):
                                todo_title = todo_title[len(p_prefix):].strip()
                                break
                    elif todo_title.startswith("低：") or todo_title.startswith("低:") or todo_title.lower().startswith("low:") or todo_title.lower().startswith("low："):
                        priority = 'low'
                        for p_prefix in ["低：", "低:", "low:", "low："]:
                            if todo_title.lower().startswith(p_prefix):
                                todo_title = todo_title[len(p_prefix):].strip()
                                break
                    elif todo_title.startswith("中：") or todo_title.startswith("中:") or todo_title.lower().startswith("medium:") or todo_title.lower().startswith("medium："):
                        priority = 'medium'
                        for p_prefix in ["中：", "中:", "medium:", "medium："]:
                            if todo_title.lower().startswith(p_prefix):
                                todo_title = todo_title[len(p_prefix):].strip()
                                break
                    
                    # Parse due date
                    due_date = None
                    # Calculate local date/time (Asia/Taipei UTC+8)
                    local_now = datetime.utcnow() + timedelta(hours=8)
                    
                    if "明天" in todo_title:
                        due_date = (local_now + timedelta(days=1)).strftime("%Y-%m-%d")
                        todo_title = todo_title.replace("明天", "").strip()
                    elif "後天" in todo_title:
                        due_date = (local_now + timedelta(days=2)).strftime("%Y-%m-%d")
                        todo_title = todo_title.replace("後天", "").strip()
                    elif "今天" in todo_title:
                        due_date = local_now.strftime("%Y-%m-%d")
                        todo_title = todo_title.replace("今天", "").strip()
                    
                    if not due_date:
                        # Match YYYY-MM-DD or YYYY/MM/DD
                        full_date_match = re.search(r'\b(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b', todo_title)
                        if full_date_match:
                            year = int(full_date_match.group(1))
                            month = int(full_date_match.group(2))
                            day = int(full_date_match.group(3))
                            due_date = f"{year:04d}-{month:02d}-{day:02d}"
                            todo_title = todo_title.replace(full_date_match.group(0), "").strip()
                        else:
                            # Match MM-DD or MM/DD (e.g. 6/30 or 06-30)
                            short_date_match = re.search(r'\b(\d{1,2})[-/](\d{1,2})\b', todo_title)
                            if short_date_match:
                                year = local_now.year
                                month = int(short_date_match.group(1))
                                day = int(short_date_match.group(2))
                                due_date = f"{year:04d}-{month:02d}-{day:02d}"
                                todo_title = todo_title.replace(short_date_match.group(0), "").strip()
                    
                    # Clean up trailing/leading helper words, colons, spaces, and punctuation
                    todo_title = re.sub(r'\b(期限|截止)[:：]?\s*$', '', todo_title).strip()
                    todo_title = re.sub(r'^(期限|截止)[:：]?\s*', '', todo_title).strip()
                    todo_title = todo_title.strip(" :：,-_")
                    
                    # If cleaning made it empty, use a default title
                    if not todo_title:
                        todo_title = "未命名任務"
                    
                    # Add to sqlite database
                    todo_id = database.add_todo(todo_title, priority, due_date)
                    from core.drive_helper import backup_todos_to_drive
                    threading.Thread(target=backup_todos_to_drive, daemon=True).start()
                    
                    priority_zh = {"high": "高", "medium": "中", "low": "低"}.get(priority, "中")
                    date_info = f"\n• 截止日期：{due_date}" if due_date else ""
                    reply_msg = (
                        f"✅ 已成功新增待辦事項：\n"
                        f"• 內容：「{todo_title}」\n"
                        f"• 優先度：{priority_zh}{date_info}"
                    )
                except Exception as e:
                    logger.error(f"Error adding todo from LINE: {e}")
                    reply_msg = f"❌ 新增待辦事項時發生錯誤：{str(e)}"
        elif any(user_text.lower().startswith(kw) for kw in ["完成待辦", "完成代辦"]):
            kw = ""
            for prefix in ["完成待辦", "完成代辦"]:
                if user_text.lower().startswith(prefix):
                    kw = user_text[len(prefix):].strip().lstrip(" :：")
                    break
            if not kw:
                reply_msg = "⚠️ 請提供要標記完成的待辦事項名稱或關鍵字！\n例如：\n• 完成待辦 買牛奶\n• 完成代辦 下午開會"
            else:
                todos = database.get_todos()
                uncompleted_todos = [t for t in todos if not t.get("completed")]
                matched = [t for t in uncompleted_todos if kw.lower() in t.get("title", "").lower()]
                
                if not matched:
                    reply_msg = f"🔍 找不到含有「{kw}」的未完成待辦事項。"
                else:
                    target = matched[0]
                    database.update_todo(target["id"], completed=1)
                    from core.drive_helper import backup_todos_to_drive
                    threading.Thread(target=backup_todos_to_drive, daemon=True).start()
                    reply_msg = f"✅ 已成功將待辦事項「{target['title']}」標記為完成！"
        elif any(user_text.lower().startswith(kw) for kw in ["刪除待辦", "刪除代辦", "取消待辦", "取消代辦"]):
            kw = ""
            for prefix in ["刪除待辦", "刪除代辦", "取消待辦", "取消代辦"]:
                if user_text.lower().startswith(prefix):
                    kw = user_text[len(prefix):].strip().lstrip(" :：")
                    break
            if not kw:
                reply_msg = "⚠️ 請提供要取消的待辦事項名稱或關鍵字！\n例如：\n• 取消待辦 買牛奶\n• 刪除待辦 下午開會"
            else:
                todos = database.get_todos()
                uncompleted_todos = [t for t in todos if not t.get("completed")]
                matched = [t for t in uncompleted_todos if kw.lower() in t.get("title", "").lower()]
                if not matched:
                    matched = [t for t in todos if kw.lower() in t.get("title", "").lower()]
                
                if not matched:
                    reply_msg = f"🔍 找不到含有「{kw}」的待辦事項。"
                else:
                    target = matched[0]
                    new_title = target["title"]
                    if not new_title.endswith(" (已取消)"):
                        new_title = f"{new_title} (已取消)"
                    database.update_todo(target["id"], title=new_title, completed=1)
                    from core.drive_helper import backup_todos_to_drive
                    threading.Thread(target=backup_todos_to_drive, daemon=True).start()
                    reply_msg = f"🗑️ 已成功取消待辦事項，並保留歷史紀錄：\n• 「{new_title}」"
        elif any(kw in user_text for kw in ["複評提醒", "到期提醒", "複評到期", "檢查複評", "複評期限"]):
            due_list = database.get_due_reevaluations()
            if not due_list:
                reply_msg = "✅ 太棒了！目前尚無 30 天內即將到期或逾期的長照 2.0 複評個案。"
            else:
                msg_lines = ["⏰ 【長照 2.0 複評與家訪提醒清單】", ""]
                for item in due_list:
                    v_month = database.format_roc_month(item.get("last_visit_date"))
                    d_month = database.format_roc_month(item.get("due_date"))
                    if item["is_overdue"]:
                        msg_lines.append(f"🚨 逾期警告：個案「{item['name']}」")
                        msg_lines.append(f"   • 上次訪視：{v_month} ➔ 應訪月份：{d_month} (已逾期)")
                    else:
                        msg_lines.append(f"⏳ 倒數提醒：個案「{item['name']}」")
                        msg_lines.append(f"   • 上次訪視：{v_month} ➔ 應訪月份：{d_month}")
                    msg_lines.append("")
                msg_lines.append("💡 請儘速與個案家屬聯繫約訪時間！")
                reply_msg = "\n".join(msg_lines)
        elif any(kw in user_text for kw in ["本月家訪", "本月名單", "本月家訪名單", "這個月家訪", "本月複評"]):
            local_now = datetime.utcnow() + timedelta(hours=8)
            roc_year = local_now.year - 1911
            month_cases = database.get_current_month_due_cases(local_now.year, local_now.month)
            if not month_cases:
                reply_msg = f"✅ 太棒了！{roc_year} 年 {local_now.month} 月目前尚無需家訪的個案。"
            else:
                msg_lines = [f"📅 【{roc_year} 年 {local_now.month} 月份家訪名單】", ""]
                for idx, c in enumerate(month_cases, 1):
                    v_month = database.format_roc_month(c.get("last_visit_date"))
                    d_month = database.format_roc_month(c.get("due_date"))
                    msg_lines.append(f"{idx}. 個案「{c['name']}」")
                    msg_lines.append(f"   • 上次訪視：{v_month} ➔ 本月家訪：{d_month}")
                    if c.get("address"):
                        msg_lines.append(f"   • 地址：{c['address']}")
                    msg_lines.append("")
                msg_lines.append("💡 請儘速提早安排家訪約訪行程！")
                reply_msg = "\n".join(msg_lines)
        elif any(user_text.startswith(kw) or user_text.lower().startswith(kw) for kw in ["路線規劃", "家訪路線", "導航規劃", "家訪導航", "規劃路線"]):
            import re
            raw_input = re.sub(r"^(路線規劃|家訪路線|導航規劃|家訪導航|規劃路線)[:：\s]*", "", user_text).strip()
            case_names = [c.strip() for c in re.split(r"[,，\s]+", raw_input) if c.strip()]
            from core.route_helper import generate_route_plan
            reply_msg = generate_route_plan(case_names)
        else:
            if not gemini_api_key:
                reply_msg = "系統錯誤：未設定 GEMINI_API_KEY，請在網頁設定面板中貼上您的金鑰。"
            else:
                # Check for batch/direct calendar sync intent first
                calendar_kws = [
                    "建立行事曆", "新增行事曆", "增加行事曆", "加入行事曆", "加行事曆", 
                    "建立日程", "排入行事曆", "同步行事曆", "排行程", "同步到行事曆", 
                    "建立行程", "新增行程", "加入行程", "排程", "加行程", "增加行程", 
                    "排入行程", "排行程", "加入日曆", "同步日曆", "建立日曆", "新增日曆", 
                    "排日曆", "排入日曆", "同步到日曆", "值班"
                ]
                is_calendar_cmd = any(kw in user_text for kw in calendar_kws)
                batch_intent = None
                if is_calendar_cmd:
                    logger.info("Intercepted potential batch calendar request, parsing...")
                    batch_intent = parse_batch_calendar_intent(user_text, gemini_api_key)
                    
                if batch_intent and batch_intent.get("is_batch_calendar") and batch_intent.get("events"):
                    events = batch_intent["events"]
                    is_explicit_sync = any(kw in user_text for kw in ["建立行事曆", "新增行事曆", "加入行事曆", "同步行事曆", "新增行程", "建立行程"])
                    if len(events) > 1 or (len(events) == 1 and (events[0].get("plan_type") == "Private" or is_explicit_sync)):
                        logger.info(f"Routing to batch calendar confirmation flow: {events}")
                        state["pending_batch_events"] = events
                        state["pending_batch_confirm"] = True
                        from core.chatbot import save_session as _save
                        _save(user_id, state)
                        
                        msg_lines = ["📅 偵測到您要同步行程至 Google 行事曆：", ""]
                        for idx, ev in enumerate(events, 1):
                            type_name = "私人行程" if ev.get("plan_type") == "Private" else f"個案訪視 ({ev.get('plan_type')})"
                            time_range = f"{ev.get('start_time')}~{ev.get('end_time')}" if ev.get('end_time') else ev.get('start_time')
                            msg_lines.append(f"{idx}. {ev.get('date')} {time_range} - {ev.get('title')} ({type_name})")
                        msg_lines.append("")
                        msg_lines.append("👉 請回覆「是」確認加入行事曆，或「否」取消。")
                        reply_msg = "\n".join(msg_lines)
                        
                        with ApiClient(configuration) as api_client:
                            line_bot_api = MessagingApi(api_client)
                            line_bot_api.reply_message(
                                ReplyMessageRequest(
                                    reply_token=event.reply_token,
                                    messages=[TextMessage(text=reply_msg)]
                                )
                            )
                        return

                # 0. Check if user is trying to modify an existing calendar event directly
                is_modify_cmd = any(kw in user_text for kw in ["修改", "變更", "調整", "改時間", "改日期", "改日程", "改行程", "修改行程", "變更行程", "修改日曆", "變更日曆", "修改行事曆", "變更行事曆"])
                intent = None
                if is_modify_cmd:
                    logger.info("Intercepted potential calendar modification text, parsing with Gemini...")
                    intent = parse_calendar_modify_intent(user_text, gemini_api_key)
                
                if intent and intent.get("is_calendar_modify"):
                    logger.info(f"Executing calendar modify: {intent}")
                    reply_msg = execute_calendar_modify(intent, user_id)
                else:
                    # 1. Let Gemini process the message to parse details (e.g. update state with date/time/name)
                    reply_msg = process_chat(user_id, user_text, gemini_api_key)
                    
                    # 2. Check if the message contains a calendar keyword. If yes, auto-trigger calendar flow!
                    calendar_kws = [
                        "建立行事曆", "新增行事曆", "增加行事曆", "加入行事曆", "加行事曆", 
                        "建立日程", "排入行事曆", "同步行事曆", "排行程", "同步到行事曆", 
                        "建立行程", "新增行程", "加入行程", "排程", "加行程", "增加行程", 
                        "排入行程", "排行程", "加入日曆", "同步日曆", "建立日曆", "新增日曆", 
                        "排日曆", "排入日曆", "同步到日曆"
                    ]
                    if any(kw in user_text for kw in calendar_kws):
                        calendar_flow_res = run_calendar_sync_flow()
                        if calendar_flow_res == "__HANDLED__":
                            return
                        reply_msg = calendar_flow_res
                
        # Send reply message chunked if > 5000 chars
        try:
            messages_to_send = []
            if len(reply_msg) > 5000:
                for i in range(0, len(reply_msg), 4500):
                    messages_to_send.append(TextMessage(text=reply_msg[i:i+4500]))
            else:
                messages_to_send.append(TextMessage(text=reply_msg))
                
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=messages_to_send[:5]
                    )
                )
        except Exception as se:
            logger.error(f"Error sending Line message: {se}")

    @handler.add(MessageEvent, message=LocationMessageContent)
    def handle_location(event):
        user_id = event.source.user_id
        
        # Check authorization
        if authorized_user_id and user_id != authorized_user_id:
            logger.warning(f"Line location message from unauthorized user ID: {user_id}")
            with ApiClient(configuration) as api_client:
                line_bot_api = MessagingApi(api_client)
                line_bot_api.reply_message(
                    ReplyMessageRequest(
                        reply_token=event.reply_token,
                        messages=[TextMessage(text="⚠️ 系統錯誤：此帳號未獲得授權，無法使用本長照 AI 助理。")]
                    )
                )
            return
            
        lat = event.message.latitude
        lon = event.message.longitude
        address = event.message.address
        
        # Look for the next upcoming event on Google Calendar today
        from core.calendar_helper import get_oauth_service, get_calendar_service_from_env, get_travel_time_coords
        oauth_calendar_id = database.get_setting("google_calendar_id", "primary")
        service = get_oauth_service(oauth_calendar_id)
        if not service:
            service, calendar_id = get_calendar_service_from_env()
        else:
            calendar_id = oauth_calendar_id
            
        reply_text = ""
        if service:
            try:
                today_str = datetime.today().date().isoformat()
                time_min = datetime.utcnow().isoformat() + "Z"
                time_max = f"{today_str}T23:59:59Z"
                
                events_result = service.events().list(
                    calendarId=calendar_id,
                    timeMin=time_min,
                    timeMax=time_max,
                    singleEvents=True,
                    orderBy='startTime',
                    maxResults=5
                ).execute()
                events = events_result.get('items', [])
                
                next_event = None
                for ev in events:
                    ev_start = ev.get("start", {}).get("dateTime")
                    if ev_start and ev.get("location"):
                        next_event = ev
                        break
                        
                if next_event:
                    case_address = next_event.get("location")
                    summary = next_event.get("summary", "")
                    case_name = summary
                    if summary:
                        parts = summary.strip().split()
                        if len(parts) >= 2 and not summary.startswith("📋"):
                            case_name = parts[0]
                        elif "家訪：" in summary:
                            case_name = summary.split("家訪：")[1].split(" ")[0].split("(")[0]
                        elif "家訪:" in summary:
                            case_name = summary.split("家訪:")[1].split(" ")[0].split("(")[0]
                        
                    # Calculate route
                    travel_res = get_travel_time_coords(lat, lon, case_address)
                    if travel_res:
                        min_val = travel_res["minutes"]
                        km_val = travel_res["distance"]
                        reply_text = (
                            f"📍 收到您的目前定位！\n\n"
                            f"🚗 距離下一個預約個案「{case_name}」的住家（{case_address}）：\n"
                            f"👉 開車車程約 {min_val} 分鐘 (距離 {km_val} 公里)"
                        )
                    else:
                        reply_text = (
                            f"📍 收到您的目前定位：{address}\n"
                            f"🏠 下一個個案為「{case_name}」，住家：{case_address}\n"
                            f"（暫時無法估算車程距離，請確認地圖服務是否正常）"
                        )
            except Exception as se:
                logger.error(f"Error checking next calendar event for location reply: {se}")
                
        # Fallback to current session case if no calendar event or calendar error
        if not reply_text:
            state = load_session(user_id)
            case_name = state.get("name", "未提供資料")
            case_address = state.get("address", "")
            if case_name != "未提供資料" and case_address:
                travel_res = get_travel_time_coords(lat, lon, case_address)
                if travel_res:
                    min_val = travel_res["minutes"]
                    km_val = travel_res["distance"]
                    reply_text = (
                        f"📍 收到您的目前定位！\n\n"
                        f"🚗 距離當前對話個案「{case_name}」的住家（{case_address}）：\n"
                        f"👉 開車車程約 {min_val} 分鐘 (距離 {km_val} 公里)"
                    )
                    
        if not reply_text:
            reply_text = f"📍 收到您的目前定位：\n{address}\n\n（今日接下來無安排日曆行程，且目前無記錄中的個案地址，無法進行導航估計）"
            
        with ApiClient(configuration) as api_client:
            line_bot_api = MessagingApi(api_client)
            line_bot_api.reply_message(
                ReplyMessageRequest(
                    reply_token=event.reply_token,
                    messages=[TextMessage(text=reply_text)]
                )
            )

    try:
        handler.handle(body_str, signature)
    except InvalidSignatureError:
        logger.warning("Invalid Line webhook signature.")
        raise HTTPException(status_code=400, detail="Invalid signature")
    except Exception as e:
        import traceback
        err_str = f"Webhook Error: {e}\n{traceback.format_exc()}"
        logger.error(err_str)
        LAST_ERRORS.append(err_str)
        return {"status": "error", "details": str(e)}

@app.get("/debug-session")
def debug_session():
    import os
    from core.chatbot import load_session
    user_id = database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID")
    state = load_session(user_id) if user_id else {}
    
    # Read main.py lines 1540 to 1570
    main_lines = []
    try:
        with open("main.py", "r", encoding="utf-8") as f:
            all_lines = f.readlines()
            main_lines = all_lines[1535:1565]  # 0-indexed, corresponding to lines 1536-1566
    except Exception as e:
        main_lines = [f"Error reading main.py: {e}"]
        
    from core.chatbot import SESSION_DIR
    local_files = []
    if os.path.exists(SESSION_DIR):
        local_files = os.listdir(SESSION_DIR)
        
    google_client_id = database.get_setting("google_client_id")
    google_refresh_token = database.get_setting("google_refresh_token")
    google_calendar_id = database.get_setting("google_calendar_id")
    google_settings_status = {
        "client_id_len": len(google_client_id) if google_client_id else 0,
        "client_id_start": google_client_id[:10] if google_client_id else "",
        "refresh_token_len": len(google_refresh_token) if google_refresh_token else 0,
        "calendar_id": google_calendar_id
    }
    
    return {
        "user_id": user_id,
        "last_errors": LAST_ERRORS,
        "local_files": local_files,
        "main_lines": main_lines,
        "state": state,
        "google_settings_status": google_settings_status
    }

@app.get("/debug-drive")
def debug_drive():
    import os
    from core.chatbot import load_session
    from core.drive_helper import upload_plan_to_drive
    user_id = database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID")
    if not user_id:
        return {"success": False, "error": "LINE_AUTHORIZED_USER_ID not configured"}
        
    state = load_session(user_id)
    if not state or state.get("name") == "未提供資料":
        return {"success": False, "error": "No valid state found for authorized user"}
        
    # Generate a simple plan preview
    try:
        from core.engine import generate_plan
        result = generate_plan(state)
        plan_preview = result.get("planText", "測試內容")
    except Exception as e:
        return {"success": False, "error": f"generate_plan failed: {e}"}
        
    drive_res = upload_plan_to_drive(state, plan_preview)
    return {
        "user_id": user_id,
        "folder_id": database.get_setting("google_drive_folder_id"),
        "sa_env_exists": "GOOGLE_SERVICE_ACCOUNT_JSON" in os.environ,
        "sa_db_exists": bool(database.get_setting("google_service_account_json")),
        "upload_result": drive_res
    }

# --- CHAT & CASE SOFTWARE API ENDPOINTS ---

class ChatRequest(BaseModel):
    message: str
    user_id: Optional[str] = None

class CaseLoadRequest(BaseModel):
    name: str
    user_id: Optional[str] = None

@app.post("/api/chat")
def api_chat(req: ChatRequest):
    user_id = req.user_id or database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID") or "default_user"
    gemini_api_key = database.get_setting("gemini_api_key") or os.environ.get("GEMINI_API_KEY")
    if not gemini_api_key or not gemini_api_key.strip():
        return {
            "reply_text": "💡 系統提示：尚未設定 Gemini API 金鑰。請點擊畫面右上角「⚙️ 系統設定」，在「Gemini API Key」欄位中貼上您的金鑰（以 AIzaSy... 開頭）並點擊儲存，即可開啟 AI 長照對話！",
            "state": load_session(user_id)
        }
    
    user_text = req.message.strip()
    if not user_text:
        return {"reply_text": "請輸入對話內容。", "state": load_session(user_id)}
        
    # Intercept reset/clear keywords
    reset_kws = ["重新開始", "reset", "清空", "清除", "重新開始擬定", "重置"]
    if user_text in reset_kws or any(user_text == f"【{kw}】" for kw in reset_kws):
        from core.chatbot import clear_session
        clear_session(user_id)
        empty_state = load_session(user_id)
        return {
            "reply_text": "🧹 已成功清空目前個案紀錄與對話歷史！請直接輸入下一個個案的訪視資料或語音內容。",
            "state": empty_state,
            "user_id": user_id
        }

    # Intercept plan generation keywords in Web / Desktop App chat
    plan_kws = ["完成", "出計畫書", "產出計畫", "產生計畫", "產生計畫書", "產出照顧計畫書", "出照顧計畫書", "產出計畫書"]
    if user_text in plan_kws or any(user_text == f"【{kw}】" for kw in plan_kws):
        state = load_session(user_id)
        if state and state.get("name") != "未提供資料":
            try:
                from core.engine import generate_plan
                result = generate_plan(state)
                fee_preview = result.get('feeStr', '')
                plan_preview = result.get('planText', '')
                download_url = f"/download/{user_id}"
                
                drive_msg = ""
                try:
                    from core.drive_helper import upload_plan_to_drive
                    drive_res = upload_plan_to_drive(state, plan_preview)
                    if isinstance(drive_res, dict) and drive_res.get("success"):
                        drive_url = drive_res.get("link")
                        drive_msg = f"\n\n☁️ 已自動存檔至您的 Google 雲端硬碟！\n點此開啟/線上修改內容：\n{drive_url}"
                    else:
                        err_detail = drive_res.get('error') if isinstance(drive_res, dict) else (str(drive_res) if drive_res else "無法取得雲端存檔狀態")
                        drive_msg = f"\n\n⚠️ 雲端存檔提示：{err_detail}"
                except Exception as de:
                    logger.error(f"Error uploading plan to Google Drive: {de}")
                    drive_msg = ""
                    
                plan_intro = plan_preview[:800] + "\n...（完整內容請下載 Word 檔）" if len(plan_preview) > 800 else plan_preview
                reply_msg = (
                    f"{fee_preview}\n\n"
                    "====================\n"
                    f"📄 計畫書預覽（前段）：\n{plan_intro}\n"
                    "====================\n"
                    f"⬇️ 點此下載完整 Word 檔：\n{download_url}"
                    f"{drive_msg}"
                )
                return {
                    "reply_text": reply_msg,
                    "state": state,
                    "user_id": user_id
                }
            except Exception as pe:
                logger.error(f"Error generating plan in api_chat: {pe}")

    # Intercept calendar sync & confirmation keywords
    cal_kws = ["建立行事曆", "同步行事曆", "排入行事曆", "新增行事曆", "同步日曆", "排入日曆", "建立行程", "排行程", "新增行程"]
    confirm_kws = ["確認建立", "【確認建立】", "確認", "確定", "好", "可以", "寫入日曆"]
    
    state = load_session(user_id)
    is_confirm = user_text in confirm_kws or any(user_text == f"【{kw}】" for kw in confirm_kws)
    is_cal_req = user_text in cal_kws or any(user_text == f"【{kw}】" for kw in cal_kws)
    
    if is_confirm and state and state.get("pending_calendar_confirm"):
        try:
            from core.calendar_helper import sync_to_calendar
            sync_res = sync_to_calendar(state)
            state["pending_calendar_confirm"] = False
            from core.chatbot import save_session
            save_session(user_id, state)
            if sync_res and sync_res.get("success"):
                event_link = sync_res.get("link", "")
                link_msg = f"\n👉 點此開啟 Google 日曆行程：\n{event_link}" if event_link else ""
                reply_msg = f"✨ 已成功為您正式建立行程！\n📌 行程名稱：【{state.get('name')}】\n📅 時間：{state.get('visitDate')} {state.get('visitTime', '09:00')}\n已成功同步至 Google 日曆與本機！{link_msg}"
            else:
                err_detail = sync_res.get("error", "請檢查日曆授權") if sync_res else "請檢查授權"
                reply_msg = f"⚠️ 行事曆建立提示：{err_detail}"
            return {
                "reply_text": reply_msg,
                "state": state,
                "user_id": user_id
            }
        except Exception as ce:
            logger.error(f"Error syncing calendar from api_chat: {ce}")

    if is_cal_req:
        if state and state.get("name") and state.get("name") != "未提供資料":
            state["pending_calendar_confirm"] = True
            from core.chatbot import save_session
            save_session(user_id, state)
            reply_msg = (
                f"📋 【行事曆建立前確認】\n"
                f"即將為您建立以下行程至 Google 日曆與本機日曆：\n"
                f"• 📌 行程名稱：【{state.get('name')}】\n"
                f"• 📅 訪視日期：{state.get('visitDate', '未指定')}\n"
                f"• ⏰ 訪視時間：{state.get('visitTime', '09:00')}\n\n"
                f"👉 請核對上述資訊，若確認無誤，請回覆「【確認建立】」或「確認」即可正式寫入日曆！\n"
                f"（若資訊有誤或需要修改時間，請直接告訴我，例如：「改到明天下午3點」）"
            )
            return {
                "reply_text": reply_msg,
                "state": state,
                "user_id": user_id
            }

    # Intercept delta analysis / history comparison keywords
    delta_kws = ["前後次對比摘要", "歷史對比", "比對上次", "差異分析", "紀錄對比", "歷史紀錄比對", "歷史差異", "前後次對比"]
    if user_text in delta_kws or any(user_text == f"【{kw}】" for kw in delta_kws):
        state = load_session(user_id)
        case_name = state.get("name", "未提供資料")
        if state and case_name != "未提供資料":
            try:
                from core.drive_helper import get_latest_case_plan_from_drive, analyze_case_delta_with_ai
                prev_plan_text = get_latest_case_plan_from_drive(case_name)
                delta_info = analyze_case_delta_with_ai(prev_plan_text, state)
                delta_analysis = delta_info.get("delta_analysis", "無前次對比紀錄。")
                last_problems = delta_info.get("last_problems", "前次無特殊問題點。")
                
                reply_msg = (
                    f"🔍 **個案【{case_name}】前後次家訪紀錄 AI 差異比對**\n\n"
                    f"====================\n"
                    f"📋 **前次紀錄摘要/問題點**：\n{last_problems}\n\n"
                    f"💡 **本次與前次核心差異與重點關注**：\n{delta_analysis}\n"
                    f"===================="
                )
                return {
                    "reply_text": reply_msg,
                    "state": state,
                    "user_id": user_id
                }
            except Exception as de_err:
                logger.error(f"Error in delta comparison handler: {de_err}")
                return {
                    "reply_text": f"⚠️ 比對歷史紀錄時發生錯誤：{de_err}",
                    "state": state,
                    "user_id": user_id
                }
        
    # Fast-Path Calendar Pre-Check for Chat (0 Token, 1ms response)
    # Skip Fast-Path if the input is a long care plan assessment note/document to allow care plan generation
    is_care_plan_doc = len(user_text) > 80 or any(kw in user_text for kw in [
        "個案狀況摘要", "照護計畫", "家庭資源", "問題清單", "評估日", "CMS等級", 
        "產出計畫", "照護計畫家訪", "家庭照顧者", "社會資源", "特別留意之處", "一、", "二、", "三、", "四、"
    ])
    if not is_care_plan_doc:
        try:
            from core.parser import parse_calendar_event_input
            from core.chatbot import save_session
            cal_fast_res = parse_calendar_event_input(user_text)
            if isinstance(cal_fast_res, dict) and not cal_fast_res.get("needs_confirmation", True):
                events = cal_fast_res.get("events", [])
                if events:
                    ev0 = events[0]
                    state = load_session(user_id)
                    summary_name = ev0.get("summary", "行程")
                    start_dt = ev0.get("start_time", "")
                    plan_type = ev0.get("plan_type", "AA01")
                    
                    if summary_name and summary_name != "行程":
                        m_name = re.search(r'個案(?:姓名)?[：:]\s*([^\s\n\r,，\(（]+)', user_text)
                        if m_name:
                            state["name"] = m_name.group(1).strip()
                        elif len(summary_name) > 15:
                            state["name"] = summary_name.split(" ")[0][:10].strip()
                        else:
                            state["name"] = summary_name
                    if start_dt and "T" in start_dt:
                        date_part, time_part = start_dt.split("T")
                        state["visitDate"] = date_part
                        state["visitTime"] = time_part[:5]
                    state["planType"] = plan_type
                    save_session(user_id, state)
                    
                    type_map = {"ReEval": "複評", "AA01": "AA01", "ChuZhun": "出準", "NewCase": "新案", "Private": "私人行程"}
                    type_str = type_map.get(plan_type, plan_type)
                    date_display = state.get("visitDate", "")
                    time_display = state.get("visitTime", "09:00")
                    
                    reply_msg = (
                        f"⚡ 【Fast-Path 秒速解析成功】\n"
                        f"已為您準備以下行程資料：\n"
                        f"• 📌 對象/標題：【{state.get('name')}】\n"
                        f"• 📅 訪視日期：{date_display}\n"
                        f"• ⏰ 訪視時間：{time_display}\n"
                        f"• 📋 家訪類型：{type_str}\n\n"
                        f"👉 請回覆「建立行事曆」或點擊上方「📅 排入行事曆」即可寫入 Google 日曆！"
                    )
                    return {
                        "reply_text": reply_msg,
                        "state": state,
                        "user_id": user_id
                    }
        except Exception as fpe:
            logger.error(f"Error in fast path chat check: {fpe}")

    try:
        reply_msg = process_chat(user_id, user_text, gemini_api_key)
        updated_state = load_session(user_id)
        return {
            "reply_text": reply_msg,
            "state": updated_state,
            "user_id": user_id
        }
    except Exception as e:
        logger.error(f"Error in /api/chat: {e}")
        err_str = str(e)
        if "API_KEY_INVALID" in err_str or "API key not valid" in err_str:
            reply_msg = "⚠️ 系統提示：您設定的 Gemini API 金鑰無效（正確的金鑰通常為 AIzaSy... 開頭）。\n👉 請前往 Google AI Studio (https://aistudio.google.com) 免費申請金鑰，並點擊右上角「⚙️ 系統設定」重新貼上即可！"
        else:
            reply_msg = f"對話處理發生錯誤：{err_str}"
            
        return {
            "reply_text": reply_msg,
            "state": load_session(user_id),
            "error": err_str
        }

@app.get("/api/chat/session")
def get_chat_session(user_id: Optional[str] = None):
    uid = user_id or database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID") or "default_user"
    state = load_session(uid)
    rules = load_rules(uid)
    return {"user_id": uid, "state": state, "rules": rules}

class StateSyncRequest(BaseModel):
    state: dict
    user_id: Optional[str] = None

@app.post("/api/chat/state")
def sync_chat_state(req: StateSyncRequest):
    from core.chatbot import save_session
    uid = req.user_id or database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID") or "default_user"
    save_session(uid, req.state)
    return {"success": True, "state": req.state}

@app.post("/api/chat/reset")
def reset_chat_session(user_id: Optional[str] = None):
    uid = user_id or database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID") or "default_user"
    clear_session(uid)
    return {"success": True, "user_id": uid, "state": load_session(uid)}

@app.get("/api/cases")
def list_available_cases():
    from core.chatbot import SESSION_DIR, mongo_db
    import os
    os.makedirs(SESSION_DIR, exist_ok=True)
    cases = set()
    
    from core.drive_helper import is_valid_real_case_name
    
    # Read local json cases
    for f in os.listdir(SESSION_DIR):
        if f.endswith(".json"):
            name = f[:-5]
            if is_valid_real_case_name(name):
                try:
                    with open(os.path.join(SESSION_DIR, f), "r", encoding="utf-8") as f_h:
                        s_data = json.load(f_h)
                        if s_data.get("planType") == "Private":
                            continue
                except Exception:
                    pass
                cases.add(name)
                 
    # Read MongoDB cases if available
    if mongo_db is not None:
        try:
            docs = mongo_db.get_collection("sessions").find({"user_id": {"$regex": "^case_"}})
            for doc in docs:
                name = doc["user_id"].replace("case_", "")
                if is_valid_real_case_name(name):
                    cases.add(name)
        except Exception as e:
            logger.error(f"Error querying cases from MongoDB in /api/cases: {e}")
            
    # Also include SQLite cases
    try:
        conn = database.get_db_connection()
        rows = conn.execute("SELECT name FROM cases").fetchall()
        conn.close()
        for r in rows:
            if r["name"] and is_valid_real_case_name(r["name"]):
                cases.add(r["name"])
    except Exception as sq_err:
        logger.error(f"Error querying cases from SQLite in /api/cases: {sq_err}")
        
    # Also include Google Drive cases from user's shared folder
    try:
        from core.drive_helper import list_drive_case_names
        drive_cases = list_drive_case_names()
        for dc in drive_cases:
            if is_valid_real_case_name(dc):
                cases.add(dc)
    except Exception as drv_err:
        logger.error(f"Error querying cases from Google Drive in /api/cases: {drv_err}")
        
    return {"cases": sorted(list(cases))}

@app.post("/api/cases/load")
def load_case_by_name(req: CaseLoadRequest):
    from core.chatbot import load_session_by_name, save_session
    uid = req.user_id or database.get_setting("line_authorized_user_id") or os.environ.get("LINE_AUTHORIZED_USER_ID") or "default_user"
    loaded_state = load_session_by_name(req.name)
    if loaded_state:
        save_session(uid, loaded_state)
        return {"success": True, "name": req.name, "state": loaded_state}
    else:
        return {"success": False, "error": f"找不到個案「{req.name}」的資料。"}

@app.post("/api/cases/clear-all")
def clear_all_test_cases():
    """
    Clears all local test case records from SQLite database and sessions directory.
    """
    from core.chatbot import SESSION_DIR
    cleared_count = 0
    try:
        conn = database.get_db_connection()
        conn.execute("DELETE FROM cases;")
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Error clearing cases table: {e}")
        
    if os.path.exists(SESSION_DIR):
        for f in os.listdir(SESSION_DIR):
            if f.endswith(".json") and f != "default_user.json":
                try:
                    os.remove(os.path.join(SESSION_DIR, f))
                    cleared_count += 1
                except Exception:
                    pass
                    
    return {"success": True, "message": f"已成功清除 {cleared_count} 個測試個案資料。"}

# --- AUTO-UPDATER ENDPOINTS ---

@app.get("/api/system/version")
def get_system_version():
    vfile = os.path.join(PROJECT_ROOT, "version.json")
    if os.path.exists(vfile):
        try:
            with open(vfile, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"version": "1.0.0", "release_date": "2026-08-14", "changelog": "初始化版本"}

@app.get("/api/system/check-update")
def check_system_update():
    vfile = os.path.join(PROJECT_ROOT, "version.json")
    current_ver = "1.0.0"
    if os.path.exists(vfile):
        try:
            with open(vfile, "r", encoding="utf-8") as f:
                current_ver = json.load(f).get("version", "1.0.0")
        except Exception:
            pass
            
    remote_url = database.get_setting("update_manifest_url") or "https://raw.githubusercontent.com/yuweitang1219/CMS/main/version.json"
    try:
        res = requests.get(remote_url, timeout=3)
        if res.status_code == 200:
            remote_data = res.json()
            remote_ver = remote_data.get("version", "1.0.0")
            has_update = (remote_ver != current_ver)
            return {
                "has_update": has_update,
                "current_version": current_ver,
                "latest_version": remote_ver,
                "release_date": remote_data.get("release_date", ""),
                "changelog": remote_data.get("changelog", ""),
                "download_url": remote_data.get("download_url", "")
            }
    except Exception as e:
        logger.info(f"Update check info: {e}")

    return {
        "has_update": False,
        "current_version": current_ver,
        "latest_version": current_ver,
        "changelog": "您目前使用的是最新版本！"
    }

class ApplyUpdateRequest(BaseModel):
    download_url: Optional[str] = None

@app.post("/api/system/apply-update")
def apply_system_update(req: ApplyUpdateRequest):
    url = req.download_url
    if not url:
        return {"success": False, "error": "未提供更新檔案下載網址。"}
        
    try:
        import zipfile
        import io
        r = requests.get(url, timeout=30)
        if r.status_code == 200:
            z = zipfile.ZipFile(io.BytesIO(r.content))
            protected = ["dashboard.db", "case_management.db", ".env", "data/", "sessions/"]
            for file_info in z.infolist():
                if any(p in file_info.filename for p in protected):
                    continue
                z.extract(file_info, PROJECT_ROOT)
            return {"success": True, "message": "系統更新成功！軟體已升級至最新版本。"}
        else:
            return {"success": False, "error": f"下載更新檔失敗 (HTTP {r.status_code})"}
    except Exception as e:
        return {"success": False, "error": f"更新失敗: {str(e)}"}

@app.get("/manifest.json")
def get_manifest():
    return FileResponse("static/manifest.json", media_type="application/json")

# --- STATIC FILE ROUTING ---

@app.get("/")
def get_index(request: Request):
    ua = request.headers.get("user-agent", "").lower()
    if "ipad" in ua or "tablet" in ua or ("android" in ua and "mobile" not in ua):
        return FileResponse("static/tablet.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
    return FileResponse("static/index.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.get("/tablet")
@app.get("/calendar")
@app.get("/dashboard")
def get_tablet():
    return FileResponse("static/tablet.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.get("/workstation")
def get_workstation():
    return FileResponse("static/index.html", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.get("/styles.css")
def get_css():
    return FileResponse("static/styles.css", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

@app.get("/app.js")
def get_js():
    return FileResponse("static/app.js", headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

# Mount any other static files at /static
app.mount("/static", StaticFiles(directory="static"), name="static")
