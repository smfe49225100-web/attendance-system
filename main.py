import logging
import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from datetime import datetime
import gspread
from google.oauth2.service_account import Credentials
import pytz
import json
import os

app = FastAPI(title="LLM 工具專用 - 差勤系統 API 集")

# ----------------- 1. 初始化 Google Sheets 連線 -----------------
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

try:
    # 優先嘗試從 Zeabur 環境變數讀取憑證
    creds_json_str = os.getenv("GOOGLE_CREDS_JSON")
    
    if creds_json_str:
        # 如果有環境變數，將 JSON 字串解析為字典載入
        creds_dict = json.loads(creds_json_str)
        creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
        print("ℹ️ 成功透過環境變數 GOOGLE_CREDENTIALS 初始化 Google Sheets")
    else:
        # 如果沒有環境變數，回退到原本的讀取本地檔案模式
        creds = Credentials.from_service_account_file("creds.json", scopes=SCOPES)
        print("ℹ️ 成功透過本地 creds.json 檔案初始化 Google Sheets")
        
    gc = gspread.authorize(creds)
    
    SHEET_NAME = "差勤紀錄表" 
    workbook = gc.open(SHEET_NAME)
    member_sheet = workbook.worksheet("員工名單")
    log_sheet = workbook.worksheet("差勤紀錄")
    print("✅ Google Sheets 所有的工作表皆成功載入！")
    
except Exception as e:
    print(f"❌ Google Sheets 初始化失敗: {e}")
    member_sheet, log_sheet = None, None


# ----------------- 🎯 輔助函式：用 LINEID 找員工 -----------------
def find_member_by_line_id(line_id: str):
    all_members = member_sheet.get_all_records()
    for member in all_members:
        if str(member.get("LINEID")).strip() == line_id.strip():
            return member
    return None


# ----------------- 2. 定義各 API 的資料格式 (Pydantic) -----------------
class BindRequest(BaseModel):
    userId: str       # LINE 用戶唯一識別碼
    employeeName: str # 員工輸入的真實姓名

class PunchRequest(BaseModel):
    userId: str       # LINE 用戶唯一識別碼
    actionType: str   # 傳入 "上班" 或 "下班"

#class LeaveRequest(BaseModel):
#    userId: str       # LINE 用戶唯一識別碼
#    reason: str = ""  # 請假原因/備註

class LeaveRequest(BaseModel):
    userId: str      # LINE 用戶唯一識別碼
    reason: str = "" # 請假原因/備註   
    targetDate: str | None = None    

class QueryRequest(BaseModel):
    userId: str       # LINE 用戶唯一識別碼


# ----------------- 3. 核心 API 路由 -----------------

