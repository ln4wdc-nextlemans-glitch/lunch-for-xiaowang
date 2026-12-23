import os
import json
import re
import unicodedata
from datetime import datetime
import requests
from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
import pandas as pd

# ==================== 控制开关 ====================
# 正常每周自动跑时设为 False（去网页抓取并追加）
# 如果你刚改了字典想用新规则把历史数据重新洗一遍，临时设为 True 跑一次即可
REPROCESS_HISTORY = False
# ====================================================

# 连接 Google Sheets
scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS")
creds_dict = json.loads(creds_json)
creds = Credentials.from_service_account_info(creds_dict, scopes=scope)
client = gspread.authorize(creds)

spreadsheet_id = os.environ.get("SPREADSHEET_ID")
sheet = client.open_by_key(spreadsheet_id)

try:
    sheet1 = sheet.worksheet("每天的食物")
except gspread.exceptions.WorksheetNotFound:
    sheet1 = sheet.add_worksheet(title="每天的食物", rows="1000", cols="10")
    sheet1.append_row(["date", "day_of_week", "dish", "ingredient"])


# 兼容网站常见排版错误（漏写“日”字、全/半角、多余空格、曜/曜日等）
def parse_jp_date(date_str_raw, year):
    normalized = unicodedata.normalize('NFKC', str(date_str_raw)).strip()

    # 1. 带括号的星期（如 12月21(月)、12月21日(月曜)）
    m = re.search(
        r'(\d{1,2})\s*月\s*(\d{1,2})\s*日?\s*\(\s*([月火水木金土日])(?:曜日|曜)?\s*\)',
        normalized
    )
    if m:
        month, day, weekday = m.groups()
        try:
            dt = datetime(int(year), int(month), int(day))
            return dt.strftime("%Y-%m-%d"), weekday
        except ValueError:
            return date_str_raw.strip(), ""

    # 2. 不带括号，但“日”后跟空白再跟星期（避免把“日”字本身误识别为周日）
    m_space_wd = re.search(
        r'(\d{1,2})\s*月\s*(\d{1,2})\s*日\s+([月火水木金土日])(?:曜日|曜)?$',
        normalized
    )
    if m_space_wd:
        month, day, weekday = m_space_wd.groups()
        try:
            dt = datetime(int(year), int(month), int(day))
            return dt.strftime("%Y-%m-%d"), weekday
        except ValueError:
            return date_str_raw.strip(), ""

    # 3. 只有 X月Y日（无星期）
    m_no_wd = re.search(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日', normalized)
    if m_no_wd:
        month, day = m_no_wd.groups()
        try:
            dt = datetime(int(year), int(month), int(day))
            return dt.strftime("%Y-%m-%d"), ""
        except ValueError:
            return date_str_raw.strip(), ""

    return date_str_raw.strip(), ""


# 按日期倒序排列：标准 YYYY-MM-DD 最新在前，异常非日期文本放最后，同一天内保持原顺序
def sort_rows_by_date_desc(rows):
    def _sort_key(row):
        date_val = str(row[0]).strip() if len(row) >= 1 else ""
        is_iso = 1 if re.fullmatch(r'\d{4}-\d{2}-\d{2}', date_val) else 0
        return (is_iso, date_val if is_iso else "")

    return sorted(rows, key=_sort_key, reverse=True)


# 自动修复 Sheet 1 中已写入的异常日期格式并去重
def repair_existing_rows(existing_data, default_year):
    if len(existing_data) <= 1:
        return existing_data, False

    header = existing_data[0]
    repaired_rows = []
    seen_keys = set()
    needs_update = False

    for row in existing_data[1:]:
        if not any(str(cell).strip() for cell in row):
            needs_update = True
            continue

        new_row = list(row)
        raw_date = new_row[0].strip() if len(new_row) >= 1 else ""
        weekday = new_row[1].strip() if len(new_row) >= 2 else ""

        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw_date):
            fixed_date, fixed_weekday = parse_jp_date(raw_date, default_year)
            if fixed_date != raw_date or (not weekday and fixed_weekday):
                while len(new_row) < 2:
                    new_row.append("")
                new_row[0] = fixed_date
                if not new_row[1].strip() and fixed_weekday:
                    new_row[1] = fixed_weekday
                needs_update = True

        dedup_key = (new_row[0], new_row[2], new_row[3]) if len(new_row) >= 4 else tuple(new_row)
        if dedup_key in seen_keys:
            needs_update = True
            continue
        seen_keys.add(dedup_key)
        repaired_rows.append(new_row)

    return [header] + repaired_rows, needs_update


