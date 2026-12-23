"""護理排班核心 v6.9 — Excel 為唯一真相來源。

規則（依現場修正）:
- 血腫 / 安寧分開排，只有 L 共用；支-D/支-E/支-N 僅中央手動指派，系統不自動排。
- N/E 後隔天不可接早班類；早班類後隔天不可接 N（硬規則，含跨月）。
- N 接 E 不硬擋（人力不足），只加軟性罰分；連續大夜上限 4。
- D 與 8-12、E 與 4-8 為同一班別類別（4 小時 vs 8 小時），跳班只算大類。
- 4-8 僅固定 E 與綜合班人員可上，兩組分開平衡，含上月帳本。
- 手排鎖死：手填的每一格（Off①②、ACLS、上課、指定班、支班）都不准改，系統只填空白；鎖死造成的人力缺口會列缺額，不偷改手排。
- ACLS / 上課算休假，保留標籤。
- 訓練為連續區塊，同組資深同班別，大夜訓練前一天 Off、不折抵；小夜訓練：血腫2個小夜可代替4-8，安寧維持2小夜+1個4-8（訓練額外跟學姊）。
- 只有 Off 接 N（N 是連上第一個班），N 不接 D。
- 休假依當月可休天數（週末+國定假日，1月11天），週日 D 分散給白班與綜合人員。
"""
from __future__ import annotations

import calendar
import copy as _copy
import io
import json
import os
from collections import Counter, defaultdict
from datetime import datetime

import pandas as pd
import streamlit as st
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from ortools.sat.python import cp_model

SHIFTS = ['Off', 'D', 'E', 'N', '12-8', '4-8', '8-12', '1-8', 'M', '公', 'L',
          '支-D', '支-E', '支-N']
IDX = {s: i for i, s in enumerate(SHIFTS)}
CAT = {'D': 'D', '8-12': 'D', 'L': 'D', '支-D': 'D', 'M': 'D', '公': 'D',
       'E': 'E', '12-8': 'E', '4-8': 'E', '1-8': 'E', '支-E': 'E',
       'N': 'N', '支-N': 'N'}
WISH_WEIGHT = {'Off1': 20000, 'Off2': 8000, 'Off': 3000, 'ACLS': 20000, '上課': 20000}
REST_LABELS = set(WISH_WEIGHT)

# 預設名單僅供介面初始值；每月班別以 Excel 上傳的「屬性」欄為準，會覆蓋這裡
DEFAULT_STAFF = [
    # 組別, 姓名, Leader, 資深, 屬性
    ('血腫', '血腫-蔡O樺', True, True, '固定大 (N)'),
    ('血腫', '血腫-吳O茹', True, True, '綜合 (D+E)'),
    ('血腫', '血腫-張O葳', True, True, '固定小 (E)'),
    ('血腫', '血腫-葉O菁', False, True, '固定白 (D)'),
    ('血腫', '血腫-蔡O蓁', False, True, '綜合 (D+E)'),
    ('血腫', '血腫-呂O岑', False, False, '固定白 (D)'),
    ('血腫', '血腫-洪O蔚', False, False, '綜合 (D+E)'),
    ('安寧', '安寧-龔O如', True, True, '固定小 (E)'),
    ('安寧', '安寧-葉O敏', True, True, '綜合 (D+E)'),
    ('安寧', '安寧-潘O菁', True, True, '固定白 (D)'),
    ('安寧', '安寧-張O嘉', True, True, '固定大 (N)'),
    ('安寧', '安寧-沈O叡', False, True, '固定白 (D)'),
    ('安寧', '安寧-許O禎', False, True, '固定小 (E)'),
    ('安寧', '安寧-吳O萍', False, True, '綜合 (D+E)'),
    ('安寧', '安寧-劉O君', False, True, '固定小 (E)'),
    ('安寧', '安寧-鐘O淇', False, False, '固定白 (D)'),
    ('安寧', '安寧-洪O安', False, False, '固定大 (N)'),
    ('安寧', '安寧-陳O柔', False, False, '固定白 (D)'),
    ('安寧', '安寧-黃O柔', False, False, '綜合 (D+E)'),
    ('安寧', '安寧-李O軒', False, False, '固定大 (N)'),
    ('安寧', '安寧-徐O婷', False, False, '新人訓練 (不排班)'),
    ('護理長', '護理長-林O穎', True, True, '綜合 (D+E)'),
]

DEFAULT_DEMAND = {
    # (組別, 日型) -> {班別: 人數}; 日型: 平日/週六/週日假日; 安寧平日含週五
    ('血腫', '平日'): {'D': 2, 'E': 1, 'N': 1, '4-8': 1},
    ('血腫', '週六'): {'D': 1, 'E': 1, 'N': 1, '8-12': 1},
    ('血腫', '週日假日'): {'D': 1, 'E': 1, 'N': 1},
    ('安寧', '平日'): {'D': 4, 'E': 2, 'N': 2, '4-8': 1, '12-8': 0},
    ('安寧', '週六'): {'D': 3, 'E': 2, 'N': 2},
    ('安寧', '週日假日'): {'D': 3, 'E': 2, 'N': 2},
}

DEFAULT_RULES = {
    'solve_seconds': 180,
    'max_consecutive_night': 4,
    'fixed_min_days': 15,
    'allowed_off_gap': 4,
    'senior_scope': 'combined',  # combined=兩組合併(原v6.7) / group=各組各班別
    'weights': {
        'shortfall': 1000000, 'senior': 50000, 'leader_missing': 200000,
        'streak': 3000, 'fragmentation': 1500, 'n_to_e': 800,
        'dev_48': 600, 'weekend_dev': 500, 'category_change': 300,
        'off_gap': 1000, 'off_dev': 3000, 'l_dev': 600, 'surplus': 60000,
    },
}


def normalize_cell(val):
    v = str(val).strip().upper().replace(' ', '')
    if v in ('', 'NAN', 'NONE'):
        return ''
    if v in ('OFF①', 'OFF1', '休①'):
        return 'Off1'
    if v in ('OFF②', 'OFF2', '休②'):
        return 'Off2'
    if v == 'ACLS':
        return 'ACLS'
    if v in ('上課', '課程'):
        return '上課'
    if v in ('OFF', '休', 'O', '0', 'OF'):
        return 'Off'
    aliases = {
        '48': '4-8', '18': '1-8', '128': '12-8', '812': '8-12',
        'ND': '支-D', 'ND-E': '支-E', 'NDE': '支-E', 'ND-D': '支-D',
        'NDD': '支-D', 'ND-N': '支-N', 'NDN': '支-N',
        '行政': 'M', '公假': '公', 'LEADER': 'L',
        '支D': '支-D', '支E': '支-E', '支N': '支-N',
        'DE': 'D/E', 'E/48': 'E/4-8',
        '不N': '勿N', '不D': '勿D', '不E': '勿E'
    }
    return aliases.get(v, v)


def normalize_attr(val):
    """屬性只分五種：固定白(D)/固定小(E)/固定大(N)/綜合(D+E)/新人(純白)。
    大夜人員先決定，綜合班只上白班小夜（手排 N 訓練仍可覆蓋）。"""
    v = str(val).strip().upper()
    if '不排班' in v or '訓練中' in v or v == '新人':
        return '新人訓練 (不排班)'  # Excel屬性寫「新人」=訓練中先不排班、不計人力
    if '純白' in v:
        return '新人 (純白班)'
    if v in ('D', '白', '固定白', '固定白 (D)'):
        return '固定白 (D)'
    if v in ('E', '小', '固定小', '固定小 (E)'):
        return '固定小 (E)'
    if v in ('N', '大', '固定大', '固定大 (N)'):
        return '固定大 (N)'
    return '綜合 (D+E)'


def can_48(attr):
    """4-8 僅固定小與綜合班可上。"""
    return any(x in attr for x in ('固定小', '綜合', '混合', '三班', '綜'))


def allowed_categories(attr, day, num_days):
    if '新人' in attr or '固定白' in attr:
        return {'D'}
    if '固定小' in attr:
        return {'E'}
    if '固定大' in attr:
        return {'N'}
    return {'D', 'E'}  # 綜合班只上白班小夜


def day_type(year, month, d, holidays):
    wd = calendar.weekday(year, month, d)
    if d in holidays or wd == 6:
        return '週日假日'
    if wd == 5:
        return '週六'
    return '平日'


