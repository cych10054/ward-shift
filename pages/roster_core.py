"""護理排班核心 v6.9 — Excel 為唯一真相來源。

規則（依現場修正）:
- 血腫 / 安寧分開排，只有 L 共用；支-D/支-E/支-N 僅中央手動指派，系統不自動排。
- N/E 後隔天不可接早班類；早班類後隔天不可接 N（硬規則，含跨月）。
- N 接 E 不硬擋（人力不足），只加軟性罰分；連續大夜上限 4。
- D 與 8-12、E 與 4-8 為同一班別類別（4 小時 vs 8 小時），跳班只算大類。
- 4-8 僅固定 E 與綜合班人員可上，兩組分開平衡，含上月帳本。
- Off①/Off②/一般 Off/指定班為高權重軟約束，未實現會列清單，不會整張無解。
- ACLS / 上課算休假，保留標籤。
- 訓練為連續區塊，同組資深同班別，訓練日該組 4-8 需求折抵為 0。
"""
from __future__ import annotations

import calendar
import io
import json
from collections import Counter, defaultdict

import pandas as pd
from ortools.sat.python import cp_model

SHIFTS = ['Off', 'D', 'E', 'N', '12-8', '4-8', '8-12', '1-8', 'M', '公', 'L',
          '支-D', '支-E', '支-N']
IDX = {s: i for i, s in enumerate(SHIFTS)}
CAT = {'D': 'D', '8-12': 'D', 'L': 'D', '支-D': 'D', 'M': 'D', '公': 'D',
       'E': 'E', '12-8': 'E', '4-8': 'E', '1-8': 'E', '支-E': 'E',
       'N': 'N', '支-N': 'N'}
WISH_WEIGHT = {'Off1': 20000, 'Off2': 8000, 'Off': 3000, 'ACLS': 20000, '上課': 20000}
REST_LABELS = set(WISH_WEIGHT)