# 🛠️ API 1：LINEID 綁定用 API
@app.post("/api/member/bind")
def bind_line_id(request: BindRequest):
    try:
        all_member_values = member_sheet.get_all_values()
        name_found_index = None
        
        # 搜尋名字 (B欄，索引 1)
        for i in range(1, len(all_member_values)):
            if all_member_values[i][1].strip() == request.employeeName.strip():
                # 檢查是否被綁定過
                if all_member_values[i][2].strip() != "":
                    raise HTTPException(status_code=400, detail="此員工姓名已被其他 LINE 帳號綁定。")
                name_found_index = i + 1
                break
                
        if not name_found_index:
            raise HTTPException(status_code=404, detail=f"在員工名單中找不到姓名：【{request.employeeName}】")
            
        # 寫入 LINEID (C欄)
        member_sheet.update_cell(name_found_index, 3, request.userId)
        return {"status": "success", "message": f"員工【{request.employeeName}】LINE 帳號綁定成功！"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# 🛠️ API 2：上下班打卡紀錄的 API
@app.post("/api/attendance/punch")
def punch_clock(request: PunchRequest):

    member = find_member_by_line_id(request.userId)

    if not member:
        raise HTTPException(
            status_code=403,
            detail="此 LINE 帳號尚未綁定，請先呼叫綁定 API。"
        )

    tw = pytz.timezone("Asia/Taipei")
    now = datetime.now(tw)

    current_date = now.strftime("%Y-%m-%d")
    current_time = now.strftime("%H:%M:%S")

    # 取得今天此員工所有打卡紀錄
    all_logs = log_sheet.get_all_records()

    today_logs = [
        str(log.get("差勤狀態"))
        for log in all_logs
        if (
            str(log.get("日期")) == current_date
            and str(log.get("員工編號")) == str(member.get("員工編號"))
        )
    ]

    # 下班前必須先上班
    if request.actionType == "下班" and "上班" not in today_logs:
        raise HTTPException(
            status_code=400,
            detail="今天尚未完成上班打卡，無法進行下班打卡。"
        )

    # 已下班後不可再上班
    if request.actionType == "上班" and "下班" in today_logs:
        raise HTTPException(
            status_code=400,
            detail="今天已經完成下班打卡，不能再次上班。"
        )

    # 同一天不能重複打相同卡別
    if request.actionType in today_logs:
        raise HTTPException(
            status_code=400,
            detail=f"今天已經完成【{request.actionType}】打卡，無法重複打卡。"
        )

    # 寫入紀錄
    try:
        new_row = [
            current_date,
            current_time,
            member.get("員工編號"),
            member.get("姓名"),
            request.actionType,
            ""
        ]

        log_sheet.append_row(new_row)

    except Exception as e:
        logging.error(f"Error writing to Google Sheets: {e}")

        raise HTTPException(
            status_code=500,
            detail="無法寫入差勤紀錄表，請稍後再試。"
        )

    return {
        "status": "success",
        "message": f"【{member.get('姓名')}】{request.actionType}打卡成功！",
        "time": current_time
    }

# 🛠️ API 3：請假紀錄的 API
# ======================
# 請假批次 API
# ======================

from pydantic import BaseModel, Field
from typing import List
import time

class LeaveBatchRequest(BaseModel):
    userId: str
    reason: str
    dates: List[str] = Field(..., description="請假日期列表，格式 YYYY-MM-DD")


@app.post("/api/attendance/leave/batch")
def record_leave_batch(request: LeaveBatchRequest):

    # ======================
    # 1. 找員工
    # ======================
    member = find_member_by_line_id(request.userId)
    if not member:
        raise HTTPException(status_code=403, detail="此 LINE 帳號尚未綁定。")

    # ======================
    # 2. 基本檢查
    # ======================
    tw = pytz.timezone("Asia/Taipei")
    now = datetime.now(tw)

    if not request.dates:
        raise HTTPException(status_code=400, detail="請假日期列表不可為空")

    if len(request.dates) > 30:
        raise HTTPException(status_code=400, detail="單次最多請假 30 天")

    # ======================
    # 3. 逐一處理（後端控制延遲）
    # ======================
    results = []

    for target_date in request.dates:
        result = {"date": target_date, "status": "", "message": ""}

        # 日期格式
        try:
            leave_date = datetime.strptime(target_date, "%Y-%m-%d")
        except ValueError:
            result["status"] = "failed"
            result["message"] = "日期格式錯誤，需為 YYYY-MM-DD"
            results.append(result)
            continue

        current_date = leave_date.strftime("%Y-%m-%d")
        current_time = "00:00:00"

        # 過去日期
        if leave_date.date() < now.date():
            result["status"] = "failed"
            result["message"] = "不能申請過去日期"
            results.append(result)
            continue

        # 超過 30 天
        if (leave_date.date() - now.date()).days > 30:
            result["status"] = "failed"
            result["message"] = "請假不可超過 30 天後"
            results.append(result)
            continue

        # 查詢當日紀錄
        all_logs = log_sheet.get_all_records()
        today_logs = [
            str(log.get("差勤狀態"))
            for log in all_logs
            if (
                str(log.get("日期")) == current_date
                and str(log.get("員工編號")) == str(member.get("員工編號"))
            )
        ]

        # 防重複
        if "休假" in today_logs:
            result["status"] = "failed"
            result["message"] = "該日期已有請假紀錄"
            results.append(result)
            continue

        # 寫入（最多重試 1 次）
        success = False
        for attempt in range(2):
            try:
                new_row = [
                    current_date,
                    current_time,
                    member.get("員工編號"),
                    member.get("姓名"),
                    "休假",
                    request.reason
                ]
                log_sheet.append_row(new_row)
                success = True
                break
            except Exception as e:
                logging.error(f" 寫入失敗 ({current_date}, attempt {attempt+1}): {e}")
                if attempt == 0:
                    time.sleep(2)  # 失敗後等 2 秒重試

        if success:
            result["status"] = "ok"
            result["message"] = "成功"
        else:
            result["status"] = "failed"
            result["message"] = "寫入 Google Sheets 失敗"

        results.append(result)

        # 成功後延遲 1.5 秒，避免限流
        if success and target_date != request.dates[-1]:
            time.sleep(1.5)

    # ======================
    # 4. 回傳
    # ======================
    ok_count = sum(1 for r in results if r["status"] == "ok")
    fail_count = sum(1 for r in results if r["status"] == "failed")

    return {
        "status": "success" if fail_count == 0 else "partial",
        "total": len(results),
        "ok": ok_count,
        "failed": fail_count,
        "results": results
    }

# 🛠️ API 4：今日差勤紀錄查詢的 API
@app.post("/api/attendance/query")
def query_today_status(request: QueryRequest):
    member = find_member_by_line_id(request.userId)
    if not member:
        raise HTTPException(status_code=403, detail="此 LINE 帳號尚未綁定。")
        
    current_date = datetime.now().strftime("%Y-%m-%d")
    all_logs = log_sheet.get_all_records()
    
    # 篩選出該員工今天的全部打卡紀錄
    today_user_logs = []
    for log in all_logs:
        if str(log.get("日期")) == current_date and str(log.get("員工編號")) == str(member.get("員工編號")):
            today_user_logs.append({
                "時間": log.get("時間"),
                "狀態": log.get("差勤狀態"),
                "備註": log.get("備註")
            })
            
    return {
        "status": "success",
        "employeeName": member.get("姓名"),
        "date": current_date,
        "records": today_user_logs  # 會回傳一個陣列，讓 LLM 可以組織語言回答員工
    }


# ===========================
# 🛣️ 雪山隧道建議車道查詢
# ===========================

SNOW_API = "https://snow-tunnel.onrender.com/api/lanes"


@app.get("/api/snow-tunnel")
async def get_snow_tunnel(direction: str):
    """
    direction:
        south / S / 南下
        north / N / 北上
    """

    direction = direction.strip().lower()

    if direction in ["south", "s", "南下"]:
        api_dir = "S"
        direction_name = "南下"
    elif direction in ["north", "n", "北上"]:
        api_dir = "N"
        direction_name = "北上"
    else:
        raise HTTPException(
            status_code=400,
            detail="direction 必須為 south、north、S、N、南下 或 北上"
        )

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(
                SNOW_API,
                params={"dir": api_dir}
            )

        response.raise_for_status()
        data = response.json()

        if not data.get("ok"):
            raise HTTPException(
                status_code=500,
                detail="來源 API 回傳失敗"
            )

        avg_data = data.get("avg", {})
        left_speed = avg_data.get("left", 0.0)
        right_speed = avg_data.get("right", 0.0)

        # 1. 優先採用 API 原生的推薦演算法 (rec: "left" | "right")
        raw_rec = data.get("rec")
        if raw_rec == "left":
            recommend = "左側車道"
        elif raw_rec == "right":
            recommend = "右側車道"
        else:
            # 備援邏輯：若無 rec 欄位才自己比對平均車速
            if left_speed > right_speed:
                recommend = "左側車道"
            elif right_speed > left_speed:
                recommend = "右側車道"
            else:
                recommend = "左右車道速度相同"

        # 2. 組合回應內容 (加入路隊長警示與分差)
        return {
            "status": "success",
            "direction": direction_name,
            "entry": data.get("entry", ""),
            "updateTime": data.get("dataTime"),
            "polledAgo": data.get("polledAgo"),
            "leftLaneSpeed": left_speed,
            "rightLaneSpeed": right_speed,
            "recommendedLane": recommend,
            "speedDifference": data.get("diff", round(abs(left_speed - right_speed), 1)),
            "slowVehicleWarning": {
                "left": data.get("captain", {}).get("left", False),
                "right": data.get("captain", {}).get("right", False)
            }
        }

    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=500,
            detail=f"無法取得雪山隧道資料：{str(e)}"
        )