class RosterInput:
    def __init__(self, year, month, holidays=None):
        self.year, self.month = year, month
        self.num_days = calendar.monthrange(year, month)[1]
        self.holidays = set(holidays or [])
        self.staff = []          # dict: group,name,leader,senior,attr,max_w,max_o,prev,prev_streak
        self.requests = {}       # name -> {day: code}
        self.demand = {k: dict(v) for k, v in DEFAULT_DEMAND.items()}
        self.rules = json.loads(json.dumps(DEFAULT_RULES))
        self.ledger = {}         # name -> {'prev_48':int,'prev_weekend_work':int,'prev_l':int}
        self.training = []       # dict: name, shift, days, consecutive
        self.demand_by_day = {}  # UI 每日人力 {day: {group: {shift: need}}}，有值時優先
        self.unknown_cells = []

    @property
    def hn(self):
        return next((s for s in self.staff if s['group'] == '護理長'), None)

    @property
    def active(self):
        return [s for s in self.staff if s['group'] != '護理長' and '不排班' not in s['attr']]

    def required_off(self):
        if self.rules.get('off_target') is not None:
            return int(self.rules['off_target'])
        weekends = sum(1 for d in range(1, self.num_days + 1)
                       if calendar.weekday(self.year, self.month, d) >= 5)
        extra_holidays = sum(1 for d in self.holidays
                             if calendar.weekday(self.year, self.month, d) < 5)
        return weekends + extra_holidays

    def to_json(self):
        return json.dumps({
            'year': self.year, 'month': self.month, 'holidays': sorted(self.holidays),
            'staff': self.staff,
            'requests': {n: {str(d): c for d, c in r.items()} for n, r in self.requests.items()},
            'demand': {f'{g}|{t}': v for (g, t), v in self.demand.items()},
            'rules': self.rules, 'ledger': self.ledger, 'training': self.training,
        }, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, text):
        data = json.loads(text)
        obj = cls(data['year'], data['month'], data.get('holidays', []))
        obj.staff = data['staff']
        obj.requests = {n: {int(d): c for d, c in r.items()}
                        for n, r in data.get('requests', {}).items()}
        obj.demand = {tuple(k.split('|')): v for k, v in data.get('demand', {}).items()}
        obj.rules = data.get('rules', obj.rules)
        obj.ledger = data.get('ledger', {})
        obj.training = data.get('training', [])
        return obj


def default_input(year, month, holidays=None):
    obj = RosterInput(year, month, holidays)
    for group, name, leader, senior, attr in DEFAULT_STAFF:
        obj.staff.append({'group': group, 'name': name, 'leader': leader,
                          'senior': senior, 'attr': attr, 'max_w': 5, 'max_o': 4,
                          'prev': 'Off', 'prev_streak': 0})
        obj.requests[name] = {}
        obj.ledger[name] = {'prev_48': 0, 'prev_weekend_work': 0, 'prev_l': 0}
    return obj


# ---------------------------------------------------------------- Excel I/O
def make_template(inp: RosterInput) -> bytes:
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine='openpyxl') as xl:
        rows = []
        for s in inp.staff:
            row = {'組別': s['group'], '姓名': s['name'], '屬性': s['attr'],
                   '上月最後班': s['prev'], '月底連上天數': s['prev_streak']}
            for d in range(1, inp.num_days + 1):
                row[str(d)] = inp.requests.get(s['name'], {}).get(d, '')
            rows.append(row)
        pd.DataFrame(rows).to_excel(xl, sheet_name='預班表', index=False)

        pd.DataFrame([{
            '組別': s['group'], '姓名': s['name'],
            '可當Leader': '是' if s['leader'] else '',
            '資深(N2+)': '是' if s['senior'] else '',
            '最多連上(天)': s['max_w'], '最多連休(天)': s['max_o'],
        } for s in inp.staff]).to_excel(xl, sheet_name='人員設定', index=False)

        dem_rows = []
        for (g, t), v in inp.demand.items():
            row = {'組別': g, '日型': t}
            row.update({s: v.get(s, 0) for s in ['D', 'E', 'N', '4-8', '8-12', '12-8', '1-8']})
            dem_rows.append(row)
        pd.DataFrame(dem_rows).to_excel(xl, sheet_name='人力需求', index=False)

        pd.DataFrame([
            {'項目': '年份', '值': inp.year}, {'項目': '月份', '值': inp.month},
            {'項目': '國定假日(逗號分隔日期)', '值': ','.join(map(str, sorted(inp.holidays)))},
            {'項目': '求解秒數', '值': inp.rules['solve_seconds']},
            {'項目': '連續大夜上限', '值': inp.rules['max_consecutive_night']},
            {'項目': '包班至少天數', '值': inp.rules['fixed_min_days']},
            {'項目': '資深覆蓋', '值': '兩組合併'},
        ]).to_excel(xl, sheet_name='規則設定', index=False)

        pd.DataFrame([{'姓名': n, '上月4-8': v.get('prev_48', 0),
                       '上月假日上班': v.get('prev_weekend_work', 0),
                       '上月L': v.get('prev_l', 0)}
                      for n, v in inp.ledger.items()]).to_excel(
            xl, sheet_name='公平帳本', index=False)

        pd.DataFrame(inp.training or [{'姓名': '', '訓練班別': 'N', '天數': 2, '連續': '是'}]
                     ).to_excel(xl, sheet_name='訓練設定', index=False)

        pd.DataFrame({'說明': [
            '預班表可填: Off① Off② Off ACLS 上課 D E N 4-8 8-12 12-8 1-8 M 公 L 支-D 支-E 支-N 勿D 勿E 勿N D/E E/4-8',
            '支-D/支-E/支-N 僅中央指派時手動填，系統不會自動排。',
            '血腫與安寧分開排，只有 L 共用。',
            '訓練設定: 填姓名/訓練班別/天數/連續，系統排連續區塊並配同組資深，訓練日該組4-8折抵。',
        ]}).to_excel(xl, sheet_name='說明', index=False)
    return out.getvalue()


def _truthy(v):
    return str(v).strip().lower() in ('是', 'true', '1', 'y', 'yes', '✓', 'v')


def parse_workbook(file_bytes, fallback_year=None, fallback_month=None) -> RosterInput:
    sheets = pd.read_excel(io.BytesIO(file_bytes), sheet_name=None, dtype=str)
    sheets = {k: v.fillna('') for k, v in sheets.items()}

    year, month, holidays = fallback_year, fallback_month, []
    rules_extra = {}
    if '規則設定' in sheets:
        for _, r in sheets['規則設定'].iterrows():
            k, v = str(r.iloc[0]).strip(), str(r.iloc[1]).strip()
            if k == '年份' and v:
                year = int(float(v))
            elif k == '月份' and v:
                month = int(float(v))
            elif '國定假日' in k and v:
                holidays = [int(float(x)) for x in v.replace('，', ',').split(',') if x.strip()]
            elif k == '資深覆蓋' and v:
                rules_extra[k] = 'group' if '各組' in v else 'combined'
            elif k in ('求解秒數', '連續大夜上限', '包班至少天數') and v:
                rules_extra[k] = int(float(v))
    if not year or not month:
        raise ValueError('規則設定缺少年份/月份')

    inp = RosterInput(year, month, holidays)
    if '求解秒數' in rules_extra:
        inp.rules['solve_seconds'] = rules_extra['求解秒數']
    if '連續大夜上限' in rules_extra:
        inp.rules['max_consecutive_night'] = rules_extra['連續大夜上限']
    if '包班至少天數' in rules_extra:
        inp.rules['fixed_min_days'] = rules_extra['包班至少天數']
    if '資深覆蓋' in rules_extra:
        inp.rules['senior_scope'] = rules_extra['資深覆蓋']

    settings = {}
    if '人員設定' in sheets:
        for _, r in sheets['人員設定'].iterrows():
            name = str(r.get('姓名', '')).strip()
            if name:
                settings[name] = r

    if '預班表' not in sheets:
        raise ValueError('缺少「預班表」工作表')
    df = sheets['預班表']
    df.columns = [str(c).strip() for c in df.columns]
    for _, r in df.iterrows():
        name = str(r.get('姓名', '')).strip()
        if not name or name in ('日期', '星期') or '總計' in name or '小計' in name:
            continue
        group = str(r.get('組別', '')).strip()
        if not group:
            group = name.split('-')[0] if '-' in name else '血腫'
        if '護理長' in group or '護理長' in name:
            group = '護理長'
        elif '安寧' in group:
            group = '安寧'
        elif '血腫' in group:
            group = '血腫'
        srow = settings.get(name)
        prev = normalize_cell(r.get('上月最後班', 'Off')) or 'Off'
        if prev in REST_LABELS:
            prev = 'Off'
        try:
            streak = int(float(r.get('月底連上天數', 0) or 0))
        except ValueError:
            streak = 0
        inp.staff.append({
            'group': group, 'name': name,
            'leader': _truthy(srow.get('可當Leader', '')) if srow is not None else next((x[2] for x in DEFAULT_STAFF if x[1] == name), False),
            'senior': _truthy(srow.get('資深(N2+)', '')) if srow is not None else next((x[3] for x in DEFAULT_STAFF if x[1] == name), False),
            'attr': normalize_attr(r.get('屬性', '')),
            'max_w': int(float(srow.get('最多連上(天)', 5) or 5)) if srow is not None else 5,
            'max_o': int(float(srow.get('最多連休(天)', 4) or 4)) if srow is not None else 4,
            'prev': prev, 'prev_streak': streak,
        })
        req = {}
        for d in range(1, inp.num_days + 1):
            raw = r.get(str(d), r.get(f'{month}/{d}', ''))
            code = normalize_cell(raw)
            if not code:
                continue
            if code in SHIFTS or code in REST_LABELS or code in ('勿D', '勿E', '勿N', 'D/E', 'E/4-8'):
                req[d] = code
            else:
                inp.unknown_cells.append(f'{name} {d}日: {raw}')
        inp.requests[name] = req
        inp.ledger[name] = {'prev_48': 0, 'prev_weekend_work': 0, 'prev_l': 0}

    if '人力需求' in sheets:
        for _, r in sheets['人力需求'].iterrows():
            g, t = str(r.get('組別', '')).strip(), str(r.get('日型', '')).strip()
            if (g, t) in inp.demand:
                for s in ['D', 'E', 'N', '4-8', '8-12', '12-8', '1-8']:
                    if s in r and str(r[s]).strip():
                        inp.demand[(g, t)][s] = int(float(r[s]))

    if '公平帳本' in sheets:
        for _, r in sheets['公平帳本'].iterrows():
            name = str(r.get('姓名', '')).strip()
            if name in inp.ledger:
                inp.ledger[name] = {
                    'prev_48': int(float(r.get('上月4-8', 0) or 0)),
                    'prev_weekend_work': int(float(r.get('上月假日上班', 0) or 0)),
                    'prev_l': int(float(r.get('上月L', 0) or 0)),
                }

    if '訓練設定' in sheets:
        for _, r in sheets['訓練設定'].iterrows():
            name = str(r.get('姓名', r.get('name', ''))).strip()
            if name:
                inp.training.append({
                    'name': name,
                    'shift': normalize_cell(r.get('訓練班別', r.get('shift', 'N'))) or 'N',
                    'days': int(float(r.get('天數', r.get('days', 2)) or 2)),
                    'consecutive': _truthy(r.get('連續', r.get('consecutive', '是'))),
                })
    return inp


