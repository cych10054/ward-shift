import streamlit as st
import pandas as pd
import calendar
from ortools.sat.python import cp_model
import io, json, os
from datetime import datetime

st.set_page_config(page_title="護理排班系統 (嚴格邏輯版)", layout="wide")

# --- 1. CSS 設計 ---
st.markdown("""
    <style>
    [data-testid="stSidebar"] { left: unset; right: 0; border-left: 1px solid #f0f2f6; }
    [data-testid="stSidebarCollapsedControl"] { left: unset; right: 10px; }
    .stButton button { font-weight: bold; border-radius: 8px; cursor: default; }
    .magic-btn button { background-color: #ff4b4b; color: white; border: 2px solid #ff4b4b; }
    </style>
""", unsafe_allow_html=True)

st.title("🏥 智慧護理排班系統 (6.8 旗艦版 + 動態阿長 L 班聯動)")

# --- 2. 預設名單 ---
DEFAULT_HEME = ['血腫-蔡O樺', '血腫-吳O茹', '血腫-張O葳', '血腫-葉O菁', '血腫-蔡O蓁', '血腫-呂O岑', '血腫-洪O蔚']
DEFAULT_PALL = ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁', '安寧-張O嘉', '安寧-沈O叡', '安寧-許O禎', '安寧-吳O萍', '安寧-劉O君', '安寧-鐘O淇', '安寧-洪O安', '安寧-陳O柔', '安寧-黃O柔', '安寧-李O軒']
DEFAULT_HN = '護理長-林O穎'

def load_staff_data():
    data = {
        "heme": DEFAULT_HEME, "pall": DEFAULT_PALL, "hn": DEFAULT_HN,
        "heme_leaders": ['血腫-蔡O樺', '血腫-吳O茹'], 
        "pall_leaders": ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁'],
        "heme_n2": ['血腫-蔡O樺', '血腫-吳O茹'], 
        "pall_n2": ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁'],
        "staff_settings": {} 
    }
    if os.path.exists('staff_v5.json'):
        try:
            with open('staff_v5.json', 'r', encoding='utf-8') as f:
                saved = json.load(f)
                if 'heme' in saved: data['heme'] = [x.strip() for x in saved['heme'] if x.strip()]
                if 'pall' in saved: data['pall'] = [x.strip() for x in saved['pall'] if x.strip()]
                if 'hn' in saved: data['hn'] = saved['hn'].strip()
                if 'heme_leaders' in saved: data['heme_leaders'] = saved['heme_leaders']
                if 'pall_leaders' in saved: data['pall_leaders'] = saved['pall_leaders']
                if 'heme_n2' in saved: data['heme_n2'] = saved['heme_n2']
                if 'pall_n2' in saved: data['pall_n2'] = saved['pall_n2']
                if 'staff_settings' in saved: data['staff_settings'] = saved['staff_settings']
        except: pass
    return data

