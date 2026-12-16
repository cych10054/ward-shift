"""智慧護理排班系統 v6.9 — Excel 上傳為主，網頁只負責運算。

流程: 下載公版 -> Excel 填預班/設定 -> 上傳 -> 排班 -> 下載班表。
狀態存在 session + 可下載設定包，重跑/換電腦不用重新點選。
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import streamlit as st

from roster_core import (RosterInput, default_input, export_workbook,
                         fairness_table, make_template, parse_workbook,
                         solve, validate)

st.set_page_config(page_title='護理排班系統 v6.9', layout='wide')
st.title('🏥 智慧護理排班系統 v6.9（Excel 為主）')
st.caption('血腫/安寧分開排、僅 L 共用；支班僅中央手動指派；N 接 E 軟性保護不硬擋。')

if 'inp' not in st.session_state:
    st.session_state.inp = None
if 'result' not in st.session_state:
    st.session_state.result = None

with st.sidebar:
    st.header('⚙️ 控制台')
    year = st.number_input('年份', 2025, 2035, 2027)
    month = st.number_input('月份', 1, 12, 1)
    holidays_text = st.text_input('國定假日（逗號分隔日期）', '1')
    holidays = [int(x) for x in holidays_text.replace('，', ',').split(',') if x.strip().isdigit()]

    st.subheader('1. 下載公版')
    template_inp = st.session_state.inp or default_input(int(year), int(month), holidays)
    st.download_button('📥 下載 Excel 公版（含人員/人力/規則/帳本/訓練）',
                       make_template(template_inp),
                       f'{int(year)}年{int(month)}月_排班公版.xlsx',
                       type='primary', use_container_width=True)

    st.subheader('2. 上傳填好的公版')
    uploaded = st.file_uploader('上傳 Excel', type=['xlsx'], label_visibility='collapsed')
    if uploaded is not None and st.button('🚀 匯入（只解析一次）', use_container_width=True):
        try:
            inp = parse_workbook(uploaded.getvalue(), int(year), int(month))
            st.session_state.inp = inp
            st.session_state.result = None
            st.success(f'✅ 匯入成功：{len(inp.staff)} 人，應休 {inp.required_off()} 天')
            if inp.unknown_cells:
                st.warning('⚠️ 無法辨識的格子（未匯入）：' + '、'.join(inp.unknown_cells))
        except Exception as e:
            st.error(f'匯入失敗：{e}')

    st.subheader('設定包（防重跑遺失）')
    if st.session_state.inp is not None:
        st.download_button('📦 下載設定包 JSON', st.session_state.inp.to_json(),
                           '排班設定包.json', use_container_width=True)
    bundle = st.file_uploader('上傳設定包 JSON', type=['json'], key='bundle',
                              label_visibility='collapsed')
    if bundle is not None and st.button('還原設定包', use_container_width=True):
        st.session_state.inp = RosterInput.from_json(bundle.getvalue().decode('utf-8'))
        st.session_state.result = None
        st.success('✅ 設定已還原，不用重新填')

inp = st.session_state.inp
if inp is None:
    st.info('先下載公版，在 Excel 填好預班表後上傳。預班可填 Off①、Off②、ACLS、上課、勿D/E/N、D/E、E/4-8 等。')
    st.stop()

st.write(f'**{inp.year} 年 {inp.month} 月**｜人員 {len(inp.staff)} 人｜應休 {inp.required_off()} 天｜'
         f'國定假日 {sorted(inp.holidays) or "無"}｜訓練 {inp.training or "無"}')

col1, col2 = st.columns(2)
with col1:
    if st.button('🚀 啟動排班', type='primary', use_container_width=True):
        with st.spinner(f'運算中（最多 {inp.rules["solve_seconds"]} 秒）...'):
            result = solve(inp)
        st.session_state.result = result
        if result['roster'] is None:
            st.error(f'❌ 無解（{result["status"]}）：請放寬休假或檢查預班衝突')
with col2:
    check_file = st.file_uploader('阿長微調後上傳班表，只檢查不重排', type=['xlsx'],
                                  key='check', label_visibility='collapsed')
    if check_file is not None and st.button('🔍 只檢查硬規則', use_container_width=True):
        import io as _io
        import pandas as _pd
        df = _pd.read_excel(_io.BytesIO(check_file.getvalue()), sheet_name='班表', dtype=str).fillna('')
        roster = {}
        for _, r in df.iterrows():
            roster[str(r['姓名']).strip()] = [str(r.get(str(d), 'Off')).strip() or 'Off'
                                              for d in range(1, inp.num_days + 1)]
        problems = validate(inp, roster)
        if problems:
            st.error('⚠️ 發現 ' + str(len(problems)) + ' 個問題：')
            for p in problems:
                st.write('- ' + p)
        else:
            st.success('✅ 硬規則全數通過')

result = st.session_state.result
if result and result.get('roster'):
    st.success(f'求解狀態：{result["status"]}'
               + ('（可行解，不保證最公平）' if result['status'] == 'FEASIBLE' else '（已證明最佳）'))
    if result.get('shortfalls'):
        st.error('🚨 缺班：' + '、'.join(f'{d}日{g}{sh}缺{v}' for g, d, sh, v in result['shortfalls']))
    if result.get('unmet'):
        st.warning('⚠️ 未實現預班：' + '、'.join(f'{n} {d}日{c}' for n, d, c in result['unmet']))
    problems = validate(inp, result['roster'])
    if problems:
        st.warning('獨立檢查提醒：')
        for p in problems[:30]:
            st.write('- ' + p)
    else:
        st.info('✅ 獨立檢查：人力、資深覆蓋、時差、連上、4-8 資格全數通過')

    rows = []
    for s in inp.staff:
        row = {'組別': s['group'], '姓名': s['name'], '屬性': s['attr']}
        for d in range(1, inp.num_days + 1):
            row[str(d)] = result['roster'][s['name']][d - 1]
        rows.append(row)
    import pandas as pd
    st.markdown('### 📊 班表')
    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
    st.markdown('### ⚖️ 公平性檢查')
    st.dataframe(fairness_table(inp, result['roster']), use_container_width=True, hide_index=True)
    st.download_button('📥 下載班表 Excel（班表/公平性/未實現/下月帳本）',
                       export_workbook(inp, result),
                       f'{inp.year}年{inp.month}月_排班表_v69.xlsx',
                       type='primary', use_container_width=True)