# ---------------------------------------------------------------- Solver
def solve(inp: RosterInput):
    W = inp.rules['weights']
    nd = inp.num_days
    active = inp.active
    names = [s['name'] for s in active]
    by_name = {s['name']: s for s in inp.staff}
    groups = defaultdict(list)
    for s in active:
        groups[s['group']].append(s['name'])

    m = cp_model.CpModel()
    x = {}
    for n in names:
        for d in range(1, nd + 1):
            for s in SHIFTS:
                x[n, d, s] = m.NewBoolVar(f'x_{n}_{d}_{s}')
            m.Add(sum(x[n, d, s] for s in SHIFTS) == 1)

    def cat_vars(n, d, cat):
        return [x[n, d, s] for s in SHIFTS if CAT.get(s) == cat]

    penalties = []          # (expr, weight)
    wish_misses = []        # (name, day, code, var)
    shortfalls = []         # (group, day, shift, var)
    surpluses = []
    leader_missing_vars = []
    off_under_vars = []

    training_shift = {}
    for t in inp.training:
        if t['name'] in names and t['days'] > 0:
            training_shift[t['name']] = t

    # ---- 個人約束
    for s in active:
        n, attr = s['name'], s['attr']
        req = inp.requests.get(n, {})
        for d in range(1, nd + 1):
            code = req.get(d)
            allowed = allowed_categories(attr, d, nd)
            tshift = training_shift.get(n, {}).get('shift')
            for sh in SHIFTS:
                if sh == 'Off':
                    continue
                if sh == 'L' and s['leader']:
                    continue
                if CAT[sh] not in allowed and code != sh and sh != tshift:
                    m.Add(x[n, d, sh] == 0)
            if not can_48(attr) and code != '4-8' and tshift != '4-8':
                m.Add(x[n, d, '4-8'] == 0)
            for sh in ('M', '公', '支-D', '支-E', '支-N'):
                if code != sh:
                    m.Add(x[n, d, sh] == 0)
            if code != 'L' and not s['leader']:
                m.Add(x[n, d, 'L'] == 0)
            if code in ('勿D', '勿E', '勿N'):
                banned = code[1]
                m.Add(sum(cat_vars(n, d, banned)) == 0)
            elif code == 'D/E':
                m.Add(sum(cat_vars(n, d, 'D') + cat_vars(n, d, 'E')) == 1)
                m.Add(x[n, d, 'L'] == 0)
            elif code == 'E/4-8':
                m.Add(x[n, d, 'E'] + x[n, d, '4-8'] == 1)
            elif code == 'Off2':
                miss = m.NewBoolVar(f'off2miss_{n}_{d}')
                m.Add(x[n, d, 'Off'] + miss == 1)
                penalties.append((miss, 8000))
                wish_misses.append((n, d, code, miss))
            elif code in REST_LABELS:
                m.Add(x[n, d, 'Off'] == 1)
            elif code in SHIFTS and code != 'Off':
                m.Add(x[n, d, code] == 1)

        # 跨月 + 時差硬規則
        prev_cat = CAT.get(s['prev'])
        if not inp.rules.get('relax_transition'):
            if prev_cat in ('N', 'E'):
                m.Add(sum(cat_vars(n, 1, 'D')) == 0)
            if prev_cat in ('D', 'E'):
                m.Add(sum(cat_vars(n, 1, 'N')) == 0)
        for d in range(1, nd):
            for prev_c, next_c in (() if inp.rules.get('relax_transition') else (('N', 'D'), ('E', 'D'), ('D', 'N'), ('E', 'N'))):
                m.Add(sum(cat_vars(n, d, prev_c)) + sum(cat_vars(n, d + 1, next_c)) <= 1)
            pen = m.NewBoolVar(f'n2e_{n}_{d}')
            m.Add(pen >= sum(cat_vars(n, d, 'N')) + sum(cat_vars(n, d + 1, 'E')) - 1)
            penalties.append((pen, W['n_to_e']))
            for c1 in 'DEN':
                for c2 in 'DEN':
                    if c1 != c2:
                        ch = m.NewBoolVar(f'ch_{n}_{d}_{c1}{c2}')
                        m.Add(ch >= sum(cat_vars(n, d, c1)) + sum(cat_vars(n, d + 1, c2)) - 1)
                        penalties.append((ch, W['category_change']))

        # 連續大夜上限
        cap = inp.rules['max_consecutive_night']
        _streak = 0
        for _d in range(1, nd + 1):
            _streak = _streak + 1 if req.get(_d) in ('N', '支-N') else 0
            cap = max(cap, _streak)
        if not inp.rules.get('relax_streak'):
            for d in range(1, nd - cap + 1):
                m.Add(sum(x[n, d + k, 'N'] + x[n, d + k, '支-N'] for k in range(cap + 1)) <= cap)

        # 連上 / 連休（含跨月連上）
        max_w, max_o = (31, 31) if inp.rules.get('relax_streak') else (s['max_w'], (31 if '新人' in attr else s['max_o']))
        for d in range(1, nd - max_w + 1):
            pen = m.NewBoolVar(f'overstreak_{n}_{d}')
            m.AddBoolOr([x[n, d + k, 'Off'] for k in range(max_w + 1)] + [pen])
            penalties.append((pen, 30000))
        if s['prev_streak']:
            window = max(1, min(nd, max_w - s['prev_streak'] + 1))
            m.Add(sum(x[n, k, 'Off'] for k in range(1, window + 1)) >= 1)
        for d in range(1, nd - max_o + 1):
            pen = m.NewBoolVar(f'overrest_{n}_{d}')
            m.Add(sum(x[n, d + k, 'Off'] for k in range(max_o + 1)) <= max_o + pen)
            penalties.append((pen, 10000))
        soft = max(1, max_w - 1)
        for d in range(1, nd - soft + 1):
            pen = m.NewBoolVar(f'streak_{n}_{d}')
            m.AddBoolOr([x[n, d + k, 'Off'] for k in range(soft + 1)] + [pen])
            penalties.append((pen, W['streak']))

        # 單日休假罰分
        work = []
        prev_work = 0 if s['prev'] in ('Off', '') else 1
        work.append(prev_work)
        for d in range(1, nd + 1):
            w = m.NewBoolVar(f'w_{n}_{d}')
            m.Add(w + x[n, d, 'Off'] == 1)
            work.append(w)
        work.append(work[-1])
        for d in range(1, nd + 1):
            iso = m.NewBoolVar(f'iso_{n}_{d}')
            m.Add(iso >= work[d - 1] - work[d] + work[d + 1] - 1)
            penalties.append((iso, W['fragmentation']))

        if n in training_shift:
            tsh = training_shift[n]['shift']
            if CAT.get(tsh) not in allowed_categories(attr, 1, nd):
                manual_t = sum(1 for c in req.values() if c == tsh)
                m.Add(sum(x[n, d, tsh] for d in range(1, nd + 1))
                      <= max(int(training_shift[n]['days']), manual_t))

        fixed_cat = None
        if '固定白' in attr:
            fixed_cat = 'D'
        elif '固定小' in attr:
            fixed_cat = 'E'
        elif '固定大' in attr:
            fixed_cat = 'N'
        if fixed_cat:
            m.Add(sum(sum(cat_vars(n, d, fixed_cat)) for d in range(1, nd + 1))
                  >= (0 if inp.rules.get('relax_fixed') else min(inp.rules['fixed_min_days'], nd)))

    # ---- 訓練：連續區塊 + 同組資深同班別 + 折抵 4-8
    training_day = {}
    for t in ([] if inp.rules.get('relax_training') else inp.training):
        n, sh, days = t['name'], t['shift'], t['days']
        if n not in names or days <= 0:
            continue
        group = by_name[n]['group']
        seniors = [s['name'] for s in active if s['group'] == group and s['senior'] and s['name'] != n]
        on = {d: x[n, d, sh] for d in range(1, nd + 1)}
        m.Add(sum(on.values()) >= days)
        if t.get('consecutive') and days > 1:
            starts = []
            for d in range(1, nd - days + 2):
                v = m.NewBoolVar(f'train_{n}_{d}')
                m.AddBoolAnd([on[d + k] for k in range(days)]).OnlyEnforceIf(v)
                starts.append(v)
            m.Add(sum(starts) >= 1)
        for d in range(1, nd + 1):
            if seniors:
                m.Add(sum(x[sn, d, sh] for sn in seniors) >= on[d])
            if sh == 'N':
                for d2 in range(2, nd + 1):
                    m.Add(x[n, d2 - 1, 'Off'] + on[d2 - 1] >= on[d2])
            if group == '血腫' and sh == 'E':
                key = (group, d)
                if key not in training_day:
                    training_day[key] = on[d]
                else:
                    both = m.NewBoolVar(f'td_{group}_{d}')
                    m.AddMaxEquality(both, [training_day[key], on[d]])
                    training_day[key] = both

    # ---- 每日人力（兩組分開）+ 資深覆蓋 + L 共用
    hn = inp.hn
    hn_req = inp.requests.get(hn['name'], {}) if hn else {}
    hn_assist = {}
    leaders = [s['name'] for s in active if s['leader']]
    for d in range(1, nd + 1):
        dtype = day_type(inp.year, inp.month, d, inp.holidays)
        is_weekday = calendar.weekday(inp.year, inp.month, d) < 5 and d not in inp.holidays
        for group, members in groups.items():
            demand = (inp.demand_by_day.get(d, {}).get(group)
                      if getattr(inp, 'demand_by_day', None) else None) or inp.demand.get((group, dtype), {})
            for sh, need in demand.items():
                if sh not in IDX:
                    continue
                target = need
                expr = sum(x[n, d, sh] for n in members)
                sf = m.NewIntVar(0, 30, f'sf_{group}_{d}_{sh}')
                surp = m.NewIntVar(0, 30, f'surp_{group}_{d}_{sh}')
                td = None if inp.rules.get('relax_training') else training_day.get((group, d))
                if sh == '4-8' and td is not None and need > 0 and group == '血腫':
                    m.Add(expr + sf - surp == need - need * td)
                else:
                    extra = 0 if inp.rules.get('relax_training') else sum(
                        x[t['name'], d, sh] for t in inp.training
                        if t['name'] in members and t['shift'] == sh)
                    m.Add(expr + sf - surp == target + extra)
                shortfalls.append((group, d, sh, sf))
                surpluses.append(surp)
                penalties.append((sf, W['shortfall']))
                penalties.append((surp, W['surplus']))
            if inp.rules.get('senior_scope') == 'group':
                for cat in 'DEN':
                    seniors = [s['name'] for s in active if s['group'] == group and s['senior']]
                    sf = m.NewIntVar(0, 10, f'snr_{group}_{d}_{cat}')
                    m.Add(sum(sum(cat_vars(n, d, cat)) for n in seniors) + sf >= 1)
                    penalties.append((sf, W['senior']))
        if inp.rules.get('senior_scope') != 'group':
            for cat in 'DEN':
                seniors = [s['name'] for s in active if s['senior']]
                sf = m.NewIntVar(0, 10, f'snr_all_{d}_{cat}')
                hn_cat = 1 if CAT.get(hn_req.get(d, '')) == cat else 0
                m.Add(sum(sum(cat_vars(n, d, cat)) for n in seniors) + sf >= 1 - hn_cat)
                penalties.append((sf, W['senior']))
        hn_code = hn_req.get(d, '')
        manual_l = sum(1 for n in names if inp.requests.get(n, {}).get(d) == 'L')
        if is_weekday:
            if hn_code not in ('', 'L'):
                m.Add(sum(x[n, d, 'L'] for n in names) <= max(1, manual_l))
                m.Add(sum(x[n, d, 'L'] for n in leaders) >= (0 if inp.rules.get('relax_leader') else 1))
            elif hn_code == 'L':
                m.Add(sum(x[n, d, 'L'] for n in names) == manual_l)
            else:
                m.Add(sum(x[n, d, 'L'] for n in names) <= max(1, manual_l))
                assist = m.NewBoolVar(f'hn_assist_{d}')
                hn_assist[d] = assist
                sf = m.NewIntVar(0, 1, f'sfL_{d}')
                leader_missing_vars.append(sf)
                m.Add(sum(x[n, d, 'L'] for n in leaders) + assist + sf >= 1)
                penalties.append((assist, 50000))
                penalties.append((sf, W['leader_missing']))
        else:
            for n in names:
                if inp.requests.get(n, {}).get(d) != 'L':
                    m.Add(x[n, d, 'L'] == 0)

    sundays = [d for d in range(1, nd + 1) if calendar.weekday(inp.year, inp.month, d) == 6]
    for n in names:
        cnt = sum(x[n, d, 'D'] for d in sundays)
        over = m.NewIntVar(0, 10, f'sunD_{n}')
        m.Add(over >= cnt - 1)
        penalties.append((over, 20000))

    # ---- 公平：休假總量 / 假日休 / 4-8（組內合格者）/ L
    req_off = inp.required_off()
    off_counts = {}
    for n in names:
        preset = sum(1 for c in inp.requests.get(n, {}).values() if c in REST_LABELS)
        offs = sum(x[n, d, 'Off'] for d in range(1, nd + 1))
        off_counts[n] = offs
        under = m.NewIntVar(0, 31, f'offunder_{n}')
        off_under_vars.append(under)
        m.Add(under >= req_off - offs)
        penalties.append((under, 100000))
        m.Add(offs <= (31 if inp.rules.get('relax_offmax') else max(int(inp.rules.get('off_max', req_off + 2)), preset)))
        dev = m.NewIntVar(0, 31, f'offdev_{n}')
        m.AddAbsEquality(dev, offs - req_off)
        penalties.append((dev, W['off_dev']))
    max_off = m.NewIntVar(0, 31, 'max_off')
    min_off = m.NewIntVar(0, 31, 'min_off')
    for n in names:
        m.Add(max_off >= off_counts[n])
        m.Add(min_off <= off_counts[n])
    excess = m.NewIntVar(0, 31, 'excess_gap')
    m.Add(excess >= (max_off - min_off) - inp.rules['allowed_off_gap'])
    penalties.append((excess, W['off_gap']))

    weekend_days = [d for d in range(1, nd + 1)
                    if calendar.weekday(inp.year, inp.month, d) >= 5 or d in inp.holidays]
    target_wk_off = max(0, round(len(weekend_days) * req_off / nd))
    for n in names:
        wk_off = sum(x[n, d, 'Off'] for d in weekend_days)
        dev = m.NewIntVar(0, 31, f'wkdev_{n}')
        m.AddAbsEquality(dev, wk_off + inp.ledger.get(n, {}).get('prev_weekend_work', 0) // 3
                         - target_wk_off)
        penalties.append((dev, W['weekend_dev']))

    for group, members in groups.items():
        eligible = [n for n in members if can_48(by_name[n]['attr'])]
        if not eligible:
            continue
        # 優先讀取 UI 的 demand_by_day，若無則退回預設 inp.demand
        total_48 = sum(
            ((inp.demand_by_day.get(d, {}).get(group) if getattr(inp, 'demand_by_day', None) else None)
             or inp.demand.get((group, day_type(inp.year, inp.month, d, inp.holidays)), {})).get('4-8', 0)
            for d in range(1, nd + 1)
        )
        target = round(total_48 / len(eligible))
        for n in eligible:
            cnt = sum(x[n, d, '4-8'] for d in range(1, nd + 1))
            dev = m.NewIntVar(0, 31, f'dev48_{n}')
            m.AddAbsEquality(dev, cnt + inp.ledger.get(n, {}).get('prev_48', 0) - target)
            penalties.append((dev, W['dev_48']))

    if leaders:
        l_total = sum(1 for d in range(1, nd + 1)
                      if calendar.weekday(inp.year, inp.month, d) < 5 and d not in inp.holidays)
        target_l = round(l_total / len(leaders))
        for n in leaders:
            cnt = sum(x[n, d, 'L'] for d in range(1, nd + 1))
            dev = m.NewIntVar(0, 31, f'devL_{n}')
            m.AddAbsEquality(dev, cnt + inp.ledger.get(n, {}).get('prev_l', 0) - target_l)
            penalties.append((dev, W['l_dev']))

    for s_ in active:
        n = s_['name']
        pref = 'D' if '固定白' in s_['attr'] or '新人' in s_['attr'] else \
               'E' if '固定小' in s_['attr'] else 'N' if '固定大' in s_['attr'] else 'D'
        for d in range(1, nd + 1):
            code = inp.requests.get(n, {}).get(d)
            hint_code = code if code in SHIFTS else 'Off' if code in REST_LABELS else pref
            for sh in SHIFTS:
                m.AddHint(x[n, d, sh], 1 if sh == hint_code else 0)
    m.Minimize(sum(expr * w for expr, w in penalties))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(inp.rules['solve_seconds'])
    solver.parameters.num_search_workers = 8
    status = solver.Solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {'status': str(status), 'roster': None, 'conflicts': diagnose_conflicts(inp) + ([] if inp.rules.get('_diagnosing') else diagnose_relax(inp))}

    roster = {}
    for s in inp.staff:
        n = s['name']
        if s['group'] == '護理長':
            roster[n] = [('L' if d in hn_assist and solver.Value(hn_assist[d])
                          else hn_req.get(d, 'Off') if hn_req.get(d) in SHIFTS else 'Off')
                         for d in range(1, nd + 1)]
        elif n not in names:
            roster[n] = ['Off'] * nd
        else:
            roster[n] = [next(sh for sh in SHIFTS if solver.Value(x[n, d, sh]))
                         for d in range(1, nd + 1)]
            for d, code in inp.requests.get(n, {}).items():
                if code in ('ACLS', '上課') and roster[n][d - 1] == 'Off':
                    roster[n][d - 1] = code
    unmet = [(n, d, code) for n, d, code, var in wish_misses if solver.Value(var)]
    short = [(g, d, sh, solver.Value(v)) for g, d, sh, v in shortfalls if solver.Value(v)]
    req_off = inp.required_off()
    off_below = [(s['name'], sum(1 for c in roster[s['name']] if c in REST_LABELS | {'Off'}), req_off)
                 for s in active
                 if sum(1 for c in roster[s['name']] if c in REST_LABELS | {'Off'}) < req_off]
    return {'status': 'OPTIMAL' if status == cp_model.OPTIMAL else 'FEASIBLE',
            'roster': roster, 'unmet': unmet, 'shortfalls': short, 'off_below': off_below,
            'objective': solver.ObjectiveValue(),
            'hn_assist': [d for d, v in hn_assist.items() if solver.Value(v)]}