def save_staff_data(data):
    try:
        with open('staff_v5.json', 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except: pass

staff_data = load_staff_data()
heme_staff = staff_data.get('heme', DEFAULT_HEME)
pall_staff = staff_data.get('pall', DEFAULT_PALL)
hn_name = staff_data.get('hn', DEFAULT_HN)

heme_leaders = staff_data.get('heme_leaders', [])
pall_leaders = staff_data.get('pall_leaders', [])
heme_n2 = staff_data.get('heme_n2', [])
pall_n2 = staff_data.get('pall_n2', [])
staff_settings = staff_data.get('staff_settings', {})

active_staff = heme_staff + pall_staff 
all_staff = active_staff + [hn_name]

SHIFTS = ['Off', 'D', 'E', 'N', '12-8', '4-8', '8-12', '1-8', 'M', '公', 'L', '支-D', '支-E', '支-N']
def fmt_num(n): return int(n) if n == int(n) else n

# --- 3. 狀態初始化 ---
if 'daily_shifts' not in st.session_state: st.session_state.daily_shifts = {n: {} for n in all_staff}
if 'fixed' not in st.session_state: st.session_state.fixed = {n: "無 (三班混合)" for n in all_staff}
if 'prev_status' not in st.session_state: st.session_state.prev_status = {n: {'shift': 'Off'} for n in all_staff}
if 'prev_streak' not in st.session_state: st.session_state.prev_streak = {n: 0 for n in all_staff}

# --- 4. 側邊欄 ---
with st.sidebar:
    st.header("⚙️ 排班系統控制台")
    now = datetime.now()
    next_month = now.month + 1 if now.month < 12 else 1
    next_month_year = now.year if now.month < 12 else now.year + 1
    
    year = st.number_input("年份", 2025, 2035, next_month_year)
    month = st.number_input("月份", 1, 12, next_month) 
    _, num_days = calendar.monthrange(year, month)
    
    with st.expander("👥 每日人力需求調整", expanded=True):
        tab_h, tab_p = st.tabs(["🩸 血腫組", "🕊️ 安寧組"])
        with tab_h:
            st.write("【平日 (週一 ~ 週五)】")
            c1, c2, c3, c4 = st.columns(4)
            h_wd_d = c1.number_input("D", 0, 10, 2, key="h_wd_d")
            h_wd_e = c2.number_input("E", 0, 10, 1, key="h_wd_e")
            h_wd_n = c3.number_input("N", 0, 10, 1, key="h_wd_n")
            h_wd_48 = c4.number_input("4-8", 0, 10, 1, key="h_wd_48")
            st.write("【週六】")
            c1, c2, c3, c4 = st.columns(4)
            h_sa_d = c1.number_input("D", 0, 10, 1, key="h_sa_d")
            h_sa_e = c2.number_input("E", 0, 10, 1, key="h_sa_e")
            h_sa_n = c3.number_input("N", 0, 10, 1, key="h_sa_n")
            h_sa_812 = c4.number_input("8-12", 0, 10, 1, key="h_sa_812")
            st.write("【週日 / 國定假日】")
            c1, c2, c3 = st.columns(3)
            h_su_d = c1.number_input("D ", 0, 10, 1, key="h_su_d")
            h_su_e = c2.number_input("E ", 0, 10, 1, key="h_su_e")
            h_su_n = c3.number_input("N ", 0, 10, 1, key="h_su_n")

        with tab_p:
            p_split_enable = st.checkbox("🔄 啟用【平日 (一~四)】分段人力切換")
            if p_split_enable:
                p_split_day = st.number_input("設定切換日期 (此日開始套用新設定)", 2, 31, 10)
                st.markdown(f"**📌 1 號 ~ {p_split_day-1} 號 (平日 一~四)**")
                c1, c2, c3, c4, c5 = st.columns(5)
                p_mth_d_1 = c1.number_input("D", 0, 10, 3, key="p_d1")
                p_mth_e_1 = c2.number_input("E", 0, 10, 2, key="p_e1")
                p_mth_n_1 = c3.number_input("N", 0, 10, 2, key="p_n1")
                p_mth_48_1 = c4.number_input("4-8", 0, 10, 0, key="p_48_1")
                p_mth_128_1 = c5.number_input("12-8", 0, 10, 1, key="p_128_1")
                st.markdown(f"**📌 {p_split_day} 號 ~ 月底 (平日 一~四)**")
                c1, c2, c3, c4, c5 = st.columns(5)
                p_mth_d_2 = c1.number_input("D", 0, 10, 4, key="p_d2")
                p_mth_e_2 = c2.number_input("E", 0, 10, 2, key="p_e2")
                p_mth_n_2 = c3.number_input("N", 0, 10, 2, key="p_n2")
                p_mth_48_2 = c4.number_input("4-8", 0, 10, 1, key="p_48_2")
                p_mth_128_2 = c5.number_input("12-8", 0, 10, 0, key="p_128_2")
            else:
                st.write("【平日 (週一 ~ 週四)】")
                c1, c2, c3 = st.columns(3)
                p_mth_d = c1.number_input("D", 0, 10, 4, key="p_mth_d")
                p_mth_e = c2.number_input("E", 0, 10, 2, key="p_mth_e")
                p_mth_n = c3.number_input("N", 0, 10, 2, key="p_mth_n")
                c4, c5 = st.columns(2)
                p_mth_48 = c4.number_input("4-8", 0, 10, 1, key="p_mth_48")
                p_mth_128 = c5.number_input("12-8", 0, 10, 0, key="p_mth_128")
                
            st.write("【週五】 (獨立設定，不受分段影響)")
            c1, c2, c3, c4, c5 = st.columns(5)
            p_f_d = c1.number_input("D", 0, 10, 4, key="p_f_d")
            p_f_e = c2.number_input("E", 0, 10, 2, key="p_f_e")
            p_f_n = c3.number_input("N", 0, 10, 2, key="p_f_n")
            p_f_48 = c4.number_input("4-8", 0, 10, 1, key="p_f_48")
            p_f_128 = c5.number_input("12-8", 0, 10, 0, key="p_f_128")
            
            st.write("【週末 / 國定假日】")
            c1, c2, c3 = st.columns(3)
            p_we_d = c1.number_input("D ", 0, 10, 3, key="p_we_d")
            p_we_e = c2.number_input("E ", 0, 10, 2, key="p_we_e")
            p_we_n = c3.number_input("N ", 0, 10, 2, key="p_we_n")
    
    with st.expander("📁 Excel 智慧匯入/匯出", expanded=False):
        st.write("**第一步：下載公版 (含目前設定)**")
        template_data = []
        date_row = {"姓名": "日期", "屬性": "", "上月最後班": "", "月底連上天數": ""}
        for d in range(1, num_days + 1): date_row[str(d)] = f"{month}/{d}"
        template_data.append(date_row)
        
        week_row = {"姓名": "星期", "屬性": "", "上月最後班": "", "月底連上天數": ""}
        weekdays_map = {0: '一', 1: '二', 2: '三', 3: '四', 4: '五', 5: '六', 6: '日'}
        for d in range(1, num_days + 1): week_row[str(d)] = weekdays_map[calendar.weekday(year, month, d)]
        template_data.append(week_row)

        for n in all_staff:
            row = {
                "姓名": n,
                "屬性": st.session_state.fixed.get(n, "無 (三班混合)"),
                "上月最後班": st.session_state.prev_status.get(n, {}).get("shift", "Off"),
                "月底連上天數": st.session_state.prev_streak.get(n, 0)
            }
            for d in range(1, num_days + 1):
                row[str(d)] = st.session_state.daily_shifts.get(n, {}).get(d, "")
            template_data.append(row)
            
        df_template = pd.DataFrame(template_data)
        output_template = io.BytesIO()
        with pd.ExcelWriter(output_template, engine='xlsxwriter') as writer:
            df_template.to_excel(writer, index=False, sheet_name='預班表')
            workbook = writer.book
            worksheet = writer.sheets['預班表']
            weekend_format = workbook.add_format({'bg_color': '#FFF2CC', 'align': 'center'}) 
            weekday_format = workbook.add_format({'align': 'center'})
            worksheet.set_column('A:A', 14)
            worksheet.set_column('B:B', 14) 
            worksheet.set_column('C:D', 10) 
            
            for d in range(1, num_days + 1):
                wd = calendar.weekday(year, month, d)
                col_idx = 3 + d 
                if wd >= 5: worksheet.set_column(col_idx, col_idx, 6, weekend_format)
                else: worksheet.set_column(col_idx, col_idx, 6, weekday_format)
            worksheet.freeze_panes(2, 4)
            
        st.download_button("📥 下載 Excel 預班表", output_template.getvalue(), f"{year}年{month}月_打碼預班表.xlsx", type="primary", use_container_width=True)
        
        st.write("---")
        st.write("**第二步：上傳排好的 Excel**")
        uploaded_file = st.file_uploader("上傳 Excel 或 CSV", type=["xlsx", "csv"], label_visibility="collapsed")
        if uploaded_file is not None:
            if st.button("🚀 執行智慧匯入", use_container_width=True):
                try:
                    if uploaded_file.name.endswith('.csv'): df_in = pd.read_csv(uploaded_file)
                    else: df_in = pd.read_excel(uploaded_file)
                    df_in.columns = df_in.columns.astype(str).str.strip()
                    df_in = df_in.fillna("")
                    not_found_names = [] 
                    for index, row in df_in.iterrows():
                        name = str(row.get("姓名", "")).strip()
                        if not name or "星期" in name or "日期" in name or "總計" in name or "小計" in name or "血腫" in name and "組" in name or "安寧" in name and "組" in name or "護理長" in name and "】" in name: 
                            continue 
                        if name not in all_staff:
                            not_found_names.append(name)
                            continue 
                            
                        prop_col = "屬性" if "屬性" in df_in.columns else ("班別" if "班別" in df_in.columns else ("固定班" if "固定班" in df_in.columns else None))
                        if prop_col:
                            fv = str(row[prop_col]).strip().upper()
                            if any(x in fv for x in ['新', '純白']): new_fix = "新人 (純白班)"
                            elif '前D後E' in fv or '前白後小' in fv: new_fix = "前D後E"
                            elif any(x in fv for x in ['D+E', 'DE混合', '白小', '混合 (D+E)']): new_fix = "混合 (D+E)"
                            elif any(x in fv for x in ['E+N', 'EN混合', '小大', '混合 (E+N)']): new_fix = "混合 (E+N)"
                            elif any(x in fv for x in ['D+N', 'DN混合', '白大', '混合 (D+N)']): new_fix = "混合 (D+N)"
                            elif any(x in fv for x in ['D', '白']): new_fix = "固定白 (D)"
                            elif any(x in fv for x in ['E', '小']): new_fix = "固定小 (E)"
                            elif any(x in fv for x in ['N', '大']): new_fix = "固定大 (N)"
                            else: new_fix = "無 (三班混合)"
                            st.session_state.fixed[name] = new_fix
                            st.session_state[f"fix_{name}"] = new_fix 

                        last_col = "上月" if "上月" in df_in.columns else ("上月最後班" if "上月最後班" in df_in.columns else None)
                        if last_col:
                            lv = str(row[last_col]).strip().upper()
                            if any(x in lv for x in ['OFF', '休', '0', 'O']): new_lv = 'Off'
                            elif 'D' in lv or '支-D' in lv or '支D' in lv: new_lv = 'D'
                            elif 'L' in lv: new_lv = 'L'
                            elif 'E' in lv or '支-E' in lv or '支E' in lv: new_lv = 'E'
                            elif 'N' in lv or '支-N' in lv or '支N' in lv: new_lv = 'N'
                            else: new_lv = 'Off'
                            st.session_state.prev_status[name] = {'shift': new_lv}
                            st.session_state[f"ps_{name}"] = new_lv 

                        streak_col = "天數" if "天數" in df_in.columns else ("月底連上天數" if "月底連上天數" in df_in.columns else None)
                        if streak_col:
                            streak_val = str(row[streak_col]).strip()
                            try:
                                sv = int(float(streak_val))
                                st.session_state.prev_streak[name] = sv
                                st.session_state[f"streak_{name}"] = sv
                            except:
                                st.session_state.prev_streak[name] = 0
                                st.session_state[f"streak_{name}"] = 0
                        
                        st.session_state.daily_shifts[name] = {}
                        for d in range(1, num_days + 1):
                            col_str = str(d)
                            date_col_str = f"{month}/{d}"
                            val = ""
                            if col_str in df_in.columns: val = str(row[col_str]).strip().upper()
                            elif date_col_str in df_in.columns: val = str(row[date_col_str]).strip().upper()
                            
                            if val:
                                if val in ['OFF', '休', '0', 'O', 'OF']: val = 'Off'
                                elif val in ['48', '4-8']: val = '4-8'
                                elif val in ['18', '1-8']: val = '1-8'  
                                elif val in ['128', '12-8']: val = '12-8'
                                elif val in ['812', '8-12']: val = '8-12'
                                elif val in ['M', '行政']: val = 'M'
                                elif val in ['公', '公假']: val = '公'
                                elif val in ['L', 'LEADER']: val = 'L'
                                elif val in ['支-D', '支援白', '支D', 'ND-D', 'NDD']: val = '支-D'
                                elif val in ['支-E', '支援小', '支E', 'ND-E', 'NDE']: val = '支-E'
                                elif val in ['支-N', '支援大夜', '支N', '支大夜', 'ND-N', 'NDN']: val = '支-N'
                                elif val in ['D/E', 'DE', 'D或E']: val = 'D/E' 
                                elif val in ['E/4-8', 'E/48']: val = 'E/4-8' 
                                elif val in ['勿N', '不N', '非N', '-N']: val = '勿N'
                                elif val in ['勿D', '不D', '非D', '-D']: val = '勿D'
                                elif val in ['勿E', '不E', '非E', '-E']: val = '勿E'
                                if val in SHIFTS or val in ['D/E', 'E/4-8', '勿N', '勿D', '勿E']:
                                    st.session_state.daily_shifts[name][d] = val
                    if not_found_names: st.error(f"🚨 警告！Excel 裡這些名字對不上：{', '.join(not_found_names)}")
                    else: st.success("✅ 匯入成功！")
                except Exception as e:
                    st.error(f"檔案讀取失敗: {e}")
                st.rerun()

    # 🔥 結合體質設定的人員總表 🔥
    with st.expander("👥 人員與身分管理 (自訂作息極限)", expanded=False):
        st.write("💡 直接在表格內編輯姓名、設定組別、勾選身分，並**自訂每個人的極限連上/連休天數**！")
        
        staff_rows = []
        for n in heme_staff: 
            p_set = staff_settings.get(n, {})
            staff_rows.append({"組別": "🩸 血腫組", "姓名": n, "可當Leader": n in heme_leaders, "資深(N2+)": n in heme_n2, "最多連上(天)": p_set.get('max_w', 5), "最多連休(天)": p_set.get('max_o', 4)})
        for n in pall_staff: 
            p_set = staff_settings.get(n, {})
            staff_rows.append({"組別": "🕊️ 安寧組", "姓名": n, "可當Leader": n in pall_leaders, "資深(N2+)": n in pall_n2, "最多連上(天)": p_set.get('max_w', 5), "最多連休(天)": p_set.get('max_o', 4)})
        
        hn_set = staff_settings.get(hn_name, {})
        staff_rows.append({"組別": "👩‍⚕️ 護理長", "姓名": hn_name, "可當Leader": True, "資深(N2+)": True, "最多連上(天)": hn_set.get('max_w', 5), "最多連休(天)": hn_set.get('max_o', 4)})
        
        df_staff = pd.DataFrame(staff_rows)
        
        edited_df = st.data_editor(
            df_staff,
            column_config={
                "組別": st.column_config.SelectboxColumn("組別", options=["🩸 血腫組", "🕊️ 安寧組", "👩‍⚕️ 護理長"], required=True),
                "姓名": st.column_config.TextColumn("姓名", required=True),
                "可當Leader": st.column_config.CheckboxColumn("可當Leader", default=False),
                "資深(N2+)": st.column_config.CheckboxColumn("資深(N2+)", default=False),
                "最多連上(天)": st.column_config.NumberColumn("最多連上(天)", min_value=2, max_value=7, default=5, step=1),
                "最多連休(天)": st.column_config.NumberColumn("最多連休(天)", min_value=1, max_value=15, default=4, step=1),
            },
            num_rows="dynamic", use_container_width=True, hide_index=True
        )

        if st.button("💾 儲存名單與個人設定", use_container_width=True, type="primary"):
            valid_df = edited_df[edited_df['姓名'].astype(str).str.strip() != '']
            new_heme = valid_df[valid_df["組別"] == "🩸 血腫組"]["姓名"].astype(str).str.strip().tolist()
            new_pall = valid_df[valid_df["組別"] == "🕊️ 安寧組"]["姓名"].astype(str).str.strip().tolist()
            new_hn_list = valid_df[valid_df["組別"] == "👩‍⚕️ 護理長"]["姓名"].astype(str).str.strip().tolist()
            new_hn = new_hn_list[0] if new_hn_list else DEFAULT_HN
            
            new_h_leaders = valid_df[(valid_df["組別"] == "🩸 血腫組") & (valid_df["可當Leader"] == True)]["姓名"].astype(str).str.strip().tolist()
            new_p_leaders = valid_df[(valid_df["組別"] == "🕊️ 安寧組") & (valid_df["可當Leader"] == True)]["姓名"].astype(str).str.strip().tolist()
            
            new_h_n2 = valid_df[(valid_df["組別"] == "🩸 血腫組") & (valid_df["資深(N2+)"] == True)]["姓名"].astype(str).str.strip().tolist()
            new_p_n2 = valid_df[(valid_df["組別"] == "🕊️ 安寧組") & (valid_df["資深(N2+)"] == True)]["姓名"].astype(str).str.strip().tolist()

            new_settings = {}
            for _, row in valid_df.iterrows():
                n_name = str(row['姓名']).strip()
                new_settings[n_name] = {'max_w': int(row['最多連上(天)']), 'max_o': int(row['最多連休(天)'])}

            staff_data['heme'] = new_heme
            staff_data['pall'] = new_pall
            staff_data['hn'] = new_hn
            staff_data['heme_leaders'] = new_h_leaders
            staff_data['pall_leaders'] = new_p_leaders
            staff_data['heme_n2'] = new_h_n2
            staff_data['pall_n2'] = new_p_n2
            staff_data['staff_settings'] = new_settings
            save_staff_data(staff_data)
            st.success("🎉 儲存成功！體質設定已永久綁定人員名單。請重新整理網頁套用。")
            st.rerun()

    st.write("---")
    st.write("⚖️ **核心排班規則設定**")
    
    # 🔥 自動計算應休天數模組 🔥
    st.markdown("**🎈 行事曆與應休天數自動計算**")
    holiday_dates = st.multiselect("請勾選本月「國定假日」(系統會自動幫您加總至基本應休)", list(range(1, num_days+1)))
    
    num_weekends = sum(1 for d in range(1, num_days + 1) if calendar.weekday(year, month, d) >= 5)
    auto_min_off = num_weekends + len(holiday_dates)
    
    st.info(f"💡 系統精算：本月週末 **{num_weekends}** 天 + 國定假日 **{len(holiday_dates)}** 天 = 基本應休 **{auto_min_off}** 天")
    
    st.markdown("**🏖️ 休假與公平性**")
    col1, col2 = st.columns(2)
    min_off_days = col1.number_input("📉 最少休假天數", 0, 31, auto_min_off)
    max_off_days = col2.number_input("📈 最多休假天數", 0, 31, auto_min_off + 2)
    allowed_off_gap = st.slider("⚖️ 允許休假天數最大落差", 0, 10, 4)
    balance_48_weight = st.slider("⚖️ 4-8 班次均分防護 (越高越平均)", 0, 1000, 500)
    
    st.markdown("**⚙️ 全域排班特殊權限**")
    allow_iso_work = st.checkbox("🌟 允許單日上班 (增加排班彈性)", value=True)

    st.markdown("**🛡️ 隱藏防護網已啟動 (免設定)**")
    st.info("✓ 阿長 Off/M 時強制必排 L\n\n✓ 班班有資深 (每班N2+至少1名)\n\n✓ 三班不亂跳 (不接索命班)\n\n✓ 避免單日休假 (護肝機制)\n\n✓ 包班15天鐵血保障")
    
    st.write("---")
    st.write("🐣 **新人防撞班與訓練設定**")
    newbie_list = st.multiselect("選擇訓練中的新人 (防撞班 + 訓練當日自動折抵 4-8)", active_staff)

# --- 5. 人員卡片 ---
def render_staff_card(name, year, month, is_hn=False):
    fix_status = st.session_state.fixed.get(name, "無 (三班混合)")
    is_leader = name in heme_leaders or name in pall_leaders
    base_icon = "🌟" if is_leader else "🟢"
    icon = "👑" if is_hn else ("🐣" if "新" in fix_status else ("☀️" if "白" in fix_status else ("🌙" if "小" in fix_status else ("✨" if "大" in fix_status else base_icon))))
    
    with st.expander(f"{icon} {name}  |  狀態: {fix_status}", expanded=False):
        if not is_hn:
            c1, c2, c3 = st.columns([1, 1, 2])
            with c1:
                if f"ps_{name}" not in st.session_state: st.session_state[f"ps_{name}"] = st.session_state.prev_status.get(name, {}).get('shift', 'Off')
                new_s = st.selectbox("上月最後天", ['Off', 'D', 'E', 'N', 'L', '支-D', '支-E', '支-N'], key=f"ps_{name}")
                st.session_state.prev_status[name] = {'shift': new_s}
            with c2:
                if f"streak_{name}" not in st.session_state: st.session_state[f"streak_{name}"] = st.session_state.prev_streak.get(name, 0)
                st.session_state.prev_streak[name] = st.number_input("月底連上天數", 0, 15, key=f"streak_{name}")
            with c3:
                opts_f = ["無 (三班混合)", "混合 (D+E)", "混合 (E+N)", "混合 (D+N)", "固定白 (D)", "固定小 (E)", "固定大 (N)", "新人 (純白班)", "前D後E"]
                if f"fix_{name}" not in st.session_state:
                    cur = st.session_state.fixed.get(name, "無 (三班混合)")
                    st.session_state[f"fix_{name}"] = cur if cur in opts_f else "無 (三班混合)"
                st.session_state.fixed[name] = st.selectbox("本月固定班", opts_f, key=f"fix_{name}")

        st.divider()
        cols = st.columns(7)
        for i, w in enumerate(['一', '二', '三', '四', '五', '六', '日']):
            cols[i].markdown(f"<div style='text-align: center; color: gray; font-size: 0.8em'>{w}</div>", unsafe_allow_html=True)
        for week in calendar.monthcalendar(year, month):
            cols = st.columns(7)
            for i, day in enumerate(week):
                with cols[i]:
                    if day != 0:
                        current_val = st.session_state.daily_shifts.get(name, {}).get(day)
                        label = f"{day}\n{current_val}" if current_val else str(day)
                        btn_type = "primary" if current_val and current_val != 'L' else ("secondary" if not current_val else "primary")
                        if day in holiday_dates: label = "🔴" + label
                        st.button(label, key=f"b_{name}_{day}", type=btn_type, use_container_width=True)

# --- 6. 主畫面 Tabs ---
tab_heme, tab_pall, tab_run = st.tabs(["🩸 血腫組", "🕊️ 安寧組", "🚀 產生班表"])

with tab_heme:
    for name in heme_staff: render_staff_card(name, year, month)

with tab_pall:
    for name in pall_staff: render_staff_card(name, year, month)
    st.divider()
    st.subheader("👩‍⚕️ 護理長 (手動排班)")
    render_staff_card(hn_name, year, month, is_hn=True)

with tab_run:
    if st.button("🚀 啟動排班", type="primary", use_container_width=True):
        with st.spinner("神經網路運算中... (啟動動態 L 班聯動與極簡演算)"):
            
            shift_consistency_weight = 500  
            anti_frag_weight = 200          
            senior_per_shift_weight = 50000 
            min_bonus_days = 15

            model = cp_model.CpModel()
            work = {}
            first_wd, num_days = calendar.monthrange(year, month)
            for n in active_staff:
                for d in range(1, num_days+1):
                    for s in range(len(SHIFTS)):
                        work[(n,d,s)] = model.NewBoolVar(f'w_{n}_{d}_{s}')
                    model.Add(sum(work[(n,d,s)] for s in range(len(SHIFTS))) == 1)

            fragmentation_penalties, shift_changes, streak_penalties = [], [], []

            for n in active_staff:
                user_shifts = st.session_state.daily_shifts.get(n, {})
                f_type = st.session_state.fixed.get(n, "")
                
                p_set = staff_settings.get(n, {})
                p_hard_max = p_set.get('max_w', 5)
                p_max_off = p_set.get('max_o', 4)
                p_soft_max = max(1, p_hard_max - 1) 

                for d, s_val in user_shifts.items():
                    if s_val in SHIFTS: model.Add(work[(n, d, SHIFTS.index(s_val))] == 1)
                    elif s_val == 'D/E': model.Add(sum(work[(n, d, i)] for i in [1, 2, 4, 5]) == 1)
                    elif s_val == 'E/4-8': model.Add(sum(work[(n, d, i)] for i in [2, 5]) == 1)
                    elif s_val == '勿N': model.Add(sum(work[(n, d, i)] for i in [1, 2, 4, 5, 6, 7, 10, 11, 12]) == 1)
                    elif s_val == '勿D': model.Add(sum(work[(n, d, i)] for i in [2, 3, 4, 5, 7, 12, 13]) == 1)
                    elif s_val == '勿E': model.Add(sum(work[(n, d, i)] for i in [1, 3, 6, 10, 11, 13]) == 1)
                
                for d in range(1, num_days+1):
                    manual_shift = user_shifts.get(d)
                    if manual_shift != 'M': model.Add(work[(n, d, SHIFTS.index('M'))] == 0)
                    if manual_shift != '公': model.Add(work[(n, d, SHIFTS.index('公'))] == 0)
                    if manual_shift not in ['支-D', '支-E', '支-N']:
                        model.Add(work[(n, d, SHIFTS.index('支-D'))] == 0)
                        model.Add(work[(n, d, SHIFTS.index('支-E'))] == 0)
                        model.Add(work[(n, d, SHIFTS.index('支-N'))] == 0)
                    if n in heme_staff and manual_shift not in ['12-8', '1-8', 'D/E', 'E/4-8', '勿N', '勿D', '勿E']:
                        model.Add(work[(n, d, SHIFTS.index('12-8'))] == 0)
                        model.Add(work[(n, d, SHIFTS.index('1-8'))] == 0)
                    if n in pall_staff and manual_shift != '8-12':
                        model.Add(work[(n, d, SHIFTS.index('8-12'))] == 0)

                last_shift = st.session_state.prev_status.get(n, {}).get('shift', 'Off')
                if 1 not in user_shifts:
                    if last_shift in ['E', '支-E']:
                        for s in [1, 6, 8, 9, 10]: model.Add(work[(n, 1, s)] == 0)
                    elif last_shift in ['D', 'L', '支-D']:
                        model.Add(work[(n, 1, 3)] == 0) 
                    elif last_shift in ['N', '支-N']: 
                        for s in [1, 6, 8, 9, 10]: model.Add(work[(n, 1, s)] == 0)

                if "白" in f_type and "新" not in f_type:
                    for d in range(1, num_days+1): 
                        if d not in user_shifts:
                            for s_idx in [2, 3, 4, 5, 6, 7]: model.Add(work[(n,d,s_idx)]==0) 
                elif "小" in f_type and "混合" not in f_type:
                    for d in range(1, num_days+1): 
                        if d not in user_shifts:
                            for s_idx in [1, 3, 6, 8, 9, 10]: model.Add(work[(n,d,s_idx)]==0) 
                elif "大" in f_type and "混合" not in f_type:
                    for d in range(1, num_days+1): 
                        if d not in user_shifts:
                            for s_idx in [1, 2, 4, 5, 6, 7, 8, 9, 10]: model.Add(work[(n,d,s_idx)]==0) 
                elif "新" in f_type:
                    for d in range(1, num_days+1):
                        if d not in user_shifts:
                            for s_idx in [2, 3, 4, 5, 6, 7, 8, 9, 10]: model.Add(work[(n,d,s_idx)]==0)
                elif "前D後E" in f_type:
                    mid_day = num_days // 2 
                    for d in range(1, num_days+1):
                        if d not in user_shifts:
                            if d <= mid_day:
                                for s_idx in [2, 3, 4, 5, 7, 8, 9, 12, 13]: model.Add(work[(n,d,s_idx)]==0)
                            else:
                                for s_idx in [1, 3, 6, 8, 9, 10, 11, 13]: model.Add(work[(n,d,s_idx)]==0)
                elif "混合 (D+E)" in f_type:
                    for d in range(1, num_days+1):
                        if d not in user_shifts: model.Add(work[(n,d,3)]==0); model.Add(work[(n,d,13)]==0)
                elif "混合 (E+N)" in f_type:
                    for d in range(1, num_days+1):
                        if d not in user_shifts: model.Add(work[(n,d,1)]==0); model.Add(work[(n,d,10)]==0); model.Add(work[(n,d,11)]==0)
                elif "混合 (D+N)" in f_type:
                    for d in range(1, num_days+1):
                        if d not in user_shifts: model.Add(work[(n,d,2)]==0); model.Add(work[(n,d,4)]==0); model.Add(work[(n,d,5)]==0); model.Add(work[(n,d,12)]==0)

                for d in range(1, num_days):
                    if d in user_shifts and (d+1) in user_shifts and user_shifts[d] not in ['D/E', 'E/4-8', '勿N', '勿D', '勿E'] and user_shifts[d+1] not in ['D/E', 'E/4-8', '勿N', '勿D', '勿E']: 
                        continue 
                    for day_shift in [1, 6, 8, 9, 10]: 
                        model.Add(work[(n, d, 2)] + work[(n, d+1, day_shift)] <= 1)
                        model.Add(work[(n, d, 12)] + work[(n, d+1, day_shift)] <= 1)
                        model.Add(work[(n, d, 3)] + work[(n, d+1, day_shift)] <= 1)
                        model.Add(work[(n, d, 13)] + work[(n, d+1, day_shift)] <= 1)
                    for prev_shift in [1, 2, 4, 5, 6, 7, 8, 9, 10, 11, 12]:
                        model.Add(work[(n, d, prev_shift)] + work[(n, d+1, 3)] <= 1)
                        model.Add(work[(n, d, prev_shift)] + work[(n, d+1, 13)] <= 1)

                for d in range(1, num_days):
                    for s1 in range(1, len(SHIFTS)):
                        for s2 in range(1, len(SHIFTS)):
                            if s1 != s2 and not (s1 in [1, 10] and s2 in [1, 10]):
                                change_var = model.NewBoolVar(f'sc_{n}_{d}_{s1}_{s2}')
                                model.Add(change_var >= work[(n, d, s1)] + work[(n, d+1, s2)] - 1)
                                shift_changes.append(change_var)

                window_size = p_hard_max + 1
                for d in range(1, num_days - window_size + 2):
                    manual_violation = True
                    for k in range(window_size):
                        if (d+k) not in user_shifts or user_shifts[d+k] == 'Off':
                            manual_violation = False
                            break
                    if not manual_violation:
                        model.Add(sum(work[(n, d+k, 0)] for k in range(window_size)) >= 1)

                prev_streak = st.session_state.prev_streak.get(n, 0)
                if prev_streak > 0:
                    limit = p_hard_max - prev_streak
                    window_end = max(1, limit + 1) 
                    window_end = min(window_end, num_days)
                    manual_violation = True
                    for k in range(1, window_end + 1):
                        if user_shifts.get(k) == 'Off' or k not in user_shifts:
                            manual_violation = False
                            break
                    if not manual_violation:
                        model.Add(sum(work[(n, k, 0)] for k in range(1, window_end + 1)) >= 1)

                off_window = p_max_off + 1
                if off_window <= num_days:
                    for d in range(1, num_days - off_window + 2):
                        manual_off_count = sum(1 for k in range(off_window) if user_shifts.get(d+k) == 'Off')
                        if manual_off_count < off_window: 
                            model.Add(sum(work[(n, d+k, 0)] for k in range(off_window)) <= p_max_off)

                if p_soft_max < p_hard_max:
                    soft_window = p_soft_max + 1
                    for d in range(1, num_days - soft_window + 2):
                        pen = model.NewBoolVar(f'streak_pen_{n}_{d}')
                        model.AddBoolOr([work[(n, d+k, 0)] for k in range(soft_window)] + [pen])
                        streak_penalties.append(pen)
                        
                    if prev_streak > 0:
                        k_days = p_soft_max - prev_streak + 1
                        if 1 <= k_days <= num_days:
                            pen = model.NewBoolVar(f'prev_streak_pen_{n}')
                            model.AddBoolOr([work[(n, k, 0)] for k in range(1, k_days + 1)] + [pen])
                            streak_penalties.append(pen)
                        elif k_days <= 0:
                            pen = model.NewBoolVar(f'prev_streak_pen_{n}')
                            model.AddBoolOr([work[(n, 1, 0)], pen])
                            streak_penalties.append(pen)

                allowed_bonus = []
                if "白" in f_type and "新" not in f_type: allowed_bonus = [1, 10, 11]
                elif "固定小" in f_type: allowed_bonus = [2, 4, 5, 7, 12] 
                elif "固定大" in f_type: allowed_bonus = [3, 13]
                elif "新" in f_type: allowed_bonus = [1, 10, 11] 
                elif "前D後E" in f_type: allowed_bonus = [1, 2, 4, 5, 7, 10, 11, 12]
                
                if allowed_bonus:
                    max_possible = 0
                    for d in range(1, num_days+1):
                        s_v = user_shifts.get(d)
                        if s_v is None or s_v in ['D/E', 'E/4-8', '勿N', '勿D', '勿E']:
                            max_possible += 1
                        elif s_v in SHIFTS and SHIFTS.index(s_v) in allowed_bonus:
                            max_possible += 1
                    target = min(min_bonus_days, max_possible)
                    if target > 0: model.Add(sum(work[(n,d,s)] for d in range(1, num_days+1) for s in allowed_bonus) >= target)

                W = []
                W.append(0 if last_shift == 'Off' else 1) 
                for d in range(1, num_days+1):
                    w_d = model.NewBoolVar(f'W_{n}_{d}')
                    model.Add(w_d == sum(work[(n, d, s)] for s in range(1, len(SHIFTS))))
                    W.append(w_d)
                
                w_last = model.NewBoolVar(f'W_{n}_last')
                model.Add(w_last == W[-1])
                W.append(w_last)
                
                for d in range(1, num_days+1):
                    iso_off = model.NewBoolVar(f'iso_off_{n}_{d}')
                    model.Add(iso_off >= W[d-1] - W[d] + W[d+1] - 1)
                    fragmentation_penalties.append(iso_off)
                    if not allow_iso_work:
                        iso_work = model.NewBoolVar(f'iso_work_{n}_{d}')
                        model.Add(iso_work >= -W[d-1] + W[d] - W[d+1])
                        fragmentation_penalties.append(iso_work)

            max_48_var = model.NewIntVar(0, 31, 'max_48')
            for n in active_staff:
                n_48_count = sum(work[(n, d, 5)] for d in range(1, num_days+1))
                model.Add(max_48_var >= n_48_count)

            if newbie_list:
                e_shifts = [2, 4, 5, 12]
                n_shifts = [3, 13]
                for d in range(1, num_days+1):
                    model.Add(sum(work[(n, d, s_idx)] for n in newbie_list if n in active_staff for s_idx in e_shifts) <= 1)
                    model.Add(sum(work[(n, d, s_idx)] for n in newbie_list if n in active_staff for s_idx in n_shifts) <= 1)

            shortfall_vars = []
            surplus_vars = [] 
            
            def get_dynamic_demands(staff_list, newbies_in_unit, day_d, b_d, b_e, b_n, b_48, b_128, b_812):
                if not newbies_in_unit: return b_d, b_e, b_n, b_48, b_128, b_812
                rookie_e_count = sum(work[(n, day_d, s)] for n in newbies_in_unit for s in [2, 12])
                rookie_n_count = sum(work[(n, day_d, s)] for n in newbies_in_unit for s in [3, 13])
                rookie_total = rookie_e_count + rookie_n_count
                dyn_e = model.NewIntVar(0, 30, f'dyn_e_{id(staff_list)}_{day_d}')
                model.Add(dyn_e == b_e + rookie_e_count)
                dyn_n = model.NewIntVar(0, 30, f'dyn_n_{id(staff_list)}_{day_d}')
                model.Add(dyn_n == b_n + rookie_n_count)
                is_tr = model.NewBoolVar(f'is_tr_{id(staff_list)}_{day_d}')
                model.Add(rookie_total > 0).OnlyEnforceIf(is_tr)
                model.Add(rookie_total == 0).OnlyEnforceIf(is_tr.Not())
                dyn_48 = model.NewIntVar(0, 30, f'dyn_48_{id(staff_list)}_{day_d}')
                model.Add(dyn_48 == 0).OnlyEnforceIf(is_tr)
                model.Add(dyn_48 == b_48).OnlyEnforceIf(is_tr.Not())
                return b_d, dyn_e, dyn_n, dyn_48, b_128, b_812

            def add_exact_demand(staff_list, day, shift_indices, target_count):
                ub = max(30, target_count) if isinstance(target_count, int) else 30
                sf = model.NewIntVar(0, ub, f'sf_{day}_{shift_indices}_{id(staff_list)}')
                surp = model.NewIntVar(0, ub, f'surp_{day}_{shift_indices}_{id(staff_list)}')
                model.Add(sum(work[(n, day, s)] for n in staff_list for s in shift_indices) + sf - surp == target_count)
                shortfall_vars.append((day, sf))
                surplus_vars.append((day, surp))

            valid_leaders = list(set([n for n in heme_leaders if n in heme_staff] + [n for n in pall_leaders if n in pall_staff]))
            valid_n2 = list(set([n for n in heme_n2 if n in heme_staff] + [n for n in pall_n2 if n in pall_staff]))
            
            leader_shortfalls = []
            senior_shift_shortfalls = []
            idx_D_group = [1, 6, 10, 11] # D, 8-12, L, 支-D
            idx_E_group = [2, 4, 5, 7, 12] # E, 12-8, 4-8, 1-8, 支-E
            idx_N_group = [3, 13] # N, 支-N

            newbies_h = [n for n in newbie_list if n in heme_staff]
            newbies_p = [n for n in newbie_list if n in pall_staff]

            for d in range(1, num_days+1):
                wd = (first_wd + d - 1) % 7 
                is_holiday = (d in holiday_dates)
                is_weekday = (wd < 5) 
                
                if wd < 5 and not is_holiday: base_h_d, base_h_e, base_h_n, base_h_48, base_h_128, base_h_812 = h_wd_d, h_wd_e, h_wd_n, h_wd_48, 0, 0
                elif wd == 5 and not is_holiday: base_h_d, base_h_e, base_h_n, base_h_48, base_h_128, base_h_812 = h_sa_d, h_sa_e, h_sa_n, 0, 0, h_sa_812
                else: base_h_d, base_h_e, base_h_n, base_h_48, base_h_128, base_h_812 = h_su_d, h_su_e, h_su_n, 0, 0, 0

                manual_h_e = sum(1 for n in heme_staff if st.session_state.daily_shifts.get(n, {}).get(d) in ['E', '支-E'])
                manual_h_n = sum(1 for n in heme_staff if st.session_state.daily_shifts.get(n, {}).get(d) in ['N', '支-N'])
                if manual_h_e > base_h_e: base_h_e, base_h_48 = manual_h_e, 0
                if manual_h_n > base_h_n: base_h_n, base_h_48 = manual_h_n, 0

                h_d, h_e, h_n, h_48, h_128, h_812 = get_dynamic_demands(heme_staff, newbies_h, d, base_h_d, base_h_e, base_h_n, base_h_48, base_h_128, base_h_812)
                if base_h_d > 0: add_exact_demand(heme_staff, d, [1], h_d)
                add_exact_demand(heme_staff, d, [2], h_e)
                add_exact_demand(heme_staff, d, [3], h_n)
                if base_h_48 > 0: add_exact_demand(heme_staff, d, [5], h_48)
                if base_h_812 > 0: add_exact_demand(heme_staff, d, [6], h_812)

                if is_weekday and not is_holiday:
                    if wd == 4: base_p_d, base_p_e, base_p_n, base_p_48, base_p_128 = p_f_d, p_f_e, p_f_n, p_f_48, p_f_128
                    else:
                        if p_split_enable:
                            base_p_d = p_mth_d_1 if d < p_split_day else p_mth_d_2
                            base_p_e = p_mth_e_1 if d < p_split_day else p_mth_e_2
                            base_p_n = p_mth_n_1 if d < p_split_day else p_mth_n_2
                            base_p_48 = p_mth_48_1 if d < p_split_day else p_mth_48_2
                            base_p_128 = p_mth_128_1 if d < p_split_day else p_mth_128_2
                        else: base_p_d, base_p_e, base_p_n, base_p_48, base_p_128 = p_mth_d, p_mth_e, p_mth_n, p_mth_48, p_mth_128
                else: base_p_d, base_p_e, base_p_n, base_p_48, base_p_128 = p_we_d, p_we_e, p_we_n, 0, 0

                manual_p_e = sum(1 for n in pall_staff if st.session_state.daily_shifts.get(n, {}).get(d) in ['E', '支-E'])
                manual_p_n = sum(1 for n in pall_staff if st.session_state.daily_shifts.get(n, {}).get(d) in ['N', '支-N'])
                if manual_p_e > base_p_e: base_p_e, base_p_48 = manual_p_e, 0
                if manual_p_n > base_p_n: base_p_n, base_p_48 = manual_p_n, 0

                p_d, p_e, p_n, p_48, p_128, _ = get_dynamic_demands(pall_staff, newbies_p, d, base_p_d, base_p_e, base_p_n, base_p_48, base_p_128, 0)
                if base_p_d > 0: add_exact_demand(pall_staff, d, [1], p_d)
                add_exact_demand(pall_staff, d, [2], p_e)
                add_exact_demand(pall_staff, d, [3], p_n)
                if base_p_48 > 0: add_exact_demand(pall_staff, d, [5], p_48)
                if base_p_128 > 0: add_exact_demand(pall_staff, d, [4], p_128)

                # 🔥 動態阿長 L 班聯動規則 (週一至週五且非國定假日) 🔥
                hn_s = st.session_state.daily_shifts.get(hn_name, {}).get(d, '')
                if is_weekday and not is_holiday:
                    for n in active_staff:
                        if n not in valid_leaders and st.session_state.daily_shifts.get(n, {}).get(d) != 'L':
                            model.Add(work[(n, d, 10)] == 0)
                    manual_L = sum(1 for n in active_staff if st.session_state.daily_shifts.get(n, {}).get(d) == 'L')
                    
                    if hn_s in ['Off', 'M']:
                        # 阿長明確休假或行政 -> 強制鐵律必排 1 名同仁上 L
                        model.Add(sum(work[(n, d, 10)] for n in active_staff) <= max(1, manual_L))
                        model.Add(sum(work[(n, d, 10)] for n in valid_leaders) >= 1)
                    elif hn_s == 'L':
                        # 阿長親自排 L -> 同仁除非手動指定 L，否則不重複排 L
                        model.Add(sum(work[(n, d, 10)] for n in active_staff) == manual_L)
                    else:
                        # 阿長留白或排 D -> 盡量排同仁 L，若全休 10 天卡住則容許缺 L 並標示出來
                        model.Add(sum(work[(n, d, 10)] for n in active_staff) <= max(1, manual_L))
                        sf_l = model.NewIntVar(0, 1, f'sf_l_{d}')
                        model.Add(sum(work[(n, d, 10)] for n in valid_leaders) + sf_l >= 1)
                        leader_shortfalls.append((d, sf_l))
                else:
                    for n in active_staff:
                        if st.session_state.daily_shifts.get(n, {}).get(d) != 'L': model.Add(work[(n, d, 10)] == 0)

                hn_d = 1 if hn_s in ['D', 'L', '8-12', 'M', '公'] else 0
                hn_e = 1 if hn_s in ['E', '12-8', '4-8', '1-8'] else 0
                hn_n = 1 if hn_s in ['N'] else 0
                
                sf_sd = model.NewIntVar(0, 10, f'sf_sd_{d}')
                model.Add(sum(work[(n, d, s)] for n in valid_n2 for s in idx_D_group) + sf_sd >= (1 - hn_d))
                senior_shift_shortfalls.append(sf_sd)
                
                sf_se = model.NewIntVar(0, 10, f'sf_se_{d}')
                model.Add(sum(work[(n, d, s)] for n in valid_n2 for s in idx_E_group) + sf_se >= (1 - hn_e))
                senior_shift_shortfalls.append(sf_se)
                
                sf_sn = model.NewIntVar(0, 10, f'sf_sn_{d}')
                model.Add(sum(work[(n, d, s)] for n in valid_n2 for s in idx_N_group) + sf_sn >= (1 - hn_n))
                senior_shift_shortfalls.append(sf_sn)

            max_off_var = model.NewIntVar(0, 31, 'max_off')
            min_off_var = model.NewIntVar(0, 31, 'min_off')
            for n in active_staff:
                offs = sum(work[(n,d,0)] for d in range(1, num_days+1))
                preset_offs = sum(1 for d, s in st.session_state.daily_shifts.get(n, {}).items() if s == 'Off')
                personal_min_off = max(min_off_days, preset_offs)
                personal_max_off = max(max_off_days, preset_offs)
                model.Add(offs >= personal_min_off); model.Add(offs <= personal_max_off)
                model.Add(max_off_var >= offs); model.Add(min_off_var <= offs)
            
            fairness_gap = max_off_var - min_off_var
            excess_gap = model.NewIntVar(0, 31, 'excess_gap')
            model.Add(excess_gap >= fairness_gap - allowed_off_gap)

            total_offs = sum(work[(n,d,0)] for n in active_staff for d in range(1, num_days+1))
            
            model.Maximize(
                total_offs * 10 
                - sum(sf for d, sf in shortfall_vars) * 1000000 
                - sum(surp for d, surp in surplus_vars) * 8000 
                - sum(sf for d, sf in leader_shortfalls) * 500000
                - sum(senior_shift_shortfalls) * senior_per_shift_weight 
                - sum(shift_changes) * shift_consistency_weight 
                - sum(fragmentation_penalties) * anti_frag_weight 
                - sum(streak_penalties) * 800  
                - excess_gap * 1000  
                - fairness_gap * 5   
                - max_48_var * balance_48_weight 
            )

            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = 30
            status = solver.Solve(model)

            if status in [cp_model.OPTIMAL, cp_model.FEASIBLE]:
                shortfall_amount = int(sum(solver.Value(sf) for d, sf in shortfall_vars))
                surplus_amount = int(sum(solver.Value(surp) for d, surp in surplus_vars))
                daily_shortfalls = {d: (solver.Value(sf) > 0) for d, sf in shortfall_vars}
                
                missing_snr_d, missing_snr_e, missing_snr_n = [], [], []
                for d in range(1, num_days+1):
                    hn_s = st.session_state.daily_shifts.get(hn_name, {}).get(d, 'Off')
                    hn_d = 1 if hn_s in ['D', 'L', '8-12', 'M', '公'] else 0
                    hn_e = 1 if hn_s in ['E', '12-8', '4-8', '1-8'] else 0
                    hn_n = 1 if hn_s in ['N'] else 0
                    if sum(solver.Value(work[(n, d, s)]) for n in valid_n2 for s in idx_D_group) + hn_d == 0: missing_snr_d.append(str(d))
                    if sum(solver.Value(work[(n, d, s)]) for n in valid_n2 for s in idx_E_group) + hn_e == 0: missing_snr_e.append(str(d))
                    if sum(solver.Value(work[(n, d, s)]) for n in valid_n2 for s in idx_N_group) + hn_n == 0: missing_snr_n.append(str(d))
                
                unrescued_l, rescued_l = [], []
                missing_l_days = [d for d, sf in leader_shortfalls if solver.Value(sf) > 0]
                for d_day in missing_l_days:
                    hn_shift = st.session_state.daily_shifts.get(hn_name, {}).get(d_day, '')
                    if hn_shift == 'D': rescued_l.append(str(d_day))
                    else: unrescued_l.append(str(d_day))
                
                if unrescued_l: st.warning(f"⚠️ **待補 L 班日期 (阿長未排班日)：** {', '.join(unrescued_l)} 號（可請阿長補位或手動微調）")
                if rescued_l: st.info(f"💡 **提示**：{', '.join(rescued_l)} 號阿長排 D 班，可直接支援 L 班！")
                if missing_snr_d: st.warning(f"⚠️ **白班缺乏資深人員(N2+)：** {', '.join(missing_snr_d)} 號")
                if missing_snr_e: st.warning(f"⚠️ **小夜缺乏資深人員(N2+)：** {', '.join(missing_snr_e)} 號")
                if missing_snr_n: st.warning(f"⚠️ **大夜缺乏資深人員(N2+)：** {', '.join(missing_snr_n)} 號")
                
                if shortfall_amount > 0: st.error(f"🚨 嚴重警告！已達系統極限，仍有 {shortfall_amount} 個班次缺人。紅色標題日期為缺班日！")
                elif surplus_amount > 0: st.info(f"💡 班表出爐！本月有 {surplus_amount} 個班次多出人力。")
                elif not unrescued_l and not rescued_l and not missing_snr_d and not missing_snr_e and not missing_snr_n: st.success(f"✅ 完美報表產出！安全防護網已全數通過。請滑動下方表格預覽，或下載 Excel！")
                
                excel_data, ui_display_rows, ui_columns = [], [], ['組別', '姓名', '屬性']
                for d in range(1, num_days+1):
                    is_sf, is_ml = daily_shortfalls[d], (d in missing_l_days)
                    if is_sf and is_ml: ui_columns.append(f"<div style='background-color:#E26B0A; color:white; padding:4px; border-radius:4px;'>{d}<br>缺班+L</div>")
                    elif is_sf: ui_columns.append(f"<div style='background-color:#FFC7CE; color:#9C0006; padding:4px; border-radius:4px;'>{d}<br>缺班</div>")
                    elif is_ml: ui_columns.append(f"<div style='background-color:#FFEB9C; color:#9C5700; padding:4px; border-radius:4px;'>{d}<br>缺L</div>")
                    else: ui_columns.append(str(d))
                ui_columns.extend(['OFF', 'N', 'E'])
                
                date_row = ['姓名', '屬性', '上月', '天數'] + [f"{month}/{d}" for d in range(1, num_days+1)] + ['OFF', 'N', 'E', '包班']
                weekdays_map = {0: '一', 1: '二', 2: '三', 3: '四', 4: '五', 5: '六', 6: '日'}
                week_row = ['星期', '', '', ''] + [weekdays_map[calendar.weekday(year, month, d)] for d in range(1, num_days+1)] + ['', '', '', '']
                excel_data.extend([date_row, week_row])
                
                groups = [('🩸 【血腫組】', heme_staff, '血腫'), ('🕊️ 【安寧組】', pall_staff, '安寧'), ('👩‍⚕️ 【護理長】', [hn_name], '護理長')]
                global_n, global_d, global_e = [0.0]*num_days, [0.0]*num_days, [0.0]*num_days
                stats = {}
                
                for group_name, staff_list, short_name in groups:
                    excel_data.append([group_name] + [''] * (len(date_row) - 1))
                    grp_n, grp_d, grp_e = [0.0]*num_days, [0.0]*num_days, [0.0]*num_days
                    
                    for n in staff_list:
                        user_pre_shifts = st.session_state.daily_shifts.get(n, {})
                        row_shifts, display_row = [], []
                        for d_day_idx in range(num_days):
                            d = d_day_idx + 1
                            if n == hn_name: assigned = st.session_state.daily_shifts.get(n, {}).get(d, 'Off')
                            else:
                                assigned = 'Off'
                                for s in range(len(SHIFTS)):
                                    if solver.Value(work[(n,d,s)]) == 1:
                                        assigned = SHIFTS[s]
                                        break
                            row_shifts.append(assigned)
                            if d in user_pre_shifts or (n == hn_name and assigned != 'Off'): display_row.append(f"<span style='color:red; font-weight:bold;'>{assigned}</span>")
                            else: display_row.append(assigned)
                            
                            if n != hn_name:
                                if assigned == 'N': grp_n[d_day_idx] += 1; global_n[d_day_idx] += 1
                                elif assigned in ['D', 'L']: grp_d[d_day_idx] += 1; global_d[d_day_idx] += 1
                                elif assigned == '8-12': grp_d[d_day_idx] += 0.5; global_d[d_day_idx] += 0.5
                                elif assigned in ['E', '12-8']: grp_e[d_day_idx] += 1; global_e[d_day_idx] += 1
                                elif assigned in ['4-8', '1-8']: grp_e[d_day_idx] += 0.5; global_e[d_day_idx] += 0.5
                        
                        f_type = st.session_state.fixed.get(n, "無 (三班混合)")
                        ps = st.session_state.prev_status.get(n, {}).get('shift', 'Off')
                        streak = st.session_state.prev_streak.get(n, 0)
                        off_count = row_shifts.count('Off')
                        n_count = row_shifts.count('N') + row_shifts.count('支-N')
                        e_count = fmt_num(row_shifts.count('E') + row_shifts.count('12-8') + row_shifts.count('支-E') + 0.5*(row_shifts.count('4-8') + row_shifts.count('1-8')))
                        
                        b_count = 0
                        if "白" in f_type and "新" not in f_type: b_count = row_shifts.count('D') + row_shifts.count('L') + 0.5 * row_shifts.count('8-12') + row_shifts.count('支-D')
                        elif "固定小" in f_type: b_count = row_shifts.count('E') + row_shifts.count('12-8') + 0.5 * (row_shifts.count('4-8') + row_shifts.count('1-8')) + row_shifts.count('支-E')
                        elif "固定大" in f_type: b_count = row_shifts.count('N') + row_shifts.count('支-N')
                        elif "新" in f_type: b_count = row_shifts.count('D') + row_shifts.count('L') + 0.5 * row_shifts.count('8-12') + row_shifts.count('支-D')
                        elif "前D後E" in f_type: b_count = row_shifts.count('D') + row_shifts.count('L') + 0.5 * row_shifts.count('8-12') + row_shifts.count('支-D') + row_shifts.count('E') + row_shifts.count('12-8') + 0.5 * (row_shifts.count('4-8') + row_shifts.count('1-8')) + row_shifts.count('支-E')
                        b_str = fmt_num(b_count) if (b_count > 0 or f_type != "無 (三班混合)") else '-'
                        
                        excel_data.append([n, f_type, ps, streak] + row_shifts + [off_count, n_count, e_count, b_str])
                        ui_display_rows.append([short_name, n, f_type] + display_row + [off_count, n_count, e_count])
                        stats[n] = {
                            '休假(Off)': off_count, '📍包班/新白': b_str, '白(D)': row_shifts.count('D'),
                            '👑 Leader(L)': row_shifts.count('L'), '小(E)': row_shifts.count('E'), '大(N)': row_shifts.count('N'),
                            '12-8': row_shifts.count('12-8'), '8-12 (0.5)': row_shifts.count('8-12'), '4-8 (0.5)': row_shifts.count('4-8'),
                            '行政(M)': row_shifts.count('M'), '公假': row_shifts.count('公'),
                            '支-D': row_shifts.count('支-D'), '支-E': row_shifts.count('支-E'), '支-N': row_shifts.count('支-N')
                        }
                    if short_name != '護理長':
                        excel_data.append([f'{short_name}-N小計', '', '', ''] + [fmt_num(x) for x in grp_n] + ['', '', '', ''])
                        excel_data.append([f'{short_name}-D小計', '', '', ''] + [fmt_num(x) for x in grp_d] + ['', '', '', ''])
                        excel_data.append([f'{short_name}-E小計', '', '', ''] + [fmt_num(x) for x in grp_e] + ['', '', '', ''])

                excel_data.append([''] * len(date_row))
                excel_data.append(['全站總計 N', '', '', ''] + [fmt_num(x) for x in global_n] + ['', '', '', ''])
                excel_data.append(['全站總計 D', '', '', ''] + [fmt_num(x) for x in global_d] + ['', '', '', ''])
                excel_data.append(['全站總計 E', '', '', ''] + [fmt_num(x) for x in global_e] + ['', '', '', ''])
                
                st.markdown("### 📊 排班結果總覽 (可左右滑動)")
                st.markdown(pd.DataFrame(ui_display_rows, columns=ui_columns).to_html(escape=False), unsafe_allow_html=True)
                st.write("---"); st.write("### 📊 本月各班別總計")
                st.dataframe(pd.DataFrame(stats).T)
                
                output = io.BytesIO()
                with pd.ExcelWriter(output, engine='xlsxwriter') as writer: 
                    pd.DataFrame(excel_data).to_excel(writer, sheet_name='總表', header=False, index=False)
                    ws_main, workbook = writer.sheets['總表'], writer.book
                    b_fmt = workbook.add_format({'align': 'center', 'valign': 'vcenter'})
                    w_fmt = workbook.add_format({'bg_color': '#FFF2CC', 'align': 'center', 'valign': 'vcenter'})
                    r_fmt = workbook.add_format({'font_color': 'red', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    rw_fmt = workbook.add_format({'bg_color': '#FFF2CC', 'font_color': 'red', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    h_fmt = workbook.add_format({'bold': True, 'bg_color': '#D9E1F2', 'align': 'center', 'valign': 'vcenter'})
                    s_fmt = workbook.add_format({'bold': True, 'align': 'center', 'valign': 'vcenter', 'bg_color': '#E2EFDA'})
                    sec_fmt = workbook.add_format({'bg_color': '#DDEBF7', 'bold': True, 'align': 'left', 'valign': 'vcenter', 'font_color': '#2F75B5'})
                    sh_fmt = workbook.add_format({'bg_color': '#EAEAEA', 'bold': True, 'align': 'left', 'valign': 'vcenter', 'font_color': '#333333'})
                    sn_fmt = workbook.add_format({'bg_color': '#EAEAEA', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    sw_fmt = workbook.add_format({'bg_color': '#DFD6A3', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    sf_fmt = workbook.add_format({'bg_color': '#FFC7CE', 'font_color': '#9C0006', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    ml_fmt = workbook.add_format({'bg_color': '#FFEB9C', 'font_color': '#9C5700', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    both_fmt = workbook.add_format({'bg_color': '#E26B0A', 'font_color': 'white', 'bold': True, 'align': 'center', 'valign': 'vcenter'})
                    
                    ws_main.set_column(0, 0, 16); ws_main.set_column(1, 1, 12); ws_main.set_column(2, 3, 6); ws_main.set_column(4, 3+num_days, 6) 
                    for r_idx, row_data in enumerate(excel_data):
                        if r_idx < 2: 
                            for c_idx, val in enumerate(row_data):
                                if 4 <= c_idx < 4 + num_days:
                                    d = c_idx - 3
                                    is_sf, is_ml = daily_shortfalls[d], (d in missing_l_days)
                                    if is_sf and is_ml: ws_main.write(r_idx, c_idx, val, both_fmt)
                                    elif is_sf: ws_main.write(r_idx, c_idx, val, sf_fmt)
                                    elif is_ml: ws_main.write(r_idx, c_idx, val, ml_fmt)
                                    else: ws_main.write(r_idx, c_idx, val, h_fmt)
                                else: ws_main.write(r_idx, c_idx, val, h_fmt)
                            continue
                        name = row_data[0]
                        if name in ['🩸 【血腫組】', '🕊️ 【安寧組】', '👩‍⚕️ 【護理長】']: ws_main.merge_range(r_idx, 0, r_idx, len(row_data)-1, name, sec_fmt); continue
                        if '全站總計' in name:
                            for c_idx, val in enumerate(row_data): ws_main.write(r_idx, c_idx, val, h_fmt)
                            continue
                        if '小計' in name:
                            for c_idx, val in enumerate(row_data):
                                if c_idx == 0: ws_main.write(r_idx, c_idx, val, sh_fmt)
                                elif 4 <= c_idx < 4 + num_days: ws_main.write(r_idx, c_idx, val, sw_fmt if calendar.weekday(year, month, c_idx - 3) >= 5 else sn_fmt)
                                else: ws_main.write(r_idx, c_idx, val, sn_fmt)
                            continue
                        if name == '': continue
                        for c_idx, val in enumerate(row_data):
                            if 4 <= c_idx < 4 + num_days:
                                d = c_idx - 3; wd = calendar.weekday(year, month, d)
                                is_pre = (name == hn_name and st.session_state.daily_shifts.get(name, {}).get(d)) or (name != hn_name and d in st.session_state.daily_shifts.get(name, {}))
                                fmt = (rw_fmt if is_pre else w_fmt) if wd >= 5 else (r_fmt if is_pre else b_fmt)
                                ws_main.write(r_idx, c_idx, val, fmt)
                            elif c_idx >= 4 + num_days: ws_main.write(r_idx, c_idx, val, s_fmt) 
                            else: ws_main.write(r_idx, c_idx, val, b_fmt)
                    ws_main.freeze_panes(2, 4)
                st.download_button("📥 下載嚴格邏輯版 Excel (純淨總表)", output.getvalue(), f"{year}年{month}月_排班表.xlsx", type="primary", use_container_width=True)
            else: st.error("❌ 無解！(跨月防護或休假天數限制導致衝突，請嘗試放寬休假天數，或將部分固定班改為混合班)")
