from dotenv import load_dotenv
from typing import Annotated, Callable
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
from langchain.chat_models import init_chat_model
from langchain_core.messages import HumanMessage, SystemMessage, message_to_dict, BaseMessage
from typing_extensions import TypedDict
import os, base64, json, asyncio
from Connection_Manager import ConnectionManager, manager
from Action import *
from FormatOutput import *
from colorama import Fore, Style, init
import time
import operator

# log 擷取相關的東西（logged_node 裝飾器、export_task_json、終端機輸出擷取）
# 都搬到 logging_utils.py 去了，這裡只留呼叫進來的地方
from logging_utils import logged_node, export_task_json

init(autoreset=True)   #終端機字體顏色設定
load_dotenv()

llm = init_chat_model(      #初始化模型
    "gpt-6.1-terra",
    openai_api_key=os.getenv("OPENAI_API_KEY"),     #設定API_KEY
    max_retries=5
)

def merge_memory(old: dict | None, new: dict | None) -> dict:
    """task_memory 的 reducer：新資料用 key 合併進舊資料（同 key 覆蓋），
    value 為空字串時視為刪除該筆。這樣每個節點只要回傳「這次新增/修改的部分」即可，
    不會因為某個節點沒回傳 task_memory 就把整份記憶洗掉。"""
    merged = dict(old or {})
    for k, v in (new or {}).items():
        if v is None or str(v).strip() == "":
            merged.pop(k, None)
        else:
            merged[k] = v
    return merged

class State(TypedDict):
    """狀態表，狀態機核心記憶體"""
    user_command: str | None                 # 使用者原始指令
    again_check: bool | None                 # 是否再詢問使用者一次的變數
    messages: Annotated[list, add_messages]  # 所有對話紀錄
    define_detail: bool | None               # 判斷是否有明確說明
    clarified_params: dict | None            # 補全的參數（詢問使用者或使用預設值後填入）
    user_confirm_start: bool | None          # 使用者確認 開始/取消 任務
    #上面的變數為前置處理所需
    plan: list[PlanStep]                     # 取代 total_step  
    current_step_id: str | None              # 取代 current_step（用 ID 定位，不用 index）
    current_ui_tree: dict | None             # 每步執行前讀入，步驟結束後可清除（只放 Tree 本體，即 App 端回傳的 root）
    ui_tree_meta: dict | None                # App 端回傳的 screenWidth/screenHeight/coverageRatio/uncoveredRegions，供組 prompt 提醒用
    current_action: Action | None            # LLM 根據 UI Tree 生成，執行完後清除
    last_ui_tree: dict | None                # 最後一張螢幕截圖
    retry_count: int                         # 失敗重試次數
    is_success: bool | None                  # 當前步驟是否執行成功；成功為 True，失敗為 False 
    is_sensitive: bool | None                # 是否為敏感操作，是敏感操作時為True，否則為False
    sensitive_reason: str | None             # 該操作為敏感操作的原因
    is_confirmed: bool | None                # 使用者確認或取消，確認為True，否則為False
    not_current_step: bool | None            # 若當前操作不為步驟清單內之步驟，則為 True，並且當前步驟不計入步驟數
    exception_step_name: str | None          # not_current_step 為 True 時生成的臨時步驟名稱
    needs_replan: bool | None                # generate_action_commands 判斷「這步寫錯/做不到」時填 True
    replan_reason: str | None                # 對應原因
    before_screenshot_base64: str | None     # 每步驟執行前的螢幕畫面
    after_screenshot_base64: str | None      # 執行後的螢幕畫面
    observe_only: bool | None                # 該步驟只需讀取畫面資訊、不需對手機操作時為 True
    task_memory: Annotated[dict, merge_memory]   # 任務記憶：LLM 執行途中讀到、之後步驟要用或要回報給使用者的資訊（整個任務期間保留，不會被清空）
    #上面為主執行流程所需
    task_result: str | None                  # 任務結果
    final_answer: str | None                 # 任務結束時顯示給使用者看的結果資訊
    error_reason: list[str]                  # 每次失敗原因，最多三筆
    next_round_hint: str | None              # 分析失敗後給下一輪生成操作指令的提示
    execution_log: Annotated[list, operator.add]   # 每個節點執行完 append 一筆紀錄；沒宣告 reducer 的話這欄位不會被正確收集（ENABLE_EXECUTION_LOG=False 時永遠是空list，見 logging_utils.py）

    
#-------------------------以下為 plan 存取輔助函式-------------------------
def find_step(plan: list[PlanStep], step_id: str | None) -> PlanStep | None:
    """依 step_id 在 plan 裡找出對應的 PlanStep，找不到回傳 None"""
    if not step_id:
        return None
    for s in plan:
        if s["step_id"] == step_id:
            return s
    return None
 
def find_step_index(plan: list[PlanStep], step_id: str | None) -> int:
    """依 step_id 在 plan 裡找出 index，找不到回傳 -1"""
    if not step_id:
        return -1
    for i, s in enumerate(plan):
        if s["step_id"] == step_id:
            return i
    return -1
 
def first_pending_step_id(plan: list[PlanStep]) -> str | None:
    """找出 plan 裡第一個狀態為 pending 的 step_id，代表下一步該做的事"""
    for s in plan:
        if s["status"] == "pending":
            return s["step_id"]
    return None
 
def get_current_step_name(state: "State") -> str:
    """取得目前要顯示/紀錄用的步驟名稱：
    若目前是在處理彈窗等例外操作，用臨時步驟名稱；否則從 plan 裡查目前步驟"""
    if state.get("not_current_step") == True:
        return state.get("exception_step_name") or ""
    step = find_step(state["plan"], state["current_step_id"])
    return step["step_name"] if step else ""

#將圖片的base64字串轉為Langchain的image_url
def build_image_blocks(*screenshots: tuple[str, str | None]) -> list[dict]:
    """將 (標籤, base64字串) 組合成 LangChain HumanMessage 可用的 image content block 清單。
    base64 為 None 或空字串時該張截圖直接略過，不會塞進訊息裡。"""
    blocks: list[dict] = []
    for label, b64 in screenshots:
        if not b64:
            continue
        blocks.append({"type": "text", "text": f"【{label}】"})
        blocks.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/png;base64,{b64}"}
        })
    return blocks