def diagnose_conflicts(inp):
    problems = []
    nd = inp.num_days
    for s in inp.active:
        n = s['name']; req = inp.requests.get(n, {})
        prev_cat = CAT.get(s['prev'])
        if 1 in req and prev_cat in ('N', 'E') and CAT.get(req[1]) == 'D':
            problems.append(f"{n} 跨月 {s['prev']} 接 1日{req[1]}（時差）")
        if 1 in req and prev_cat in ('D', 'E') and CAT.get(req[1]) == 'N':
            problems.append(f"{n} 跨月 {s['prev']} 接 1日N（只有Off接N）")
        for d in range(1, nd):
            a, b = CAT.get(req.get(d, '')), CAT.get(req.get(d + 1, ''))
            if (a, b) in (('N', 'D'), ('E', 'D')):
                problems.append(f"{n} {d}日{req[d]} 接 {d+1}日{req[d+1]}（時差）")
            if b == 'N' and a in ('D', 'E'):
                problems.append(f"{n} {d}日{req[d]} 接 {d+1}日N（只有Off接N）")
        streak = s['prev_streak']
        for d in range(1, nd + 1):
            code = req.get(d)
            if code is None:
                streak = 0
            elif code in REST_LABELS:
                streak = 0
            else:
                streak += 1
                if streak > s['max_w']:
                    problems.append(f"{n} 手排連上到 {d}日 已 {streak} 天（上限{s['max_w']}）")
                    streak = 0
    for d in range(1, nd + 1):
        dtype = day_type(inp.year, inp.month, d, inp.holidays)
        for group in ('血腫', '安寧'):
            members = [s for s in inp.active if s['group'] == group]
            demand = inp.demand.get((group, dtype), {})
            need = sum(demand.values())
            avail = [s for s in members if inp.requests.get(s['name'], {}).get(d) not in REST_LABELS]
            if len(avail) < need:
                problems.append(f"{d}日 {group} 需求{need}人，但手排休假後只剩{len(avail)}人可上班")
            for sh, cnt in demand.items():
                if cnt == 0:
                    continue
                cat = CAT.get(sh)
                can = [s for s in avail if cat in allowed_categories(s['attr'], d, nd)
                       or inp.requests.get(s['name'], {}).get(d) == sh]
                if sh == '4-8':
                    can = [s for s in can if can_48(s['attr']) or inp.requests.get(s['name'], {}).get(d) == sh]
                if len(can) < cnt:
                    problems.append(f"{d}日 {group} {sh} 需求{cnt}人，能上的只有{len(can)}人")
    for t in inp.training:
        n, sh, days = t['name'], t['shift'], t['days']
        req = inp.requests.get(n, {})
        manual_t = [d for d, c in req.items() if c == sh]
        if manual_t and len(manual_t) < days:
            problems.append(f"{n} 訓練{sh}需{days}天，手填只有{len(manual_t)}天（{manual_t}日），其餘訓練日若被預假鎖住會排不出")
        if sh == 'N' and manual_t:
            first = min(manual_t)
            if first > 1 and (first - 1) in req and req.get(first - 1) not in REST_LABELS and req.get(first - 1) != 'N':
                problems.append(f"{n} {first}日N訓練前一天（{first-1}日）不是Off")
    req_off = inp.required_off()
    for s in inp.active:
        locked_work = sum(1 for c in inp.requests.get(s['name'], {}).values() if c in SHIFTS and c != 'Off')
        if nd - locked_work < req_off:
            problems.append(f"{s['name']} 手排上班{locked_work}天，最多只能休{nd-locked_work}天（應休{req_off}天）")
    return problems


