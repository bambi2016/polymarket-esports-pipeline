# 热门跟单账号追踪 - 新需求实施计划

## 需求概述

1. 采集端：剔除总盈利 < 0 的用户
2. 前端：金额展示改为"万"单位（≥1万时）
3. 前端：去除"最高盈利"列
4. 前端：筛选条件不需要默认值

---

## 一、采集端修改

### 文件：`scripts/collect_leaderboard.py`

**修改位置**：`run_collect` 函数

**当前流程**：
```
1. 查日/周/月排行榜 → 过滤去重
2. 补全各周期数据  ← 在此步骤后插入剔除逻辑
3. 标记数据日期
4. 拉取持仓&个人资料&写入数据库
```

**修改方案**：在第 2 步完成后、第 3 步之前，加一段过滤逻辑：

```python
# ── 2.5 剔除总盈利 < 0 的用户 ──
# 此时 all_pnl 已通过补全步骤获取，可以作为 total_profit 的判断依据
before = len(all_candidates)
all_candidates = {
    wallet: entry
    for wallet, entry in all_candidates.items()
    if entry.get("all_pnl", 0) >= 0
}
after = len(all_candidates)
print(f"\n  → 剔除 total_profit < 0 的用户: {before} → {after} 人（剔除 {before - after} 人）")
```

**注意**：
- 第 2 步补全各周期数据时已获取了 `all_pnl`，所以此时可以判断
- 后续第 4 步的 `total_profit = entry.get("all_pnl", 0)` 保持不变，被剔除的用户自然不会再进入数据库

---

## 二、前端修改：金额展示"万"单位

### 文件：`webapp/templates/leaderboard_tracker.html`

**修改 `fmtMoney` 函数**（当前 lines 260-269）：

当前逻辑：
```javascript
function fmtMoney(n) {
    if (n == null || n === undefined) return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    let sign = n < 0 ? '-' : '';
    let abs = Math.abs(n);
    if (abs >= 1e6) return sign + (abs / 1e6).toFixed(2) + 'M';
    if (abs >= 1e3) return sign + (abs / 1e3).toFixed(1) + 'K';
    return sign + n.toFixed(0);
}
```

改为：
```javascript
function fmtMoney(n) {
    if (n == null || n === undefined) return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    let sign = n < 0 ? '-' : '';
    let abs = Math.abs(n);
    if (abs >= 10000) return sign + (abs / 10000).toFixed(2) + '万';
    return sign + abs.toFixed(2);
}
```

**变更说明**：
- 阈值从 1000/1000000 改为 10000
- 单位从 K/M 改为"万"
- 小于 1 万：保留 2 位小数显示（如 `1234.56`）
- 大于等于 1 万：以"万"为单位，保留 2 位小数（如 `1.22万`）

---

## 三、前端修改：去除"最高盈利"列

### 文件：`webapp/templates/leaderboard_tracker.html`

**删除以下内容**：

1. **表头**（当前 lines 147-149）：
```html
<th class="sortable" onclick="sortBy('max_profit')">
    最高盈利 <i class="bi bi-arrow-down-up" id="sortIcon-max_profit"></i>
</th>
```

2. **数据行**（当前 line 428）：
```html
<td class="${profitClass(item.max_profit)}">${fmtMoney(item.max_profit)}</td>
```

3. **colspan 调整**：将 `colspan="12"` 改为 `colspan="11"`（共 2 处，lines 174 和 410/442）

**采集端**：
- `_compute_max_profit` 函数调用保持不变（它不单独调用额外 API，而是与 `_fetch_positions` 共用）

---

## 四、前端修改：筛选条件无默认值

### 文件：`webapp/templates/leaderboard_tracker.html`

**1. 修改 ROI 输入框的 `value` 属性**（当前 lines 105-117）：

4 个 ROI 输入框从 `value="0"` 改为 `value=""`：
```html
<input type="number" class="form-control form-control-sm" id="minDayRoi" min="0" step="0.01" value="" placeholder="0">
<input type="number" class="form-control form-control-sm" id="minWeekRoi" min="0" step="0.01" value="" placeholder="0">
<input type="number" class="form-control form-control-sm" id="minMonthRoi" min="0" step="0.01" value="" placeholder="0">
<input type="number" class="form-control form-control-sm" id="minAllRoi" min="0" step="0.01" value="" placeholder="0">
```

**2. 修改 `parseRoiMin` 函数**（当前 lines 317-322）：

```javascript
function parseRoiMin(id) {
    const v = document.getElementById(id).value;
    if (v === '' || v == null) return null;
    const n = parseFloat(v);
    return isNaN(n) || n < 0 ? null : n;
}
```

**3. 修改 `collectFilters` 函数中的 ROI 收集逻辑**（当前 lines 334-341）：

```javascript
const dayRoi = parseRoiMin('minDayRoi');
const weekRoi = parseRoiMin('minWeekRoi');
const monthRoi = parseRoiMin('minMonthRoi');
const allRoi = parseRoiMin('minAllRoi');
if (dayRoi != null && dayRoi > 0) filters.min_day_roi = dayRoi;
if (weekRoi != null && weekRoi > 0) filters.min_week_roi = weekRoi;
if (monthRoi != null && monthRoi > 0) filters.min_month_roi = monthRoi;
if (allRoi != null && allRoi > 0) filters.min_all_roi = allRoi;
```

**4. 修改 `resetFilters` 函数**（当前 lines 347-352）：

```javascript
function resetFilters() {
    ['predMin', 'predMax', 'posMin', 'posMax'].forEach(id => document.getElementById(id).value = '');
    ['minDayRoi', 'minWeekRoi', 'minMonthRoi', 'minAllRoi'].forEach(id => document.getElementById(id).value = '');
    document.getElementById('joinAfter').value = '';
    loadEvents();
}
```

**5. 后端 `stats.py` 无需修改**：当前逻辑 `if min_day_roi and min_day_roi > 0` 已经正确处理了 `0` 的情况，但为了和前端对齐，可以改为 `if min_day_roi and min_day_roi > 0` → 实际效果不变，因为 `min_day_roi` 默认 0.0 时 `0 > 0` 为 False。

---

## 五、重启 webapp 验证

修改完成后，执行：
```bash
PYTHONPATH=/tmp/pydeps:. python3 -m uvicorn webapp.main:app --port 8001
```

---

## 影响范围总结

| 文件 | 修改类型 | 影响 |
|------|----------|------|
| `scripts/collect_leaderboard.py` | 新增过滤逻辑 | 采集时剔除总盈利<0的用户 |
| `webapp/templates/leaderboard_tracker.html` | 函数修改 + 删除列 + 默认值 | 前端展示调整 |
| 后端 `stats.py` / `routers/...py` | 无需修改 | - |