DEFAULT_STAFF = [
    # 組別, 姓名, Leader, 資深, 屬性
    ('血腫', '血腫-蔡O樺', True, True, '固定大 (N)'),
    ('血腫', '血腫-吳O茹', True, True, '無 (三班混合)'),
    ('血腫', '血腫-張O葳', True, True, '固定小 (E)'),
    ('血腫', '血腫-葉O菁', False, True, '固定白 (D)'),
    ('血腫', '血腫-蔡O蓁', False, True, '無 (三班混合)'),
    ('血腫', '血腫-呂O岑', False, False, '固定白 (D)'),
    ('血腫', '血腫-洪O蔚', False, False, '無 (三班混合)'),
    ('安寧', '安寧-龔O如', True, True, '固定小 (E)'),
    ('安寧', '安寧-葉O敏', True, True, '無 (三班混合)'),
    ('安寧', '安寧-潘O菁', True, True, '固定白 (D)'),
    ('安寧', '安寧-張O嘉', True, True, '固定大 (N)'),
    ('安寧', '安寧-沈O叡', False, True, '固定白 (D)'),
    ('安寧', '安寧-許O禎', False, True, '固定小 (E)'),
    ('安寧', '安寧-吳O萍', False, True, '無 (三班混合)'),
    ('安寧', '安寧-劉O君', False, True, '固定小 (E)'),
    ('安寧', '安寧-鐘O淇', False, False, '固定白 (D)'),
    ('安寧', '安寧-洪O安', False, False, '固定大 (N)'),
    ('安寧', '安寧-陳O柔', False, False, '固定白 (D)'),
    ('安寧', '安寧-黃O柔', False, False, '無 (三班混合)'),
    ('安寧', '安寧-李O軒', False, False, '固定大 (N)'),
    ('護理長', '護理長-林O穎', True, True, '無 (三班混合)'),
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
        'shortfall': 1000000, 'senior': 50000, 'leader_missing': 20000,
        'streak': 3000, 'fragmentation': 1500, 'n_to_e': 800,
        'dev_48': 600, 'weekend_dev': 500, 'category_change': 300,
        'off_gap': 1000, 'off_dev': 3000, 'l_dev': 600, 'surplus': 8000,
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
    aliases = {'48': '4-8', '18': '1-8', '128': '12-8', '812': '8-12',
               '行政': 'M', '公假': '公', 'LEADER': 'L',
               '支D': '支-D', '支E': '支-E', '支N': '支-N',
               'DE': 'D/E', 'E/48': 'E/4-8',
               '不N': '勿N', '不D': '勿D', '不E': '勿E'}
    return aliases.get(v, v)


def normalize_attr(val):
    v = str(val).strip().upper()
    if '前D後E' in v or '前白後小' in v:
        return '前D後E'
    if any(x in v for x in ('新', '純白')):
        return '新人 (純白班)'
    if any(x in v for x in ('D+E', 'DE混合', '白小')):
        return '混合 (D+E)'
    if any(x in v for x in ('E+N', 'EN混合', '小大')):
        return '混合 (E+N)'
    if any(x in v for x in ('D+N', 'DN混合', '白大')):
        return '混合 (D+N)'
    if v in ('D', '白', '固定白', '固定白 (D)'):
        return '固定白 (D)'
    if v in ('E', '小', '固定小', '固定小 (E)'):
        return '固定小 (E)'
    if v in ('N', '大', '固定大', '固定大 (N)'):
        return '固定大 (N)'
    return '無 (三班混合)'


def can_48(attr):
    """4-8 僅固定 E 與綜合班（含 D+E / E+N / 前D後E）可上。"""
    return ('固定小' in attr or '無' in attr or '混合 (D+E)' in attr
            or '混合 (E+N)' in attr or '前D後E' in attr)


def allowed_categories(attr, day, num_days):
    if '新人' in attr or '固定白' in attr:
        return {'D'}
    if '固定小' in attr:
        return {'E'}
    if '固定大' in attr:
        return {'N'}
    if '混合 (D+E)' in attr:
        return {'D', 'E'}
    if '混合 (E+N)' in attr:
        return {'E', 'N'}
    if '混合 (D+N)' in attr:
        return {'D', 'N'}
    if '前D後E' in attr:
        return {'D'} if day <= num_days // 2 else {'E'}
    return {'D', 'E', 'N'}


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
        self.unknown_cells = []

    @property
    def hn(self):
        return next((s for s in self.staff if s['group'] == '護理長'), None)

    @property
    def active(self):
        return [s for s in self.staff if s['group'] != '護理長']

    def required_off(self):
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
            'leader': _truthy(srow.get('可當Leader', '')) if srow is not None else False,
            'senior': _truthy(srow.get('資深(N2+)', '')) if srow is not None else False,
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

    # ---- 個人約束
    for s in active:
        n, attr = s['name'], s['attr']
        req = inp.requests.get(n, {})
        for d in range(1, nd + 1):
            code = req.get(d)
            # 屬性邊界（手動指定可覆蓋當日）
            allowed = allowed_categories(attr, d, nd)
            for sh in SHIFTS:
                if sh == 'Off':
                    continue
                if CAT[sh] not in allowed and code != sh:
                    m.Add(x[n, d, sh] == 0)
            # 4-8 資格
            if not can_48(attr) and code != '4-8':
                m.Add(x[n, d, '4-8'] == 0)
            # 手動專屬班別：M/公/支班/L 僅手動填才可排
            for sh in ('M', '公', '支-D', '支-E', '支-N'):
                if code != sh:
                    m.Add(x[n, d, sh] == 0)
            if code != 'L' and not s['leader']:
                m.Add(x[n, d, 'L'] == 0)
            # 勿 / either-or 為硬邊界
            if code in ('勿D', '勿E', '勿N'):
                banned = code[1]
                m.Add(sum(cat_vars(n, d, banned)) == 0)
            elif code == 'D/E':
                m.Add(sum(cat_vars(n, d, 'D') + cat_vars(n, d, 'E')) == 1)
                m.Add(x[n, d, 'L'] == 0)
            elif code == 'E/4-8':
                m.Add(x[n, d, 'E'] + x[n, d, '4-8'] == 1)
            elif code in REST_LABELS:
                miss = m.NewBoolVar(f'miss_{n}_{d}')
                m.Add(x[n, d, 'Off'] + miss >= 1)
                penalties.append((miss, WISH_WEIGHT[code]))
                wish_misses.append((n, d, code, miss))
            elif code in SHIFTS and code != 'Off':
                miss = m.NewBoolVar(f'miss_{n}_{d}')
                m.Add(x[n, d, code] + miss >= 1)
                penalties.append((miss, 5000))
                wish_misses.append((n, d, code, miss))

        # 跨月 + 時差硬規則
        prev_cat = CAT.get(s['prev'])
        if prev_cat in ('N', 'E'):
            m.Add(sum(cat_vars(n, 1, 'D')) == 0)
        if prev_cat == 'D':
            m.Add(sum(cat_vars(n, 1, 'N')) == 0)
        for d in range(1, nd):
            for prev_c, next_c in (('N', 'D'), ('E', 'D'), ('D', 'N')):
                m.Add(sum(cat_vars(n, d, prev_c)) + sum(cat_vars(n, d + 1, next_c)) <= 1)
            # N 接 E 軟罰分
            pen = m.NewBoolVar(f'n2e_{n}_{d}')
            m.Add(pen >= sum(cat_vars(n, d, 'N')) + sum(cat_vars(n, d + 1, 'E')) - 1)
            penalties.append((pen, W['n_to_e']))
            # 大類跳換
            for c1 in 'DEN':
                for c2 in 'DEN':
                    if c1 != c2:
                        ch = m.NewBoolVar(f'ch_{n}_{d}_{c1}{c2}')
                        m.Add(ch >= sum(cat_vars(n, d, c1)) + sum(cat_vars(n, d + 1, c2)) - 1)
                        penalties.append((ch, W['category_change']))

        # 連續大夜上限
        cap = inp.rules['max_consecutive_night']
        for d in range(1, nd - cap + 1):
            m.Add(sum(x[n, d + k, 'N'] + x[n, d + k, '支-N'] for k in range(cap + 1)) <= cap)

        # 連上 / 連休（含跨月連上）
        max_w, max_o = s['max_w'], s['max_o']
        for d in range(1, nd - max_w + 1):
            m.Add(sum(x[n, d + k, 'Off'] for k in range(max_w + 1)) >= 1)
        if s['prev_streak']:
            window = max(1, min(nd, max_w - s['prev_streak'] + 1))
            m.Add(sum(x[n, k, 'Off'] for k in range(1, window + 1)) >= 1)
        for d in range(1, nd - max_o + 1):
            m.Add(sum(x[n, d + k, 'Off'] for k in range(max_o + 1)) <= max_o)
        # 連上軟上限（max_w-1）罰分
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

        # 包班至少天數（以大類計）
        fixed_cat = None
        if '固定白' in attr or '新人' in attr:
            fixed_cat = 'D'
        elif '固定小' in attr:
            fixed_cat = 'E'
        elif '固定大' in attr:
            fixed_cat = 'N'
        if fixed_cat:
            m.Add(sum(sum(cat_vars(n, d, fixed_cat)) for d in range(1, nd + 1))
                  >= min(inp.rules['fixed_min_days'], nd))
        if '前D後E' in attr:
            mid = nd // 2
            m.Add(sum(sum(cat_vars(n, d, 'D')) for d in range(1, mid + 1))
                  + sum(sum(cat_vars(n, d, 'E')) for d in range(mid + 1, nd + 1))
                  >= min(inp.rules['fixed_min_days'], nd))

    # ---- 訓練：連續區塊 + 同組資深同班別 + 折抵 4-8
    training_day = {}   # (group, day) -> BoolVar 是否訓練日
    for t in inp.training:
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
            key = (group, d)
            if key not in training_day:
                training_day[key] = on[d]
            else:
                both = m.NewBoolVar(f'td_{group}_{d}')
                m.AddMaxEquality(both, [training_day[key], on[d]])
                training_day[key] = both

    # ---- 每日人力（兩組分開）+ 資深覆蓋（各組各大類）+ L 共用
    hn = inp.hn
    hn_req = inp.requests.get(hn['name'], {}) if hn else {}
    leaders = [s['name'] for s in active if s['leader']]
    for d in range(1, nd + 1):
        dtype = day_type(inp.year, inp.month, d, inp.holidays)
        is_weekday = calendar.weekday(inp.year, inp.month, d) < 5 and d not in inp.holidays
        for group, members in groups.items():
            demand = inp.demand.get((group, dtype), {})
            for sh, need in demand.items():
                if sh not in IDX:
                    continue
                target = need
                # 訓練日折抵 4-8；訓練班別需求 +1（訓練者額外）
                expr = sum(x[n, d, sh] for n in members)
                sf = m.NewIntVar(0, 30, f'sf_{group}_{d}_{sh}')
                surp = m.NewIntVar(0, 30, f'surp_{group}_{d}_{sh}')
                td = training_day.get((group, d))
                if sh == '4-8' and td is not None and need > 0:
                    # target = need * (1 - td)
                    m.Add(expr + sf - surp == need - need * td)
                else:
                    extra = sum(x[t['name'], d, sh] for t in inp.training
                                if t['name'] in members and t['shift'] == sh)
                    m.Add(expr + sf - surp == target + extra)
                shortfalls.append((group, d, sh, sf))
                surpluses.append(surp)
                penalties.append((sf, W['shortfall']))
                penalties.append((surp, W['surplus']))
            # 資深覆蓋（預設兩組合併，沿用 v6.7；rules senior_scope=group 改各組）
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
        # L：平日阿長 Off/M 時強制 1 名 Leader；阿長 L 時不重複；留白盡量排
        hn_code = hn_req.get(d, '')
        manual_l = sum(1 for n in names if inp.requests.get(n, {}).get(d) == 'L')
        if is_weekday:
            if hn_code in ('Off', 'Off1', 'Off2', 'M', 'ACLS', '上課'):
                m.Add(sum(x[n, d, 'L'] for n in names) <= max(1, manual_l))
                m.Add(sum(x[n, d, 'L'] for n in leaders) >= 1)
            elif hn_code == 'L':
                m.Add(sum(x[n, d, 'L'] for n in names) == manual_l)
            else:
                m.Add(sum(x[n, d, 'L'] for n in names) <= max(1, manual_l))
                sf = m.NewIntVar(0, 1, f'sfL_{d}')
                m.Add(sum(x[n, d, 'L'] for n in leaders) + sf >= 1)
                penalties.append((sf, W['leader_missing']))
        else:
            for n in names:
                if inp.requests.get(n, {}).get(d) != 'L':
                    m.Add(x[n, d, 'L'] == 0)

    # ---- 公平：休假總量 / 假日休 / 4-8（組內合格者）/ L
    req_off = inp.required_off()
    off_counts = {}
    for n in names:
        preset = sum(1 for c in inp.requests.get(n, {}).values() if c in REST_LABELS)
        offs = sum(x[n, d, 'Off'] for d in range(1, nd + 1))
        off_counts[n] = offs
        m.Add(offs >= max(req_off, min(preset, nd)))
        m.Add(offs <= max(req_off + 2, preset))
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
        total_48 = sum(inp.demand.get((group, day_type(inp.year, inp.month, d, inp.holidays)), {})
                       .get('4-8', 0) for d in range(1, nd + 1))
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

    m.Minimize(sum(expr * w for expr, w in penalties))
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(inp.rules['solve_seconds'])
    solver.parameters.num_search_workers = 8
    status = solver.Solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {'status': str(status), 'roster': None}

    roster = {}
    for s in inp.staff:
        n = s['name']
        if s['group'] == '護理長':
            roster[n] = [hn_req.get(d, 'Off') if hn_req.get(d) in SHIFTS else 'Off'
                         for d in range(1, nd + 1)]
        else:
            roster[n] = [next(sh for sh in SHIFTS if solver.Value(x[n, d, sh]))
                         for d in range(1, nd + 1)]
            # 還原休假標籤
            for d, code in inp.requests.get(n, {}).items():
                if code in ('ACLS', '上課') and roster[n][d - 1] == 'Off':
                    roster[n][d - 1] = code
    unmet = [(n, d, code) for n, d, code, var in wish_misses if solver.Value(var)]
    short = [(g, d, sh, solver.Value(v)) for g, d, sh, v in shortfalls if solver.Value(v)]
    return {'status': 'OPTIMAL' if status == cp_model.OPTIMAL else 'FEASIBLE',
            'roster': roster, 'unmet': unmet, 'shortfalls': short,
            'objective': solver.ObjectiveValue()}


# ---------------------------------------------------------------- 驗證 / 輸出
def validate(inp: RosterInput, roster):
    """獨立檢查（不看目標函數），回傳問題清單。"""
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
            demand = inp.demand.get((group, dtype), {})
            counts = Counter(roster[n][d - 1] for n in members)
            for sh, need in demand.items():
                if sh == '4-8' and any(
                        by_name[t['name']]['group'] == group
                        and roster[t['name']][d - 1] == t['shift']
                        for t in inp.training if t['name'] in roster):
                    continue  # 訓練日 4-8 折抵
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
    out = io.BytesIO()
    with pd.ExcelWriter(out, engine='openpyxl') as xl:
        rows = []
        for s in inp.staff:
            row = {'組別': s['group'], '姓名': s['name'], '屬性': s['attr']}
            for d in range(1, inp.num_days + 1):
                row[str(d)] = roster[s['name']][d - 1]
            rows.append(row)
        pd.DataFrame(rows).to_excel(xl, sheet_name='班表', index=False)
        fairness_table(inp, roster).to_excel(xl, sheet_name='公平性檢查', index=False)
        pd.DataFrame(
            [{'姓名': n, '日期': d, '預班': c} for n, d, c in result.get('unmet', [])]
            or [{'姓名': '', '日期': '', '預班': '全部實現'}]
        ).to_excel(xl, sheet_name='未實現預班', index=False)
        weekend = [d for d in range(1, inp.num_days + 1)
                   if calendar.weekday(inp.year, inp.month, d) >= 5 or d in inp.holidays]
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
            '阿長微調後可上傳回系統選「只檢查」驗證硬規則。',
        ]}).to_excel(xl, sheet_name='說明', index=False)
    return out.getvalue()