# 定义精准的食材提取与拆解函数（每次改字典都在这里加）
def extract_ingredients(dish_name):
    special_map = {
        'カレーコロッケ': ['じゃがいも', 'カレー'],
        '親子丼風煮': ['鶏肉', '卵'],
        '肉団子の素揚げ': ['豚肉'],
        'かまぼこひじきの山菜ハムの中華和え': ['かまぼこ', 'ひじき', 'ハム'],
        '焼きハンバーグ': ['豚肉'],
        'おくらの中華煮': ['オクラ'],
        '揚げ餃子': ['豚肉'],
        '焼き餃子': ['豚肉'],
    }
    for key, ings in special_map.items():
        if key in dish_name:
            return ings

    cleaned_name = dish_name
    suffixes = ['の煮付', 'の塩だれ焼き', 'の味噌炒め', 'の辛し和え', 'のマヨネーズサラダ',
                'のナムル', 'の胡麻和え', 'の金平風', '風煮', '素揚げ', 'プレミアム', 'サラダ', '煮付', '風味', 'の梅肉ドレッシング和え']
    for s in suffixes:
        cleaned_name = cleaned_name.replace(s, '')

    parts = re.split(r'[と＆]', cleaned_name)
    found_ingredients = set()

    keyword_map = {
        '豚肉': '豚肉',
        'キャベツ': 'キャベツ',
        'えび': 'えび',
        '海老': 'えび',
        '白身': '白身魚',
        '鮭': '鮭',
        '鶏': '鶏肉',
        'チキン': '鶏肉',
        'こんにゃく': 'こんにゃく',
        'しいたけ': 'しいたけ',
        '大根': '大根',
        'さつまいも': 'さつまいも',
        'ほうれん草': 'ほうれん草',
        '小松菜': '小松菜',
        '茄子': '茄子',
        '豆腐': '豆腐',
        '白菜': '白菜',
        '春雨': '春雨',
        'グリンピース': 'グリンピース',
        '玉子': '卵',
        '卵': '卵',
        'たこ': 'たこ',
        'ツナ': 'ツナ',
        'レンコン': 'レンコン',
        '蓮根': 'レンコン',
        'ポテト': 'じゃがいも',
        'チンゲン菜': 'チンゲン菜',
        'さつま揚げ': 'さつま揚げ',
        'しろ菜': 'しろ菜',
        'ちくわ': 'ちくわ',
        '梅': '梅',
        'オクラ': 'オクラ',
        'おくら': 'オクラ',
        'かまぼこ': 'かまぼこ',
        'ひじき': 'ひじき',
        'ハム': 'ハム',
        'マカロニ': 'マカロニ',
        'スパゲティー': 'パスタ・麺類',
        'ペンネ': 'パスタ・麺類',
        'うどん': 'パスタ・麺類',
    }

    for part in parts:
        part = part.strip()
        matched = False
        for keyword, ingredient in keyword_map.items():
            if keyword in part:
                found_ingredients.add(ingredient)
                matched = True
        if not matched and len(part) > 1:
            if part not in ['煮付', '炒め', '焼き', '和え', 'ナムル']:
                found_ingredients.add(part)

    if not found_ingredients:
        found_ingredients.add(dish_name)

    return list(found_ingredients)


# ==================== 核心逻辑分支 ====================
if REPROCESS_HISTORY:
    print("【重磅】正在执行历史数据一键重洗模式（不请求网页）...")
    existing_data = sheet1.get_all_values()
    if len(existing_data) > 1:
        header = existing_data[0]
        rows = existing_data[1:]
        default_year = str(datetime.now().year)

        reprocessed_rows = []
        seen_keys = set()
        for row in rows:
            # row 格式预期为: [date, day_of_week, dish, old_ingredient]
            if len(row) >= 3:
                date, weekday, dish = row[0].strip(), row[1].strip(), row[2]
                if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
                    fixed_date, fixed_weekday = parse_jp_date(date, default_year)
                    date = fixed_date
                    if not weekday and fixed_weekday:
                        weekday = fixed_weekday
                for ing in extract_ingredients(dish):
                    key = (date, dish, ing)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        reprocessed_rows.append([date, weekday, dish, ing])

        reprocessed_rows = sort_rows_by_date_desc(reprocessed_rows)

        # 清空并重新写入 Sheet 1（按日期倒序）
        sheet1.clear()
        sheet1.append_rows([header] + reprocessed_rows)
        print(f"历史数据重洗完毕（已去重并按日期倒序），共生成 {len(reprocessed_rows)} 条明细！")