#將 ui_tree_meta 轉成給 LLM 看的提醒文字
def build_coverage_note(ui_tree_meta: dict | None) -> str:
    """把 UI Tree 的覆蓋率資訊轉成提醒文字，插入 prompt。
    目的：避免 LLM 把「Tree 裡沒有對應節點」誤判成「畫面上沒有這個東西」，
    這種情況常發生在廣告、WebView、自繪 Canvas 等無障礙服務抓不到內容的區塊，
    這時應該改用截圖上的視覺位置去推算 bounds，而不是判定該步驟做不到。"""
    if not ui_tree_meta:
        return ""

    coverage = ui_tree_meta.get("coverageRatio")
    regions = ui_tree_meta.get("uncoveredRegions") or []

    if coverage is None or not regions:
        return ""

    region_desc = "; ".join(
        f"x={r['x']},y={r['y']},width={r['width']},height={r['height']}"
        for r in regions
    )

    return f"""
        【UI Tree 覆蓋率提醒】
        目前 UI Tree 只覆蓋了畫面約 {coverage * 100:.0f}% 的區域，
        以下區域完全沒有對應的 UI Tree 節點（常見於廣告、WebView、自繪畫面）：
        {region_desc}
        如果本步驟要操作的目標剛好落在這些區域內，請直接參考截圖上的實際位置，
        自行估算 bounds 座標並填入 command.bounds，不要因為 UI Tree 找不到節點
        就判定 needs_replan=True。
        """

#將 task_memory 轉成給 LLM 看的文字
def build_memory_note(task_memory: dict | None) -> str:
    """把任務記憶整理成 prompt 用的文字區塊。
    任務記憶是跨步驟保留的資訊（例如在 Messenger 讀到的聚餐時間地點），
    切換到其他 APP 之後畫面上已經看不到，LLM 只能從這裡取得。"""
    if not task_memory:
        return "【任務記憶】目前沒有記錄任何資訊。"
    lines = "\n".join(f"- {k}：{v}" for k, v in task_memory.items())
    return f"""【任務記憶】（先前步驟讀取到的資訊，畫面上可能已經看不到，需要時請直接使用這裡的內容）
{lines}"""

def memory_items_to_dict(items) -> dict:
    """把 LLM 回傳的 list[MemoryItem] 轉成 dict，給 task_memory 的 reducer 合併"""
    result: dict = {}
    for item in items or []:
        key = (item.key or "").strip()
        if key:
            result[key] = (item.value or "").strip()
    return result

def print_memory_updates(updates: dict):
    if updates:
        print(Fore.MAGENTA + Style.BRIGHT + f"   **寫入任務記憶：{updates}")