def diagnose_relax(inp):
    out = []
    trials = [
        ('時差規則（N/E接D、只有Off接N）', {'relax_transition': True}, '請改上面列出的時差衝突格子'),
        ('連上/連休天數上限', {'relax_streak': True}, '請放寬最多連上/連休，或在卡住的人預班中間加一天Off'),
        ('包班最少天數', {'relax_fixed': True}, '固定班人員包班天數排不到，請降低包班最少天數或調整預假'),
        ('平日L必排', {'relax_leader': True}, '平日Leader排不出來，請讓護理長空白日上L或調整Leader預假'),
        ('休假最多天數', {'relax_offmax': True}, '有人預休太多，請減少預休或放寬最多休假'),
        ('訓練設定（連續/同組資深同班/大夜訓練前一天Off）', {'relax_training': True},
         '請檢查訓練人員那幾天的預假與同組資深班別，或改訓練天數/班別'),
        ('時差+訓練', {'relax_transition': True, 'relax_training': True},
         '時差與訓練同時卡住，請改上面時差格子並檢查訓練設定'),
        ('連上上限+訓練', {'relax_streak': True, 'relax_training': True},
         '連上上限與訓練同時卡住，請在卡住的人預班中間加Off或改訓練設定'),
    ]
    for label, flags, advice in trials:
        trial = _copy.deepcopy(inp)
        trial.rules.update(flags); trial.rules['_diagnosing'] = True
        trial.rules['solve_seconds'] = min(15, trial.rules.get('solve_seconds', 15))
        r = solve(trial)
        if r.get('roster'):
            sf = '、'.join(f"{d}日{g}{sh}缺{v}" for g, d, sh, v in r.get('shortfalls', [])) or '無缺額'
            out.append(f"卡在「{label}」：放寬後排得出來（{sf}）。{advice}")
            break
    return out


# ---------------------------------------------------------------- 驗證 / 輸出
def validate(inp: RosterInput, roster):
    problems = []
    nd = inp.num_days
    by_name = {s['name']: s for s in inp.staff}
    for s in inp.active:
        n = s['name']; row = roster[n]
        prev_cat = CAT.get(s['prev'])
        cats = [CAT.get(c) for c in row]
        if prev_cat in ('N', 'E') and cats[0] == 'D':
            problems.append(f'{n} 跨月 {s["prev"]} 接早班')
        if prev_cat == 'D' and cats[0] == 'N':
            problems.append(f'{n} 跨月早班接大夜')
        for d in range(nd - 1):
            if (cats[d], cats[d + 1]) in (('N', 'D'), ('E', 'D'), ('D', 'N')):
                problems.append(f'{n} {d+1}日{row[d]} 接 {d+2}日{row[d+1]} 時差違規')
        streak = s['prev_streak']
        for d, c in enumerate(row, 1):
            streak = 0 if c in REST_LABELS or c == 'Off' else streak + 1
            if streak > s['max_w']:
                problems.append(f'{n} {d}日連上 {streak} 天超上限')
            if c == '4-8' and not can_48(s['attr']):
                problems.append(f'{n} {d}日 4-8 但屬性 {s["attr"]} 不可上')
            if c in ('支-D', '支-E', '支-N') and inp.requests.get(n, {}).get(d) != c:
                problems.append(f'{n} {d}日 {c} 非手動指派')
    for d in range(1, nd + 1):
        dtype = day_type(inp.year, inp.month, d, inp.holidays)
        for group in ('血腫', '安寧'):
            members = [s['name'] for s in inp.active if s['group'] == group]
            demand = (inp.demand_by_day.get(d, {}).get(group)
                      if getattr(inp, 'demand_by_day', None) else None) or inp.demand.get((group, dtype), {})
            counts = Counter(roster[n][d - 1] for n in members)
            for sh, need in demand.items():
                if sh == '4-8' and group == '血腫' and any(
                        t['shift'] == 'E' and by_name[t['name']]['group'] == group
                        and roster[t['name']][d - 1] == 'E'
                        for t in inp.training if t['name'] in roster):
                    continue
                if counts.get(sh, 0) < need:
                    problems.append(f'{d}日 {group} {sh} 缺 {need - counts.get(sh, 0)} 人')
            if inp.rules.get('senior_scope') == 'group':
                for cat in 'DEN':
                    if not any(by_name[n]['senior'] and CAT.get(roster[n][d - 1]) == cat
                               for n in members):
                        problems.append(f'{d}日 {group} {cat} 類無資深')
    if inp.rules.get('senior_scope') != 'group':
        for d in range(1, nd + 1):
            for cat in 'DEN':
                if not any(s['senior'] and CAT.get(roster[s['name']][d - 1]) == cat
                           for s in inp.active):
                    problems.append(f'{d}日 {cat} 類無資深（兩組合併）')
    return problems