else:
    # 正常流程：去网页抓取新菜单
    url = "https://tohan-corp.com/week-menu/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    response = requests.get(url, headers=headers, timeout=15)
    response.encoding = 'utf-8'
    soup = BeautifulSoup(response.text, 'html.parser')

    sub_ttl_elem = soup.find('div', class_='topsub_week_menu_ttl')
    year_match = re.search(r'(\d{4})年', sub_ttl_elem.text) if sub_ttl_elem else None
    current_year = year_match.group(1) if year_match else str(datetime.now().year)

    scraped_rows = []
    table = soup.find('table', class_='week_menu_table')
    if table:
        for tr in table.find_all('tr'):
            th, td = tr.find('th'), tr.find('td')
            if not th or not td:
                continue

            date_str_raw = th.text.strip()
            formatted_date, weekday = parse_jp_date(date_str_raw, current_year)

            txt_elem = td.find('div', class_='txt_week_menu')
            if txt_elem:
                for line in txt_elem.stripped_strings:
                    cleaned_line = line.strip()
                    if cleaned_line:
                        for ing in extract_ingredients(cleaned_line):
                            scraped_rows.append([formatted_date, weekday, cleaned_line, ing])

    # 读取并先修复历史异常日期、去重
    existing_data = sheet1.get_all_values()
    header = existing_data[0] if existing_data else ["date", "day_of_week", "dish", "ingredient"]
    original_rows = existing_data[1:] if len(existing_data) > 1 else []

    repaired_data, needs_update = repair_existing_rows(existing_data, current_year)
    existing_rows = repaired_data[1:] if len(repaired_data) > 1 else []

    # 增量去重（同时避免单次抓取内容自身重复）
    existing_set = {(row[0], row[2], row[3]) for row in existing_rows if len(row) >= 4}
    new_rows = []
    for row in scraped_rows:
        key = (row[0], row[2], row[3])
        if key not in existing_set:
            existing_set.add(key)
            new_rows.append(row)

    # 合并并按日期倒序排列
    sorted_rows = sort_rows_by_date_desc(existing_rows + new_rows)
    needs_order_update = (sorted_rows != original_rows)

    if needs_update or new_rows or needs_order_update:
        sheet1.clear()
        sheet1.append_rows([header] + sorted_rows)
        if needs_update:
            print("已自动修复 Sheet 1 中的异常日期格式并去重。")
        if new_rows:
            print(f"成功新增 {len(new_rows)} 条数据，Sheet 1 已按日期倒序排列。")
        else:
            print("没有新数据，Sheet 1 已按日期倒序重新排列。")
    else:
        print("没有发现需要补充的新数据（当前已是日期倒序）")

# ==================== 统一刷新统计 Sheet 2 和 Sheet 3 ====================
all_data = sheet1.get_all_records()
df = pd.DataFrame(all_data)

if not df.empty:
    df = df.rename(columns={"日期": "date", "菜品名称": "dish", "食材": "ingredient", "ingredients": "ingredient"})

    if 'date' in df.columns and 'dish' in df.columns:
        # Sheet 2：菜品出现次数统计（默认按出现次数倒序）
        df_dish_unique = df[['date', 'dish']].drop_duplicates()
        dish_counts = df_dish_unique['dish'].value_counts().reset_index()
        dish_counts.columns = ['菜品名称', '出现次数']

        try:
            sheet2 = sheet.worksheet("菜品出现次数统计")
        except gspread.exceptions.WorksheetNotFound:
            sheet2 = sheet.add_worksheet(title="菜品出现次数统计", rows="100", cols="5")

        sheet2.clear()
        sheet2.append_rows([["菜品名称", "出现次数"]] + [[r['菜品名称'], int(r['出现次数'])] for _, r in dish_counts.iterrows()])

        # Sheet 3：按月食材频率统计（按月份倒序，同月内按出现频率倒序）
        df['date_parsed'] = pd.to_datetime(df['date'], format='mixed', errors='coerce')
        invalid_dates = df.loc[df['date_parsed'].isna(), 'date'].unique().tolist()
        if invalid_dates:
            print(f"警告：以下日期无法解析，已在按月统计中跳过：{invalid_dates}")

        df_valid = df.dropna(subset=['date_parsed']).copy()
        df_valid['月份'] = df_valid['date_parsed'].dt.to_period('M').astype(str)
        ing_freq = df_valid.groupby(['月份', 'ingredient']).size().reset_index(name='出现频率')
        ing_freq = ing_freq.sort_values(by=['月份', '出现频率', 'ingredient'], ascending=[False, False, True])
        ing_freq.columns = ['月份', '食材', '出现频率']

        try:
            sheet3 = sheet.worksheet("按月食材频率统计")
        except gspread.exceptions.WorksheetNotFound:
            sheet3 = sheet.add_worksheet(title="按月食材频率统计", rows="500", cols="5")

        sheet3.clear()
        sheet3.append_rows([["月份", "食材", "出现频率"]] + [[r['月份'], r['食材'], int(r['出现频率'])] for _, r in ing_freq.iterrows()])

print("全部统计表格刷新完成！")