#解析 APP 回傳的 ui_screen_data 裡的 ui_tree
def parse_ui_tree_payload(raw) -> tuple[dict, dict]:
    """APP 回傳 {screenWidth, screenHeight, coverageRatio, uncoveredRegions, root}，
    拆成 (Tree 本體, meta)。
    APP 端在畫面切換中（rootInActiveWindow 為 null）可能回傳 null、空物件，
    甚至整個 ui_tree 欄位不存在，這裡一律容錯成空 dict，讓 LLM 改依截圖判斷，
    不要讓整個 Agent 因為 KeyError 掛掉。"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            print(Fore.CYAN + Style.BRIGHT + "   **警告：ui_tree 是無法解析的字串，視為空 Tree")
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    if not raw:
        print(Fore.CYAN + Style.BRIGHT + "   **警告：未收到 UI Tree（可能畫面正在切換），改以截圖為主要判斷依據")

    ui_tree: dict = raw.get("root") or {}
    ui_tree_meta: dict = {
        "screenWidth": raw.get("screenWidth"),
        "screenHeight": raw.get("screenHeight"),
        "coverageRatio": raw.get("coverageRatio"),
        "uncoveredRegions": raw.get("uncoveredRegions") or [],
    }
    return ui_tree, ui_tree_meta

#-------------------------以下為所有節點之函式-------------------------

#缺少具體細節
@logged_node("缺少具體細節")    #裝飾器
async def check_requirements_completeness(state: State):
    """將使用者指令丟給LLM分析是否缺少具體細節，並將詢問訊息傳給APP"""

    user_response: dict = await manager.wait_for_user("first_messages")
    print(Fore.RED + Style.BRIGHT + f"**接收到使用者指令：{user_response['first_messages']}")
    original_command = user_response["first_messages"]

    check_llm = llm.with_structured_output(FormatOutput_check_requirements)     #讓LLM依照所定義格式輸出

    result = check_llm.invoke([
        {
            "role": "system",
            "content": """請將使用者的需求分析一遍，
                       並分析出使用者遺漏的細節，
                       將使用者未提到的所有細節彙總成一句話，
                       並詢問使用者。
                       """
        },
        {"role": "user", "content": original_command}
    ])
    
    if result.again_check:      #判斷是否需要再次詢問使用者，並決定下個節點
        await manager.send_ask_to_user(result.ask_for_user) 
        print(Fore.RED + Style.BRIGHT + f"**已傳送詢問訊息給前端：{result.ask_for_user}")   
        #如需要詢問則將 ask_for_user 加進 state，否則不加入
        return {
            "user_command": user_response["first_messages"],
            "again_check": result.again_check,
            "messages": [
                {"role": "user", "content": original_command},
                {"role": "assistant", "content": result.ask_for_user}
            ]
        }
    
    else:
        return {
            "user_command": user_response["first_messages"],
            "again_check": result.again_check,
            "messages": [
                {"role": "user", "content": original_command},
            ]
        }

#詢問使用者
@logged_node("詢問使用者")
async def ask_user_for_details(state: State):
    """呼叫LLM判斷使用者是否有說具體細節，還是說"你決定就好"等等的模糊指令，
    如有說明確細節則將使用者補充的細節轉換成dict格式，放進補全的參數"""

    user_response: dict = await manager.wait_for_user('detail_response')   #接收使用者回復的訊息
    print(Fore.RED + Style.BRIGHT + f"**已接收到具體細節訊息：{user_response['detail_response']}")

    ask_llm = llm.with_structured_output(FormatOutput_ask_user)
    result = ask_llm.invoke([       #對是否有明確說明做判斷，只輸出 True 或 False
        {
            "role": "system",
            "content": """請判斷使用者最後是否有對指令缺少的細節做出明確說明，
                    如果有明確說明，則輸出 True，
                    沒有明確說明的話則輸出 False
                    """
        },
        {
            "role": "user",
            "content": user_response["detail_response"]
        }
    ])

    detail_result = None

    if result.define_detail:    #如有明確說明，則將使用者補充的細節轉換成dict格式，放進clarified_params
        detail_change_dict_llm = llm.with_structured_output(FormatOutput_change_dict)
        detail_result_raw = detail_change_dict_llm.invoke([
            {
                "role": "system",
                "content": """請將使用者補充的細節轉換成dict格式。"""
            },
            {
                "role": "user", "content": user_response["detail_response"]
            }
        ])
        detail_result = json.loads(detail_result_raw.clarified_params_json)
    
    return{"define_detail": result.define_detail,
           "clarified_params": detail_result,
           "messages": [{"role": "user", "content": user_response["detail_response"]}]}

#使用預設值
@logged_node("使用預設值")
async def apply_default_parameters(state: State):
    """使用者若沒說明確細節則進到此節點，請LLM生成預設的值填入補全參數"""
    print(Fore.RED + Style.BRIGHT + "**進入使用預設值節點")

    original_command = state["user_command"]

    detail_completeness_llm = llm.with_structured_output(FormatOutput_change_dict)
    result = detail_completeness_llm.invoke([   #預設值補全細節，並轉換成dict格式
        {
            "role": "system",
            "content": """請幫助使用者填入他沒說到的具體細節，
                       例如：使用者沒有說要哪個平台、冰量、甜度，
                       你就幫使用者補齊一些大部分人會選的選擇，

                       範例：
                       {
                            "外送平台": "Foodpanda",
                            "甜度": "少糖",
                            "冰量": "少冰"
                       }"""
        },
        {
            "role": "user",
            "content": original_command
        }
    ])

    return{"clarified_params": result.clarified_params_json}

#LLM分析指令回傳步驟清單
@logged_node("LLM分析指令回傳步驟清單")
async def llm_analyze_command(state: State):
    """將使用者的原始指令、補全的參數丟給LLM分析，並生成一份步驟清單"""

    params: dict = state.get("clarified_params") or {} #填入補全的參數 

    step_list_llm = llm.with_structured_output(FormatOutput_analyze)
    result = step_list_llm.invoke([
        {
            "role": "system",
            "content": """你是一個Android裝置的行動助理，
                        你的任務是將使用者的需求拆解成「操作步驟清單」。

                        請根據：
                        1. 使用者的原始需求
                        2. 已補全的參數

                        生成完整且具體的操作流程。

                        **步驟粒度必須精細到能用單一指令操作的程度**
                        - 例如要在搜尋欄輸入文字時，可以拆解成先點擊搜尋框取得焦點，再輸入文字
                        - 不要把點擊跟輸入放在同一個指令，例如：'點擊搜尋欄並輸入「麥當勞」'就是錯的
                          應拆成'點擊輸入欄' 跟 '輸入麥當勞'
                        
                        輸出格式必須為一個 PlanStep 的 list：
                        [
                            {"step_id": "s1", "step_name": "步驟1", "status": "pending", "note": null},
                            {"step_id": "s2", "step_name": "步驟2", "status": "pending", "note": null}
                        ]

                        規則：
                        - step_id 依序命名為 s1、s2、s3...（之後執行過程中若需要插入新步驟，
                          會接續使用更大的編號，所以這裡照順序從 s1 開始即可）
                        - status 一律初始化為 "pending"
                        - note 一律初始化為 null

                        注意：
                        - 每個步驟要具體
                        - 要包含參數相關操作（例如甜度、冰量）
                        - 若任務需要「先讀取資訊、之後再使用」（例如讀聊天訊息後加到日曆），
                          讀取的步驟請寫成「讀取並記住聚餐的日期、時間、地點」這種明確的讀取步驟，
                          系統會把讀到的資訊存進任務記憶，後面的步驟可以直接使用
                        - 若使用者是要「查詢」某個資訊（例如查看 Android 版本），
                          最後一步請寫成「讀取並記錄 Android 版本」，讓結果可以回報給使用者
                        - 不要輸出多餘說明
                        """
        },
        {
            "role": "user",
            "content": f"""
                        【使用者需求】
                        {state['user_command']}

                        【補全參數】
                        {params}
                        """
        }
    ])
    print(Fore.RED + Style.BRIGHT + f"**步驟清單已生成：{result.total_step}")

    first_step_id = result.total_step[0]["step_id"] if result.total_step else None

    return {"plan": result.total_step,
            "current_step_id": first_step_id}

#通知APP任務開始
@logged_node("通知APP任務開始")
async def notify_task_start(state: State):
    """傳送開始訊息告訴APP端開始執行任務"""
    await manager.send_start_messages()
    print(Fore.RED + Style.BRIGHT + "**已送出任務開始訊息給前端")

    user_response: dict = await manager.wait_for_user('user_confirm_start')
    print(Fore.RED + Style.BRIGHT + f"  **接收到使用者確認/取消：{user_response['user_confirm']}")

    return{"user_confirm_start": user_response["user_confirm"]}

#讀取UI Tree
@logged_node("讀取UI Tree")
async def capture_ui_tree(state: State):
    """傳送訊息告訴APP讀取UI tree與截圖，並將收到的截圖與UI Tree放入state"""

    time.sleep(3)
    await manager.send_read_messages()
    print(Fore.RED + Style.BRIGHT + "**已送出讀取UI通知")

    #收到APP的UI Tree與截圖 -> 將收到的JSON轉為dict  
    user_response: dict = await manager.wait_for_user('ui_screen_data')   
    print(Fore.RED + Style.BRIGHT + "   **接收到 UI Tree")

    # App 端回傳 {screenWidth, screenHeight, coverageRatio, uncoveredRegions, root}，
    # 樹狀結構本體在 root 底下，這裡拆開存，current_ui_tree 維持只放 Tree 本體
    ui_tree, ui_tree_meta = parse_ui_tree_payload(user_response.get("ui_tree"))
    before_screenshot_base64: str | None = user_response.get("screen_shot")   #操作前的螢幕截圖(base64)
    print(Fore.RED + Style.BRIGHT +
          f"    **接收到操作前截圖，長度：{len(before_screenshot_base64) if before_screenshot_base64 else 0}")

    print(Fore.RED + Style.BRIGHT +
          f"    **UI Tree 覆蓋率：{ui_tree_meta['coverageRatio']}，未覆蓋區域數：{len(ui_tree_meta['uncoveredRegions'])}")
    
    return{"current_ui_tree": ui_tree,
           "ui_tree_meta": ui_tree_meta,
           "before_screenshot_base64": before_screenshot_base64}

#LLM生成操作指令
@logged_node("LLM生成操作指令")
async def generate_action_commands(state: State):
    """將當前步驟的步驟名稱、UI Tree、截圖丟給LLM生成操作指令"""

    user_command: str = state["user_command"]   
    plan: list[PlanStep] = state["plan"]
    current_step = find_step(plan, state["current_step_id"])
    step_name: str = current_step["step_name"]
    remaining_steps = [s["step_name"] for s in plan if s["status"] == "pending"]
    ui_tree = state["current_ui_tree"]
    ui_tree_meta = state.get("ui_tree_meta")
    params: dict = state.get("clarified_params") or {}
    before_screenshot_base64 = state.get("before_screenshot_base64")
    coverage_note = build_coverage_note(ui_tree_meta)
    memory_note = build_memory_note(state.get("task_memory"))
    
    action_command_llm = llm.with_structured_output(FormatOutput_action_command)

    failure_content = ""        #若前一步驟執行失敗則載入 失敗原因、下一輪提示
    if state["error_reason"] and state["is_success"] == False:
        failure_content = f"""
            上一次執行失敗：
            - 失敗原因：{state["error_reason"][-1]}
            - 注意事項：{state["next_round_hint"] or "無"}
            """
        print(Fore.RED + Style.BRIGHT + "**已載入失敗原因....")
        
    messages = [
        SystemMessage(content=      #系統訊息
            """
            你是一個 Android UI 操作代理。

            你的任務是：
            - 根據使用者的原始需求、目前的步驟名稱、提供的 UI Tree、以及當下畫面的螢幕截圖
            - 輸出「唯一一個」操作指令(JSON格式)

            螢幕截圖使用原則：
            - 螢幕截圖 是主要依據，UI Tree是輔助判斷用的視覺參考
            - 當 UI Tree 裡的文字描述不夠明確（例如多個元件敘述相似、
              resource_id 是通用值），請對照截圖上的實際版面位置、顏色、圖示外觀，
              幫助你判斷究竟是畫面上的哪一個元件
            - 若沒有提供截圖，則單純依 UI Tree 判斷即可

            **情況一：畫面上有東西暫時擋住操作**
            - 例如：須關閉廣告視窗、有其他阻擋畫面的彈窗
            - 則以關閉這些彈窗生成操作指令
            - 並且不將這次操作算進步驟數，並將 not_current_step 填入 True
            - 並且根據要執行的動作生成臨時的步驟名稱，填入 exception_step_name
            - needs_replan 填 False

            **情況二：目前步驟本身無法達成**
            - 例如：步驟要求選「中餐」，但畫面上根本沒有「中餐」這個選項，
              只有「台式、飲料、麵食」等其他選項；或步驟描述的元件在畫面上完全找不到
            - 這種情況「不要」勉強套用畫面上其他元件硬點，也不要編造 bounds 座標交差
            - 請將 needs_replan 填入 True，並在 replan_reason 簡短說明原因
              （這一步之後會交給重新規劃流程處理，不會真的被執行）
            - command 欄位仍需給一個形式完整的值（可以是目前最接近的猜測），
              但重點在 needs_replan 與 replan_reason

            **情況三：目前步驟只是讀取／確認資訊**
            - 例如：「讀取並記住聚餐的日期、時間、地點」、「確認活動資訊與訊息一致」、「讀取 Android 版本」
            - 若需要的資訊已經完整顯示在目前畫面上，不需要點擊任何東西，
              請將 observe_only 填 True，並把讀到的資訊寫進 memory_updates
            - 不要為了「查看」而去點擊訊息泡泡或文字，那可能觸發其他功能

            以上三種情況只會符合一種，不會同時成立。若步驟可以正常執行，
            not_current_step、needs_replan、observe_only 皆填 False。

            任務記憶使用原則：
            - 【任務記憶】裡是先前步驟讀到的資訊（例如在其他 APP 讀到的日期、時間、地點），
              切換 APP 後畫面上已經看不到，需要輸入或設定這些資訊時，請直接使用任務記憶的內容，
              不要因為「目前畫面上沒有這些資訊」就判定 needs_replan=True
            - 目前畫面上若出現之後步驟會用到、或使用者想知道的資訊，請寫進 memory_updates

            目標節點識別規則（依序判斷）：
            1. resource_id 有值且在當前畫面唯一 → 填 resource_id
            2. resource_id 為通用值（如 "icon"）或重複 → 改填 content_description
            3. 不管前面兩者是否有填入，都要填 bounds 座標

            嚴格遵守格式：
            {
                "action_type": "click" | "set_text" | "scroll" | "global_back",
                "full_resource_id": 完整的 ViewId,
                "resource_id": "Node 的 resourceID",
                "content_description": "如有多個resourceID重複時填入",
                "hint_text": 節點的 hint,
                "text": 節點的 text,
                "bounds: BoundsXY": "resource_ID不存在時填入",
                "input_text": "<僅 set_text 時填入，其餘為 null>",
                "scroll_direction": "僅 scroll 時使用: "up"/"down"/"left"/"right"
            }
            禁止輸出任何額外說明。          
            """),
        HumanMessage(content=[      #人類訊息(放步驟名稱、UI Tree、截圖)
            {
                "type": "text",
                "text": f"""
                        使用者原始需求：{user_command}
                        補全參數：{params}
                        目前要執行的步驟：{step_name}
                        計畫中尚未完成的其他步驟：{remaining_steps}
                        {memory_note}
                        {failure_content}
                        {coverage_note}
                        當前 UI Tree (JSON)：
                        {json.dumps(ui_tree, ensure_ascii=False, indent=2)}
                        """
            },
            *build_image_blocks(("目前畫面截圖", before_screenshot_base64))
        ])
    ]
    response = action_command_llm.invoke(messages)
    memory_updates = memory_items_to_dict(response.memory_updates)
    print_memory_updates(memory_updates)

    #只讀取資訊的步驟：不送任何操作給手機，直接視為完成
    #（需排除跟 needs_replan / not_current_step 同時成立的矛盾輸出）
    observe_only = bool(response.observe_only) and not response.needs_replan and not response.not_current_step

    if observe_only:
        print(Fore.RED + Style.BRIGHT + f"**此步驟僅讀取畫面資訊，不對手機送出操作")
    else:
        print(Fore.RED + Style.BRIGHT + f"**已生成操作指令：{response.command}")
    if response.needs_replan:
        print(Fore.YELLOW + Style.BRIGHT + f"   **此步驟需要重新規劃，原因：{response.replan_reason}")

    return{"current_action": response.command,
           "not_current_step": response.not_current_step,
           "exception_step_name": response.exception_step_name,
           "needs_replan": response.needs_replan,
           "replan_reason": response.replan_reason,
           "observe_only": observe_only,
           "task_memory": memory_updates}
    
#重新規劃步驟描述節點
@logged_node("重新規劃步驟描述")
async def replan_step_name(state: State):
    #這步失敗的「原因」「原始需求/參數」「plan 其餘內容」丟給 LLM，讓它回傳一個修改指令
    print(Fore.RED + Style.BRIGHT + f"**已進入重新規劃步驟節點")

    step_id = state["current_step_id"]
    plan: list[PlanStep] = [dict(s) for s in state["plan"]]   #複製一份，避免直接改到舊的 reference
    target_index = find_step_index(plan, step_id)
    target_step = plan[target_index] if target_index != -1 else None
    replan_reason = state["replan_reason"]
    user_command = state["user_command"]
    clarified_params = state.get("clarified_params") or {}
    ui_tree = state.get("current_ui_tree")    #一定要給實際畫面，否則只能盲寫、寫出模糊的條件句
    before_screenshot_base64 = state.get("before_screenshot_base64")   #同一畫面的截圖，輔助判斷用
    memory_note = build_memory_note(state.get("task_memory"))
    
    print(Fore.RED + Style.BRIGHT + f"  **須重規劃的步驟 {target_step}")

    replan_llm = llm.with_structured_output(FormatOutput_replan)
    result = replan_llm.invoke([
        SystemMessage(content="""請你根據使用者的原始需求、補全的參數、需要重新規畫的原因、
                       plan的其餘內容、以及「目前畫面實際的 UI Tree 與螢幕截圖」，
                       來重新規畫需要的步驟描述。

                       螢幕截圖使用原則：
                       螢幕截圖 是主要依據，UI Tree是輔助你確認畫面實際版面配置、
                       文字/圖示是否真的存在的視覺參考，兩者有衝突時以 螢幕截圖 為準；
                       若沒有提供截圖，則單純依 UI Tree 判斷即可。
                       來重新規畫需要的步驟描述。

                       **第一步，請先判斷：目前畫面顯示的進度，是不是其實已經超過這個步驟了？**
                       例如目前步驟是「開啟記帳程式」，但 UI Tree 顯示畫面早就在填寫表單、
                       甚至已經該按「儲存」——而「儲存」剛好是 plan 裡後面某個 pending 步驟的內容。
                       這代表中間的步驟很可能已經透過先前的操作悄悄完成了，此時「不要」用 replace
                       把目前這步改寫成「儲存」（那樣會讓中間所有步驟被永遠跳過、必填欄位沒填就硬按儲存）。
                       請改成把 matches_later_step_id 填成那個「後面的 step_id」，讓系統把指標
                       直接跳過去，而不是不斷覆寫同一個步驟。

                       **如果不是上述情況**，才依照下面的方式處理：
                       請優先選擇 replace（換一個更符合畫面現況、但仍能達成使用者目標的描述），
                       只有在必須「多做一步」或「這步根本不需要」時，才用 insert_before / insert_after / skip。

                       重要規則（違反這些規則會導致下一輪執行卡住）：
                       - new_step_name 必須是「當下這一步，根據目前 UI Tree 就能立刻執行的單一具體動作」，
                         例如：「點擊畫面上的『事件』選項」、「點擊標題輸入框」
                       - 絕對不要寫成條件句、多分支、或「若...就...，若沒有就...」這種涵蓋多種情境的描述，
                         這種寫法只是在延後決策，會讓下一輪的 LLM 更難判斷該做什麼、導致重複失敗
                       - 你只需要根據目前這張畫面決定「現在」要點什麼、輸入什麼，
                         不用預先規劃畫面切換後的步驟——那是之後每一輪重新讀取 UI Tree 後才需要決定的事
                       - 如果目前的 UI Tree 顯示的其實是更早的中間頁面（例如還在選單、還沒進到表單），
                         new_step_name 就只描述「這一頁該點的下一個東西」就好，不用一次規劃到最終目標
                       - 【任務記憶】裡是先前步驟讀到的資訊，需要用到時請直接寫進 new_step_name，
                         例如「將開始日期設定為 12/15」，不要因為目前畫面上看不到這些資訊就跳過或取消設定
                       """),
        HumanMessage(content=[
            {
                "type": "text",
                "text": f"""
                        需重新規畫的步驟：{target_step}
                        使用者原始需求：{user_command}
                        補全的參數：{clarified_params}
                        需重新規畫的原因：{replan_reason}
                        plan的其餘內容：{plan}
                        {memory_note}

                        目前畫面實際的 UI Tree（請以此為準，判斷現在畫面上實際有什麼）：
                        {json.dumps(ui_tree, ensure_ascii=False, indent=2)}
                        """
            },
            *build_image_blocks(("目前畫面截圖", before_screenshot_base64))
        ])
    ])
    print(Fore.RED + Style.BRIGHT + f"  **重新規劃結果：{result}")

    #依 LLM 的決定產生新的 step_id，避免跟現有步驟撞名
    existing_ids = {int(s["step_id"][1:]) for s in plan if s["step_id"][1:].isdigit()}
    next_num = (max(existing_ids) + 1) if existing_ids else (len(plan) + 1)
    def new_step_id() -> str:
        nonlocal next_num
        sid = f"s{next_num}"
        next_num += 1
        return sid

    idx = find_step_index(plan, result.target_step_id)
    if idx == -1:      #保底：LLM 回傳的 id 對不上時，退回原本要重規劃的那一步
        idx = target_index if target_index != -1 else 0

    next_step_id = step_id     #預設維持原本要執行的那一步

    if result.matches_later_step_id:
        later_idx = find_step_index(plan, result.matches_later_step_id)
        if later_idx != -1 and later_idx > target_index:
            #目前步驟到 later_idx 之前的所有步驟，判定為已透過先前操作完成，
            #標記為 done 並附上 note 說明這是推測來的、不是真的被逐一驗證過，方便之後除錯
            for i in range(target_index, later_idx):
                plan[i] = {**plan[i], "status": "done",
                           "note": f"畫面進度顯示已超前，推測此步驟已隨先前操作完成（{result.reason}）"}
            next_step_id = plan[later_idx]["step_id"]
            print(Fore.YELLOW + Style.BRIGHT +
                  f"**偵測到進度超前，從 {step_id} 直接跳到 {next_step_id}，"
                  f"中間 {later_idx - target_index} 個步驟標記為已完成")
            return {"plan": plan,
                    "current_step_id": next_step_id,
                    "needs_replan": None,
                    "replan_reason": None}
        #later_idx 找不到或不在後面，視為 LLM 給的無效值，忽略，走下面正常流程

    if result.action == "replace":
        plan[idx] = {**plan[idx],
                     "step_name": result.new_step_name or plan[idx]["step_name"],
                     "note": result.reason}

    elif result.action == "skip":
        plan[idx] = {**plan[idx], "status": "skipped", "note": result.reason}
        if plan[idx]["step_id"] == step_id:      #被跳過的正是目前這步，往下找下一個待辦
            next_step_id = first_pending_step_id(plan)

    elif result.action == "insert_before":
        inserted: PlanStep = {"step_id": new_step_id(), "step_name": result.new_step_name,
                               "status": "pending", "note": result.reason}
        plan.insert(idx, inserted)
        next_step_id = inserted["step_id"]      #新插入的步驟變成接下來要做的事

    elif result.action == "insert_after":
        inserted: PlanStep = {"step_id": new_step_id(), "step_name": result.new_step_name,
                               "status": "pending", "note": result.reason}
        plan.insert(idx + 1, inserted)
        #原步驟仍在原位，next_step_id 維持不變

    return {"plan": plan,
            "current_step_id": next_step_id,
            "needs_replan": None,
            "replan_reason": None}

#判斷是否是敏感操作
@logged_node("判斷是否是敏感操作")
async def is_sensitive_action(state: State):
    current_action = state["current_action"]
    current_step_name = get_current_step_name(state)

    sensitive_llm = llm.with_structured_output(FormatOutput_sensitive_check)
    result = sensitive_llm.invoke([
        {
            "role": "system",
            "content": """你是一個Android操作安全檢查員，
                        請判斷操作指令是否屬於敏感操作。
                        敏感操作定義：付款、確認訂單、送出表單、輸入密碼、刪除資料等。
                        """
        },
        {
            "role": "user",
            "content": f"""
                        操作指令：
                        current_step_name: {current_step_name}
                        action_type: {current_action.action_type}
                        resource_id: {current_action.resource_id}
                        content_description: {current_action.content_description}
                        input_text: {current_action.input_text}
                        """
        }
    ])
    print(Fore.RED + Style.BRIGHT + "**已判斷是否為敏感操作")
    print(Fore.YELLOW + Style.BRIGHT + f"   **是否為敏感操作：{result.is_sensitive}")
    print(Fore.YELLOW + Style.BRIGHT + f"   **原因：{result.reason}")

    return {"is_sensitive": result.is_sensitive,
            "sensitive_reason": result.reason}

#停在該畫面、並通知使用者
@logged_node("通知使用者")
async def notify_user(state: State):
    current_action = state["current_action"]
    sensitive_reason = state["sensitive_reason"]
    current_step_name = get_current_step_name(state)

    messages: str
    # 組成通知訊息
    if current_action.input_text == None:    #不為輸入操作時不帶入 input_text 欄位
        messages = f"""\n\n要執行的動作名稱：{current_step_name}\n操作類型：{current_action.action_type}\n"""
    else:
        messages = f"""\n\n要執行的動作名稱：{current_step_name}\n操作類型：{current_action.action_type}\n輸入內容：{current_action.input_text}\n"""
    
    # 傳送通知給APP端（含截圖與訊息）
    await manager.send_action_check(messages, sensitive_reason)
    print(Fore.RED + Style.BRIGHT + "**已將敏感操作通知發給前端")
    return{}

#等待使用者確認/取消
@logged_node("等待使用者確認/取消")
async def wait_for_user_confirm(state: State):
    user_response: dict = await manager.wait_for_user("sensitive_confirm")   # 等待APP回傳確認或取消
    print(Fore.RED + Style.BRIGHT + f"**已收到敏感操作確認：{user_response['request_response']}")

    # 判斷使用者回傳的是確認還是取消
    is_confirmed = user_response["request_response"]   # True = 確認, False = 取消
    
    return {"is_confirmed": is_confirmed}

#發送操作指令
@logged_node("發送操作指令")
async def send_action_command(state: State):
    """將當前步驟指令傳送給前端APP"""
    action = state["current_action"]
    await manager.send_command(action)
    print(Fore.RED + Style.BRIGHT + "**已發送操作指令給前端")

    return{}

#手機截圖後回傳、並判斷成功與否
@logged_node("判斷成功與否")
async def screenshot_for_result(state: State):
    """手機執行操作後截圖回傳，判斷該步驟是否執行成功"""
    print(Fore.RED + Style.BRIGHT + f"進入接收 UI Tree判斷是否成功節點")

    system_response: dict = await manager.wait_for_user("ui_screen_data")
    print(Fore.RED + Style.BRIGHT + "   **收到操作後之 UI Tree")

    ui_tree: dict = state["current_ui_tree"]            #操作前的 UI Tree
    #操作後回傳的UI Tree；畫面切換中可能沒有 ui_tree 欄位，用 .get + 容錯解析，不要直接 [] 取值
    last_ui_tree, _ = parse_ui_tree_payload(system_response.get("ui_tree"))
    current_action: Action = state["current_action"]
    current_step_name = get_current_step_name(state)
    before_screenshot_base64 = state.get("before_screenshot_base64")   #操作前的截圖(已存於state)
    after_screenshot_base64: str | None = system_response.get("screen_shot")   #操作後回傳的截圖(base64)
    print(Fore.RED + Style.BRIGHT +
          f"    **接收到操作後截圖，長度：{len(after_screenshot_base64) if after_screenshot_base64 else 0}")
    
    check_llm = llm.with_structured_output(FormatOutput_chack_action_success)
    messages = [
        SystemMessage(content=
            """
            你是一個 Android UI 操作代理。

            你剛執行完一個步驟
            - 請根據執行前的UI Tree、執行後的UI Tree、執行時的步驟名稱、操作指令、
              以及操作前後的螢幕截圖
            - 判斷剛才的步驟是否執行成功

            螢幕截圖使用原則：
            - 螢幕截圖 是主要依據，操作前後的UI Tree是輔助你比對的文字/結構
              是否真的照預期改變（例如彈窗是否消失、頁面是否切換、輸入框是否真的有出現文字）
            - 兩者有衝突時，以 螢幕截圖 的實際內容為準
            - 若沒有提供截圖，則單純依 UI Tree 判斷即可

            成功則輸出: True
            失敗則輸出: False

            另外，若操作後的畫面出現之後步驟會用到、或使用者想知道的資訊
            （例如 Android 版本、訊息裡的日期時間地點），請寫進 memory_updates。
            """),
        HumanMessage(content=[
            {
                "type": "text",
                "text": f"""
                        使用者原始需求：{state["user_command"]}
                        剛剛執行的步驟名稱：{current_step_name}
                        執行的操作指令：{current_action}
                        {build_memory_note(state.get("task_memory"))}
                        執行前的 UI Tree：{ui_tree}
                        執行後的 UI Tree：{last_ui_tree}
                        """
            },
            *build_image_blocks(
                ("操作前畫面截圖", before_screenshot_base64),
                ("操作後畫面截圖", after_screenshot_base64)
            )
        ])
    ]
    result = check_llm.invoke(messages)
    print(Fore.CYAN + Style.BRIGHT + f"  **當前步驟執行結果：{result.is_success}")
    memory_updates = memory_items_to_dict(result.memory_updates)
    print_memory_updates(memory_updates)

    return{"is_success": result.is_success,
           "last_ui_tree": last_ui_tree,
           "after_screenshot_base64": after_screenshot_base64,
           "task_memory": memory_updates}
    
#分析失敗原因、提供解決方法
@logged_node("分析失敗原因、提供解決方法")
async def analyze_error_solution(state: State):
    """步驟執行失敗後進到此節點，判斷失敗原因並記錄到 state[error_reason]"""
    #將失敗原因帶入下一輪的"生成操作指令"節點，提示LLM上次的操作失敗了，不要用重複的指令
    #寫入 retry hint（給下一輪的提示，不是指令）
    #失敗原因供teardown使用
    print(Fore.RED + Style.BRIGHT + "**進入到錯誤分析節點")
    retry_count = state["retry_count"]
    retry_count += 1  #重試次數+1
    current_step_name = get_current_step_name(state)

    ui_tree: dict = state["current_ui_tree"]
    current_action = state["current_action"]
    last_ui_tree: dict = state["last_ui_tree"]
    before_screenshot_base64 = state.get("before_screenshot_base64")
    after_screenshot_base64 = state.get("after_screenshot_base64")

    solution_llm = llm.with_structured_output(FormatOutput_error_reason)
    messages = [
        SystemMessage(content=
            """
            你是一個 Android UI 操作代理。

            剛剛執行一個操作時失敗了

            請你根據提供的步驟名稱、執行前後的UI Tree、操作指令、
            以及操作前後的螢幕截圖，
            判斷操作的失敗原因，並提供一個提示告訴下一輪生成指令時要注意的地方

            螢幕截圖使用原則：
            - 螢幕截圖 是主要依據，UI Tree能幫助你判斷失敗的細節線索
              （例如是否跳出未預期的彈窗、頁面是否根本沒有切換、
              點擊位置是否偏移到其他元件上）
            - 兩者有衝突時以 螢幕截圖 為準；若沒有提供截圖，則單純依 UI Tree 判斷即可
            """),
        HumanMessage(content=[ 
            {
                "type": "text",
                "text": f"""
                        步驟名稱：{current_step_name}
                        執行的操作指令：{current_action}
                        執行前的 UI Tree：{ui_tree}
                        執行後的 UI Tree：{last_ui_tree}
                        """
            },
            *build_image_blocks(
                ("操作前畫面截圖", before_screenshot_base64),
                ("操作後畫面截圖", after_screenshot_base64)
            )
        ])
    ]
    result = solution_llm.invoke(messages)
    print(Fore.RED + Style.BRIGHT + f"  **當前步驟失敗原因：{result.error_reason}")
    
    error_reason = state["error_reason"]
    error_reason.append(result.error_reason)    #將LLM分析的失敗原因新增至 state 的 error_reason

    return{"retry_count": retry_count,
           "error_reason": error_reason,
           "next_round_hint": result.next_round_hint,
           "replan_reason": f"連續執行失敗：{result.error_reason}"}

#判斷任務是否執行完畢     是否需要此節點(待定)
@logged_node("判斷任務是否執行完畢")
async def task_is_completed(state: State):
    """判斷執行完的步驟是否是最後一個步驟，若為最後一個步驟則進到收尾工作"""
    if state["not_current_step"] == True:   #若當前操作不在步驟清單內，則不影響 plan 進度
        print(Fore.GREEN + Style.BRIGHT + "**此步驟為額外步驟，故不標記 plan 進度")
        return{}
    else:
        plan: list[PlanStep] = [dict(s) for s in state["plan"]]
        idx = find_step_index(plan, state["current_step_id"])
        if idx != -1:
            plan[idx] = {**plan[idx], "status": "done"}
        done_count = sum(1 for s in plan if s["status"] != "pending")
        print(Fore.RED + Style.BRIGHT + f"**目前已完成/處理步驟數：{done_count} / {len(plan)}")
        return{"plan": plan}

#更新狀態機並執行下個步驟
@logged_node("更新狀態機並執行下個步驟")
async def update_state_and_next_action(state: State):
    """清空動態欄位，並將 current_step_id 指到 plan 裡下一個 pending 的步驟"""
    print(Fore.RED + Style.BRIGHT + "**已清空所有動態欄位")

    next_step_id = first_pending_step_id(state["plan"])

    return{"current_ui_tree": None,
           "ui_tree_meta": None,
           "last_ui_tree": None,
           "current_action": None,
           "is_sensitive": None,
           "sensitive_reason": None,
           "is_confirmed": None,
           "not_current_step": None,
           "exception_step_name": None,
           "needs_replan": None,
           "replan_reason": None,
           "observe_only": None,
           "current_step_id": next_step_id,
           "retry_count": 0,    #換下一個步驟了，重試次數歸零，不要沿用上一步殘留的次數
           "before_screenshot_base64": None,
           "after_screenshot_base64": None}

#收尾工作
@logged_node("收尾工作")
async def teardown_process(state: State):
    """在APP顯示執行結果、失敗原因、過程log，通知APP關閉進程"""
    print(Fore.RED + Style.BRIGHT + "**已進入收尾工作")
    
    if state["user_confirm_start"] == False:    #當使用者自行取消時觸發這段
        print(Fore.RED + Style.BRIGHT + "   **使用者自行取消任務**")
        await manager.send_user_cancel_messages("您已取消任務！")

    error_messages: list = state["error_reason"].copy()
    plan: list[PlanStep] = state.get("plan") or []
    done_count = sum(1 for s in plan if s["status"] == "done")
    handled_count = sum(1 for s in plan if s["status"] != "pending")   #done 或 skipped 都算已處理

    #判斷任務結果
    task_result: str
    if plan and handled_count == len(plan):
        task_result = "任務成功"
    elif not state.get("is_confirmed"):      #使用者主動取消任務(待定)
        task_result = "任務已取消" 
    else:
        task_result = "任務失敗"

    #過程摘要
    #失敗次數改用整個任務累積的 error_reason 筆數；
    #retry_count 每換一個步驟就歸零，用它只會拿到「最後一步」的失敗次數
    task_process: str = f"""
        任務總步數：{len(plan)}
        成功執行的步數：{done_count}
        失敗的次數：{len(error_messages)}
        """

    #失敗原因
    error_reason: str = ""
    for i, message in enumerate(error_messages, start=1):
        error_reason += f"第{i}次失敗原因：{message}\n"

    #結果資訊：根據任務記憶產生要給使用者看的文字（例如查到的 Android 版本、新增的行程內容）
    final_answer: str = ""
    task_memory: dict = state.get("task_memory") or {}
    if state.get("user_confirm_start"):      #使用者一開始就取消的話不用產生
        try:
            answer_llm = llm.with_structured_output(FormatOutput_final_answer)
            plan_summary = "\n".join(f"- [{s['status']}] {s['step_name']}" for s in plan)
            answer = answer_llm.invoke([
                {
                    "role": "system",
                    "content": """你是 Android 行動助理，任務剛執行結束。
                                請根據使用者的原始需求、任務結果、步驟清單與任務記憶，
                                寫一段要顯示在 APP 結束畫面上給使用者看的結果說明。"""
                },
                {
                    "role": "user",
                    "content": f"""
                                使用者原始需求：{state.get('user_command')}
                                任務結果：{task_result}
                                步驟清單：
                                {plan_summary}
                                {build_memory_note(task_memory)}
                                """
                }
            ])
            final_answer = (answer.final_answer or "").strip()
        except Exception as e:      #產生失敗也不能影響結束訊息的傳送
            print(Fore.CYAN + Style.BRIGHT + f"   **產生結果資訊失敗：{e}")
            #退而求其次，直接把任務記憶列出來
            final_answer = "\n".join(f"{k}：{v}" for k, v in task_memory.items())
    print(Fore.RED + Style.BRIGHT + f"   **任務記憶：{task_memory}")
    print(Fore.RED + Style.BRIGHT + f"   **結果資訊：{final_answer or '(無)'}")

    await manager.send_end_messages(task_result, task_process, error_reason, final_answer)
    print(Fore.RED + Style.BRIGHT + f"  **任務結果：{task_result}**")
    print(Fore.RED + Style.BRIGHT + f"   **已將任務結果、執行步數、失敗原因(若失敗)、結果資訊，傳給APP")

    final_updates = {
        "current_ui_tree": None,
        "ui_tree_meta": None,
        "last_ui_tree": None,
        "current_action": None,
        "is_sensitive": None,
        "sensitive_reason": None,
        "is_confirmed": None,
        "next_round_hint": None,
        "not_current_step": None,
        "exception_step_name": None,
        "needs_replan": None,
        "replan_reason": None,
        "observe_only": None,
        "task_result": task_result,
        "final_answer": final_answer,
        "before_screenshot_base64": None,
        "after_screenshot_base64": None,
    }

    #匯出 Log Json 檔時要用「合併過 task_result 等欄位之後」的完整 state，
    #否則 export 用的還是這個節點被呼叫當下、尚未寫入 task_result 的舊 state，log 裡永遠會是 None
    export_task_json({**state, **final_updates})

    return final_updates


#-------------------------以下為狀態圖的建構-------------------------
graph_builder = StateGraph(State)

#下面四個為前置處理節點
graph_builder.add_node("check_requirements_completeness", check_requirements_completeness)
graph_builder.add_node("ask_user_for_details", ask_user_for_details)
graph_builder.add_node("apply_default_parameters", apply_default_parameters)
graph_builder.add_node("llm_analyze_command", llm_analyze_command)
graph_builder.add_node("notify_task_start", notify_task_start)
#下面為主流程節點
graph_builder.add_node("capture_ui_tree", capture_ui_tree)
graph_builder.add_node("generate_action_commands", generate_action_commands)
graph_builder.add_node("replan_step_name", replan_step_name)
graph_builder.add_node("is_sensitive_action", is_sensitive_action)
graph_builder.add_node("notify_user", notify_user)
graph_builder.add_node("wait_for_user_confirm", wait_for_user_confirm)
graph_builder.add_node("send_action_command", send_action_command)
graph_builder.add_node("screenshot_for_result", screenshot_for_result)
graph_builder.add_node("analyze_error_solution", analyze_error_solution)
graph_builder.add_node("task_is_completed", task_is_completed)
graph_builder.add_node("update_state_and_next_action", update_state_and_next_action)
graph_builder.add_node("teardown_process", teardown_process)


#以下為任務初始化邊的連接---------------
graph_builder.add_edge(START, "check_requirements_completeness")
graph_builder.add_conditional_edges(
    "check_requirements_completeness",      #從缺少具體細節發出條件邊
    lambda state: state.get("again_check"),
    {True: "ask_user_for_details", False: "llm_analyze_command"}
)
graph_builder.add_conditional_edges(
    "ask_user_for_details",
    lambda state: state.get("define_detail"),
    {True: "llm_analyze_command", False: "apply_default_parameters"}
)
graph_builder.add_edge("apply_default_parameters", "llm_analyze_command")
graph_builder.add_edge("llm_analyze_command", "notify_task_start")
graph_builder.add_conditional_edges(
    "notify_task_start",
    lambda state: state.get("user_confirm_start"),
    {True: "capture_ui_tree", False: "teardown_process"}
)
graph_builder.add_edge("capture_ui_tree", "generate_action_commands")
graph_builder.add_conditional_edges(
    "generate_action_commands",
    lambda state: (
        "replan" if state.get("needs_replan")
        else "observe" if state.get("observe_only")     #只讀取資訊，不送操作給手機，直接算完成
        else "act"
    ),
    {"replan": "replan_step_name",
     "observe": "task_is_completed",
     "act": "is_sensitive_action"}
)
graph_builder.add_conditional_edges(
    "replan_step_name",
    lambda state: "unfinished" if state.get("current_step_id") else "finish",
    {"unfinished": "generate_action_commands",
     "finish": "teardown_process"}
)
graph_builder.add_conditional_edges(
    "is_sensitive_action",
    lambda state: state.get("is_sensitive"),
    {True: "notify_user", False: "send_action_command"}
)
graph_builder.add_edge("notify_user", "wait_for_user_confirm")
graph_builder.add_conditional_edges(
    "wait_for_user_confirm",
    lambda state: state.get("is_confirmed"),
    {True: "send_action_command", False: "teardown_process"}
)
graph_builder.add_edge("send_action_command", "screenshot_for_result")
graph_builder.add_conditional_edges(
    "screenshot_for_result",
    lambda state: state.get("is_success"),
    {True: "task_is_completed", False: "analyze_error_solution"}
)
graph_builder.add_conditional_edges(
    "analyze_error_solution",
    lambda state: (
        "give_up" if state["retry_count"] >= 4          #同一步驟已失敗夠多次，放棄
        else "force_replan" if state["retry_count"] >= 2  #連續失敗2次，強迫換個做法而不是重試一樣的指令
        else "retry"
    ),
    {"retry": "capture_ui_tree",
     "force_replan": "replan_step_name",
     "give_up": "teardown_process"}
)
graph_builder.add_conditional_edges(
    "task_is_completed",
    lambda state: (
        "finish"
        if all(s["status"] != "pending" for s in state["plan"])
        else "unfinished"
    ),
    {"finish": "teardown_process",
     "unfinished": "update_state_and_next_action"}
)
graph_builder.add_edge("update_state_and_next_action", "capture_ui_tree")
graph_builder.add_edge("teardown_process", END)

graph = graph_builder.compile()

#----------------------啟動系統-----------------------------------

async def run_agent(manager: ConnectionManager):
    print(Fore.RED + Style.BRIGHT + "**  Agent代理 已啟動  **")
    initial_state = {    #設定初始值
        "user_command": None,
        "again_check": None,
        "messages": [],
        "define_detail": None,
        "clarified_params": None,
        "user_confirm_start": None,
        "plan": [],
        "current_step_id": None,
        "current_ui_tree": None,
        "ui_tree_meta": None,
        "current_action": None,
        "last_ui_tree": None,
        "before_screenshot_base64": None,
        "after_screenshot_base64": None,
        "retry_count": 0,
        "is_success": None,
        "is_sensitive": None,
        "sensitive_reason": None,
        "is_confirmed": None,
        "not_current_step": None,
        "exception_step_name": None,
        "needs_replan": None,
        "replan_reason": None,
        "observe_only": None,
        "task_memory": {},
        "task_result": None,
        "final_answer": None,
        "error_reason": [],
        "next_round_hint": None,
        "execution_log": []
    }

    state = await graph.ainvoke(initial_state)     #初始化狀態表


#----------------------以下為圖的繪製---------------------------
if __name__ == "__main__":
    """直接執行主程式時"""
    try:
        png_data = graph.get_graph().draw_mermaid_png()
        with open("graph_AI.png", "wb") as f:
            f.write(png_data)
        print("已輸出 graph_AI.png")
    except Exception:
        pass