def fairness_table(inp: RosterInput, roster):
    rows = []
    weekend = [d for d in range(1, inp.num_days + 1)
               if calendar.weekday(inp.year, inp.month, d) >= 5 or d in inp.holidays]
    for s in inp.staff:
        n = s['name']; row = roster[n]
        cnt = Counter(row)
        longest = cur = 0
        for c in row:
            cur = 0 if c in REST_LABELS or c == 'Off' else cur + 1
            longest = max(longest, cur)
        req = inp.requests.get(n, {})
        wish_total = sum(1 for c in req.values() if c in REST_LABELS)
        wish_hit = sum(1 for d, c in req.items()
                       if c in REST_LABELS and row[d - 1] in REST_LABELS | {'Off'})
        rows.append({
            '組別': s['group'], '姓名': n, '屬性': s['attr'],
            '休假': sum(cnt.get(c, 0) for c in REST_LABELS | {'Off'}),
            '假日休': sum(1 for d in weekend if row[d - 1] in REST_LABELS | {'Off'}),
            'D/8-12': cnt.get('D', 0) + cnt.get('8-12', 0),
            'L': cnt.get('L', 0),
            'E': cnt.get('E', 0), '4-8': cnt.get('4-8', 0),
            '上月4-8': inp.ledger.get(n, {}).get('prev_48', 0),
            'N': cnt.get('N', 0) + cnt.get('支-N', 0),
            '最長連上': longest,
            '預休實現': f'{wish_hit}/{wish_total}' if wish_total else '-',
        })
    return pd.DataFrame(rows)


def export_workbook(inp: RosterInput, result) -> bytes:
    roster = result['roster']
    nd = inp.num_days
    out = io.BytesIO()

    fill_header  = PatternFill('solid', fgColor='D9E1F2')
    fill_weekend = PatternFill('solid', fgColor='FFF2CC')
    fill_group   = PatternFill('solid', fgColor='E8EEF5')
    fill_stat    = PatternFill('solid', fgColor='E2EFDA')
    fill_analyze = PatternFill('solid', fgColor='F2F2F2')
    font_bold    = Font(bold=True)
    font_wk_head = Font(bold=True, color='9C0006')
    align_c      = Alignment(horizontal='center', vertical='center')

    weekdays_full = ['星期一', '星期二', '星期三', '星期四', '星期五', '星期六', '星期日']
    stat_headers = ['OFF', 'N', 'N(0.5)', 'D', 'D(M)', 'D(0.5)', 'E', 'E/0.5']

    with pd.ExcelWriter(out, engine='openpyxl') as xl:
        wb = xl.book
        ws = wb.create_sheet('班表')
        if 'Sheet' in wb.sheetnames:
            del wb['Sheet']

        # Row 1: 日期列
        ws.cell(1, 1, '組別')
        ws.cell(1, 2, '姓名')
        ws.cell(1, 3, '屬性')
        for d in range(1, nd + 1):
            ws.cell(1, 3 + d, f'{inp.month}/{d}')
        for i, h in enumerate(stat_headers):
            ws.cell(1, 4 + nd + i, h)

        # Row 2: 星期列
        ws.cell(2, 1, '星期')
        for d in range(1, nd + 1):
            wd = calendar.weekday(inp.year, inp.month, d)
            ws.cell(2, 3 + d, weekdays_full[wd])

        is_wk = {d: (calendar.weekday(inp.year, inp.month, d) >= 5 or d in inp.holidays)
                 for d in range(1, nd + 1)}
        for c in range(1, 4 + nd + len(stat_headers)):
            for r in (1, 2):
                cell = ws.cell(r, c)
                cell.alignment = align_c
                if 4 <= c < 4 + nd and is_wk[c - 3]:
                    cell.fill = fill_weekend
                    cell.font = font_wk_head
                elif c >= 4 + nd:
                    cell.fill = fill_stat
                    cell.font = font_bold
                else:
                    cell.fill = fill_header
                    cell.font = font_bold

        cur_row = 3
        group_ranges = {}
        first_day_col = get_column_letter(4)
        last_day_col  = get_column_letter(3 + nd)

        for grp in ('血腫', '安寧', '護理長'):
            members = [s for s in inp.staff if s['group'] == grp]
            if not members:
                continue
            ws.merge_cells(start_row=cur_row, start_column=1,
                           end_row=cur_row, end_column=3 + nd + len(stat_headers))
            gcell = ws.cell(cur_row, 1, f'【{grp}】')
            gcell.fill = fill_group
            gcell.font = font_bold
            gcell.alignment = Alignment(horizontal='left', vertical='center')
            cur_row += 1

            start_r = cur_row
            for s in members:
                n = s['name']
                ws.cell(cur_row, 1, grp).alignment = align_c
                ws.cell(cur_row, 2, n).alignment = align_c
                ws.cell(cur_row, 3, s['attr']).alignment = align_c

                for d in range(1, nd + 1):
                    cell = ws.cell(cur_row, 3 + d, roster[n][d - 1])
                    cell.alignment = align_c
                    if is_wk[d]:
                        cell.fill = fill_weekend

                # 右側動態統計公式（比照班表test）
                rng = f'{first_day_col}{cur_row}:{last_day_col}{cur_row}'
                formulas = [
                    f'=COUNTIF({rng},"Off")+COUNTIF({rng},"OFF")+COUNTIF({rng},"ACLS")+COUNTIF({rng},"上課")',
                    f'=COUNTIF({rng},"N")+COUNTIF({rng},"支-N")',
                    f'=0',
                    f'=COUNTIF({rng},"D")+COUNTIF({rng},"L")+COUNTIF({rng},"支-D")',
                    f'=COUNTIF({rng},"M")+COUNTIF({rng},"公")',
                    f'=COUNTIF({rng},"8-12")',
                    f'=COUNTIF({rng},"E")+COUNTIF({rng},"12-8")+COUNTIF({rng},"支-E")',
                    f'=COUNTIF({rng},"4-8")+COUNTIF({rng},"1-8")',
                ]
                for i, fm in enumerate(formulas):
                    scell = ws.cell(cur_row, 4 + nd + i, fm)
                    scell.fill = fill_stat
                    scell.alignment = align_c
                cur_row += 1
            group_ranges[grp] = (start_r, cur_row - 1)

        # 下方人力分析列（兩組分開，用 COUNTIF 動態統計）
        for grp in ('血腫', '安寧'):
            if grp not in group_ranges:
                continue
            r1, r2 = group_ranges[grp]
            for sh in ('N', 'D', '8-12', 'E', '4-8', 'L', 'Off'):
                ws.cell(cur_row, 1, grp).alignment = align_c
                ws.cell(cur_row, 2, f'{grp}-{sh}').alignment = align_c
                ws.cell(cur_row, 3, '人力分析').alignment = align_c
                for c in (1, 2, 3):
                    ws.cell(cur_row, c).fill = fill_analyze
                    ws.cell(cur_row, c).font = font_bold
                for d in range(1, nd + 1):
                    col_l = get_column_letter(3 + d)
                    cell = ws.cell(cur_row, 3 + d, f'=COUNTIF({col_l}{r1}:{col_l}{r2},"{sh}")')
                    cell.alignment = align_c
                    cell.fill = fill_weekend if is_wk[d] else fill_analyze
                cur_row += 1

        ws.column_dimensions['A'].width = 9
        ws.column_dimensions['B'].width = 14
        ws.column_dimensions['C'].width = 14
        for d in range(1, nd + 1):
            ws.column_dimensions[get_column_letter(3 + d)].width = 7
        for i in range(len(stat_headers)):
            ws.column_dimensions[get_column_letter(4 + nd + i)].width = 7.5
        ws.freeze_panes = 'D3'

        fairness_table(inp, roster).to_excel(xl, sheet_name='公平性檢查', index=False)
        pd.DataFrame(
            [{'姓名': n, '日期': d, '預班': c} for n, d, c in result.get('unmet', [])]
            or [{'姓名': '', '日期': '', '預班': '全部實現'}]
        ).to_excel(xl, sheet_name='未實現預班', index=False)
        weekend = [d for d in range(1, nd + 1) if is_wk[d]]
        pd.DataFrame([{
            '姓名': s['name'],
            '上月4-8': roster[s['name']].count('4-8'),
            '上月假日上班': sum(1 for d in weekend
                               if roster[s['name']][d - 1] not in REST_LABELS | {'Off'}),
            '上月L': roster[s['name']].count('L'),
        } for s in inp.staff]).to_excel(xl, sheet_name='下月帳本', index=False)
        pd.DataFrame({'說明': [
            f"求解狀態: {result['status']}（FEASIBLE = 可行解，不保證最公平）",
            '血腫/安寧分開排，僅 L 共用；支班僅手動指派。',
            '右側統計與下方人力分析皆為 Excel 動態公式，阿長微調後會自動重算。',
            '休假未達應休: ' + ('、'.join(f"{n}休{o}天(應休{r})" for n, o, r in result.get('off_below', [])) or '全員達標'),
        ]}).to_excel(xl, sheet_name='說明', index=False)
    return out.getvalue()


# ================= Streamlit 介面 =================
st.set_page_config(page_title="護理排班系統 v6.9", layout="wide")

st.markdown("""
    <style>
    [data-testid="stSidebar"] { left: unset; right: 0; border-left: 1px solid #f0f2f6; }
    [data-testid="stSidebarCollapsedControl"] { left: unset; right: 10px; }
    .stButton button { font-weight: bold; border-radius: 8px; cursor: default; }
    .magic-btn button { background-color: #ff4b4b; color: white; border: 2px solid #ff4b4b; }
    </style>
""", unsafe_allow_html=True)

st.title("🏥 智慧護理排班系統 (6.9 公平版 + 動態阿長 L 班聯動)")

DEFAULT_HEME = ['血腫-蔡O樺', '血腫-吳O茹', '血腫-張O葳', '血腫-葉O菁', '血腫-蔡O蓁', '血腫-呂O岑', '血腫-洪O蔚']
DEFAULT_PALL = ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁', '安寧-張O嘉', '安寧-沈O叡', '安寧-許O禎', '安寧-吳O萍', '安寧-劉O君', '安寧-鐘O淇', '安寧-洪O安', '安寧-陳O柔', '安寧-黃O柔', '安寧-李O軒', '安寧-徐O婷']
DEFAULT_HN = '護理長-林O穎'


def load_staff_data():
    data = {
        "heme": DEFAULT_HEME, "pall": DEFAULT_PALL, "hn": DEFAULT_HN,
        "heme_leaders": ['血腫-蔡O樺', '血腫-吳O茹', '血腫-張O葳'],
        "pall_leaders": ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁', '安寧-張O嘉'],
        "heme_n2": ['血腫-蔡O樺', '血腫-吳O茹', '血腫-張O葳', '血腫-葉O菁', '血腫-蔡O蓁'],
        "pall_n2": ['安寧-龔O如', '安寧-葉O敏', '安寧-潘O菁', '安寧-張O嘉', '安寧-沈O叡', '安寧-許O禎', '安寧-吳O萍', '安寧-劉O君'],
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
        except Exception:
            pass
    return data


def save_staff_data(data):
    try:
        with open('staff_v5.json', 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
    except Exception:
        pass


staff_data = load_staff_data()
heme_staff = staff_data.get('heme', DEFAULT_HEME)
pall_staff = staff_data.get('pall', DEFAULT_PALL)
if '安寧-徐O婷' not in pall_staff and '安寧-徐O婷' not in heme_staff:
    pall_staff = pall_staff + ['安寧-徐O婷']
hn_name = staff_data.get('hn', DEFAULT_HN)

heme_leaders = staff_data.get('heme_leaders', [])
pall_leaders = staff_data.get('pall_leaders', [])
heme_n2 = staff_data.get('heme_n2', [])
pall_n2 = staff_data.get('pall_n2', [])
staff_settings = staff_data.get('staff_settings', {})

active_staff = heme_staff + pall_staff
all_staff = active_staff + [hn_name]

if 'daily_shifts' not in st.session_state:
    st.session_state.daily_shifts = {n: {} for n in all_staff}
_default_attr = {name: attr for _g, name, _l, _s, attr in DEFAULT_STAFF}
if 'fixed' not in st.session_state:
    st.session_state.fixed = {n: _default_attr.get(n, "綜合 (D+E)") for n in all_staff}
else:
    st.session_state.fixed = {n: normalize_attr(st.session_state.fixed.get(n, _default_attr.get(n, "綜合 (D+E)"))) for n in all_staff}
if 'prev_status' not in st.session_state:
    st.session_state.prev_status = {n: {'shift': 'Off'} for n in all_staff}
if 'prev_streak' not in st.session_state:
    st.session_state.prev_streak = {n: 0 for n in all_staff}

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
        for d in range(1, num_days + 1):
            date_row[str(d)] = f"{month}/{d}"
        template_data.append(date_row)

        week_row = {"姓名": "星期", "屬性": "", "上月最後班": "", "月底連上天數": ""}
        weekdays_map = {0: '一', 1: '二', 2: '三', 3: '四', 4: '五', 5: '六', 6: '日'}
        for d in range(1, num_days + 1):
            week_row[str(d)] = weekdays_map[calendar.weekday(year, month, d)]
        template_data.append(week_row)

        for n in all_staff:
            row = {
                "姓名": n,
                "屬性": st.session_state.fixed.get(n, "綜合 (D+E)"),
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
                if wd >= 5:
                    worksheet.set_column(col_idx, col_idx, 6, weekend_format)
                else:
                    worksheet.set_column(col_idx, col_idx, 6, weekday_format)
            worksheet.freeze_panes(2, 4)

        st.download_button("📥 下載 Excel 預班表", output_template.getvalue(),
                           f"{year}年{month}月_打碼預班表.xlsx", type="primary", use_container_width=True)

        st.write("---")
        st.write("**第二步：上傳排好的 Excel**")
        uploaded_file = st.file_uploader("上傳 Excel 或 CSV", type=["xlsx", "csv"], label_visibility="collapsed")
        if uploaded_file is not None:
            if st.button("🚀 執行智慧匯入", use_container_width=True):
                try:
                    if uploaded_file.name.endswith('.csv'):
                        df_in = pd.read_csv(uploaded_file)
                    else:
                        df_in = pd.read_excel(uploaded_file)
                    df_in.columns = df_in.columns.astype(str).str.strip()
                    df_in = df_in.fillna("")
                    not_found_names = []
                    for index, row in df_in.iterrows():
                        name = str(row.get("姓名", "")).strip()
                        if not name or "星期" in name or "日期" in name or "總計" in name or "小計" in name or ("血腫" in name and "組" in name) or ("安寧" in name and "組" in name) or ("護理長" in name and "】" in name):
                            continue
                        if name not in all_staff:
                            not_found_names.append(name)
                            continue

                        prop_col = "屬性" if "屬性" in df_in.columns else ("班別" if "班別" in df_in.columns else ("固定班" if "固定班" in df_in.columns else None))
                        if prop_col:
                            new_fix = normalize_attr(row[prop_col])
                            st.session_state.fixed[name] = new_fix
                            st.session_state[f"fix_{name}"] = new_fix

                        last_col = "上月" if "上月" in df_in.columns else ("上月最後班" if "上月最後班" in df_in.columns else None)
                        if last_col:
                            new_lv = normalize_cell(row[last_col])
                            if new_lv in REST_LABELS or new_lv not in SHIFTS:
                                new_lv = 'Off'
                            st.session_state.prev_status[name] = {'shift': new_lv}
                            st.session_state[f"ps_{name}"] = new_lv

                        streak_col = "天數" if "天數" in df_in.columns else ("月底連上天數" if "月底連上天數" in df_in.columns else None)
                        if streak_col:
                            streak_val = str(row[streak_col]).strip()
                            try:
                                sv = int(float(streak_val))
                                st.session_state.prev_streak[name] = sv
                                st.session_state[f"streak_{name}"] = sv
                            except Exception:
                                st.session_state.prev_streak[name] = 0
                                st.session_state[f"streak_{name}"] = 0

                        st.session_state.daily_shifts[name] = {}
                        for d in range(1, num_days + 1):
                            col_str = str(d)
                            date_col_str = f"{month}/{d}"
                            val = ""
                            if col_str in df_in.columns:
                                val = str(row[col_str]).strip().upper()
                            elif date_col_str in df_in.columns:
                                val = str(row[date_col_str]).strip().upper()

                            if val:
                                val = normalize_cell(val)
                                if val in SHIFTS or val in ('D/E', 'E/4-8', '勿N', '勿D', '勿E', 'Off1', 'Off2', 'ACLS', '上課'):
                                    st.session_state.daily_shifts[name][d] = val
                    if not_found_names:
                        st.error(f"🚨 警告！Excel 裡這些名字對不上：{', '.join(not_found_names)}")
                    else:
                        st.success("✅ 匯入成功！")
                except Exception as e:
                    st.error(f"檔案讀取失敗: {e}")
                st.rerun()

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

    st.markdown("**🎈 行事曆與應休天數自動計算**")
    holiday_dates = st.multiselect("請勾選本月「國定假日」(系統會自動幫您加總至基本應休)", list(range(1, num_days + 1)))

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
    st.info("✓ 手排鎖死：手填格不准改，只填空白\n\n✓ 平日必排L，護理長M/Off/ND不動、空白日可上L補人力\n\n✓ 資深覆蓋兩組合併 (D/E/N各至少1名N2+)\n\n✓ 只有Off接N、N不接D、連續大夜上限4\n\n✓ D/8-12、E/4-8同類別\n\n✓ 4-8僅固定E與綜合班、組內平衡\n\n✓ Off①②優先權、未實現列清單\n\n✓ 血腫安寧分開、支班僅手動指派")

    st.write("---")
    st.write("🐣 **新人防撞班與訓練設定**")
    newbie_list = st.multiselect("選擇訓練人員 (連續訓練 + 跟資深同班 + 大夜訓練前一天Off；小夜訓練血腫可代替4-8、安寧維持2E+4-8)", active_staff)
    train_shift = st.selectbox("訓練班別", ['N', 'E'], index=0)
    train_days = st.number_input("訓練天數", 1, 7, 2)
    train_consecutive = st.checkbox("訓練連續天數", value=True)


def render_staff_card(name, year, month, is_hn=False):
    fix_status = normalize_attr(st.session_state.fixed.get(name, "綜合 (D+E)"))
    is_leader = name in heme_leaders or name in pall_leaders
    base_icon = "🌟" if is_leader else "🟢"
    icon = "👑" if is_hn else ("🐣" if "新" in fix_status else ("☀️" if "白" in fix_status else ("🌙" if "小" in fix_status else ("✨" if "大" in fix_status else base_icon))))

    with st.expander(f"{icon} {name}  |  狀態: {fix_status}", expanded=False):
        if not is_hn:
            c1, c2, c3 = st.columns([1, 1, 2])
            with c1:
                if f"ps_{name}" not in st.session_state:
                    st.session_state[f"ps_{name}"] = st.session_state.prev_status.get(name, {}).get('shift', 'Off')
                new_s = st.selectbox("上月最後天", ['Off', 'D', 'E', 'N', 'L', '支-D', '支-E', '支-N'], key=f"ps_{name}")
                st.session_state.prev_status[name] = {'shift': new_s}
            with c2:
                if f"streak_{name}" not in st.session_state:
                    st.session_state[f"streak_{name}"] = st.session_state.prev_streak.get(name, 0)
                st.session_state.prev_streak[name] = st.number_input("月底連上天數", 0, 15, key=f"streak_{name}")
            with c3:
                opts_f = ["固定白 (D)", "固定小 (E)", "固定大 (N)", "綜合 (D+E)", "新人 (純白班)", "新人訓練 (不排班)"]
                if f"fix_{name}" not in st.session_state:
                    cur = normalize_attr(st.session_state.fixed.get(name, "綜合 (D+E)"))
                    st.session_state[f"fix_{name}"] = cur if cur in opts_f else "綜合 (D+E)"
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
                        if day in holiday_dates:
                            label = "🔴" + label
                        st.button(label, key=f"b_{name}_{day}", type=btn_type, use_container_width=True)


tab_heme, tab_pall, tab_run = st.tabs(["🩸 血腫組", "🕊️ 安寧組", "🚀 產生班表"])

with tab_heme:
    for name in heme_staff:
        render_staff_card(name, year, month)

with tab_pall:
    for name in pall_staff:
        render_staff_card(name, year, month)
    st.divider()
    st.subheader("👩‍⚕️ 護理長 (手動排班)")
    render_staff_card(hn_name, year, month, is_hn=True)

with tab_run:
    if st.button("🚀 啟動排班", type="primary", use_container_width=True):
        with st.spinner("v6.9 運算中... (公平權重 + 連續訓練 + 帳本平衡)"):
            inp = RosterInput(int(year), int(month), list(holiday_dates))
            inp.rules['allowed_off_gap'] = int(allowed_off_gap)
            inp.rules['off_target'] = int(min_off_days)
            inp.rules['off_max'] = int(max_off_days)
            inp.rules['weights']['dev_48'] = max(100, int(balance_48_weight))
            for group, members in [('血腫', heme_staff), ('安寧', pall_staff), ('護理長', [hn_name])]:
                for n in members:
                    p_set = staff_settings.get(n, {})
                    inp.staff.append({
                        'group': group, 'name': n,
                        'leader': n in heme_leaders or n in pall_leaders or group == '護理長',
                        'senior': n in heme_n2 or n in pall_n2 or group == '護理長',
                        'attr': normalize_attr(st.session_state.fixed.get(n, "綜合 (D+E)")),
                        'max_w': int(p_set.get('max_w', 5)), 'max_o': int(p_set.get('max_o', 4)),
                        'prev': st.session_state.prev_status.get(n, {}).get('shift', 'Off'),
                        'prev_streak': int(st.session_state.prev_streak.get(n, 0)),
                    })
                    inp.requests[n] = dict(st.session_state.daily_shifts.get(n, {}))
                    inp.ledger[n] = {'prev_48': 0, 'prev_weekend_work': 0, 'prev_l': 0}

            inp.demand_by_day = {}
            for d in range(1, num_days + 1):
                wd = calendar.weekday(int(year), int(month), d)
                hol = d in holiday_dates
                if wd < 5 and not hol:
                    h = {'D': h_wd_d, 'E': h_wd_e, 'N': h_wd_n, '4-8': h_wd_48}
                elif wd == 5 and not hol:
                    h = {'D': h_sa_d, 'E': h_sa_e, 'N': h_sa_n, '8-12': h_sa_812}
                else:
                    h = {'D': h_su_d, 'E': h_su_e, 'N': h_su_n}
                if wd < 5 and not hol:
                    if wd == 4:
                        p = {'D': p_f_d, 'E': p_f_e, 'N': p_f_n, '4-8': p_f_48, '12-8': p_f_128}
                    elif p_split_enable:
                        if d < p_split_day:
                            p = {'D': p_mth_d_1, 'E': p_mth_e_1, 'N': p_mth_n_1, '4-8': p_mth_48_1, '12-8': p_mth_128_1}
                        else:
                            p = {'D': p_mth_d_2, 'E': p_mth_e_2, 'N': p_mth_n_2, '4-8': p_mth_48_2, '12-8': p_mth_128_2}
                    else:
                        p = {'D': p_mth_d, 'E': p_mth_e, 'N': p_mth_n, '4-8': p_mth_48, '12-8': p_mth_128}
                else:
                    p = {'D': p_we_d, 'E': p_we_e, 'N': p_we_n}
                inp.demand_by_day[d] = {'血腫': h, '安寧': p}

            inp.training = [{'name': n, 'shift': train_shift, 'days': int(train_days),
                             'consecutive': bool(train_consecutive)} for n in newbie_list]
            result = solve(inp)
            if result['roster'] is None:
                if 'INFEASIBLE' in str(result['status']):
                    st.error(f"❌ 無解 ({result['status']})，衝突如下，請改這些格子：")
                else:
                    st.error(f"⏳ 時間內未找到解 ({result['status']})，不代表無解；以下是目前查到的衝突：")
                for c in result.get('conflicts') or ['未找出單一衝突，可能是多條件互相卡住']:
                    st.write('• ' + c)
            else:
                st.success(f"✅ 排班完成（{result['status']}"
                           + ("，可行解不保證最公平" if result['status'] == 'FEASIBLE' else "，已證明最佳") + "）")
                if result.get('shortfalls'):
                    st.error("🚨 缺班：" + "、".join(f"{d}日{g}{sh}缺{v}" for g, d, sh, v in result['shortfalls']))
                if result.get('off_below'):
                    st.warning("🏖️ 休假未達應休：" + "、".join(f"{n}休{o}天(應休{r})" for n, o, r in result['off_below']))
                if result.get('hn_assist'):
                    st.info("👩‍⚕️ 阿長協助 L 日期：" + "、".join(f"{d}日" for d in result['hn_assist'])
                            + "（同仁 Leader 排不出才安排）")
                if result.get('unmet'):
                    st.warning("⚠️ 未實現預班：" + "、".join(f"{n} {d}日{c}" for n, d, c in result['unmet']))
                problems = validate(inp, result['roster'])
                if problems:
                    st.warning("獨立檢查提醒：")
                    for prob in problems[:30]:
                        st.write("- " + prob)
                rows = []
                for s in inp.staff:
                    row = {'組別': s['group'], '姓名': s['name'], '屬性': s['attr']}
                    for d in range(1, num_days + 1):
                        row[str(d)] = result['roster'][s['name']][d - 1]
                    rows.append(row)
                st.markdown("### 📊 排班結果總覽 (可左右滑動)")
                st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
                st.write("---")
                st.write("### 📊 本月公平性檢查")
                st.dataframe(fairness_table(inp, result['roster']), use_container_width=True, hide_index=True)
                st.download_button("📥 下載 v6.9 Excel (班表/公平性/未實現/下月帳本)",
                                   export_workbook(inp, result),
                                   f"{int(year)}年{int(month)}月_排班表_v69.xlsx",
                                   type="primary", use_container_width=True)
