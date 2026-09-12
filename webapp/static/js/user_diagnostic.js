(() => {
    let currentWallet = '';
    let overviewRunId = '';
    let roiRunId = '';
    let chart = null;
    let overviewTimer = null;
    let roiTimer = null;

    const $ = (id) => document.getElementById(id);
    const money = (micros) => {
        const value = Number(micros || 0) / 1000000;
        return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' USDC';
    };
    const safe = (value) => String(value ?? '-');
    const shortText = (value) => {
        const text = safe(value);
        return text.length > 48 ? text.slice(0, 20) + '...' + text.slice(-18) : text;
    };
    const showError = (message) => window.showToast ? window.showToast(message, 'danger') : window.alert(message);

    function normalizeEpochSeconds(value) {
        const timestamp = Number(value || 0);
        if (!Number.isFinite(timestamp) || timestamp <= 0) return 0;
        return timestamp > 10000000000 ? timestamp / 1000 : timestamp;
    }

    function formatShanghaiDate(value, withTime = false) {
        const date = new Date(normalizeEpochSeconds(value) * 1000);
        if (Number.isNaN(date.getTime())) return '-';
        return new Intl.DateTimeFormat('zh-CN', {
            timeZone: 'Asia/Shanghai',
            year: 'numeric', month: '2-digit', day: '2-digit',
            ...(withTime ? { hour: '2-digit', minute: '2-digit', hour12: false } : {}),
        }).format(date);
    }

    function formatShanghaiDateTime(value) {
        const timestamp = Number(value || 0);
        const date = new Date(Number.isFinite(timestamp) ? timestamp : 0);
        if (Number.isNaN(date.getTime()) || date.getTime() <= 0) return '-';
        const parts = new Intl.DateTimeFormat('zh-CN', {
            timeZone: 'Asia/Shanghai',
            year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', second: '2-digit',
            hour12: false, hourCycle: 'h23',
        }).formatToParts(date).reduce((values, part) => {
            values[part.type] = part.value;
            return values;
        }, {});
        return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}:${parts.second}`;
    }

    function normalizePoints(points) {
        return (Array.isArray(points) ? points : []).map((point) => ({
            x: normalizeEpochSeconds(point.t ?? point.timestamp ?? point.time) * 1000,
            y: Number(point.p ?? point.pnl ?? point.value ?? 0),
        })).filter((point) => point.x > 0 && Number.isFinite(point.y));
    }

    function renderPnl(points) {
        const normalized = normalizePoints(points);
        $('userDiagnosticPnlEmpty').hidden = normalized.length > 0;
        if (chart) chart.destroy();
        if (!normalized.length || typeof Chart === 'undefined') return;
        chart = new Chart($('userDiagnosticPnlChart'), {
            type: 'line',
            data: { datasets: [{ data: normalized, parsing: false, borderColor: '#0d6efd', backgroundColor: 'rgba(13,110,253,.09)', borderWidth: 2, pointRadius: 0, fill: true, tension: .22 }] },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                interaction: { mode: 'index', intersect: false },
                plugins: { legend: { display: false }, tooltip: { callbacks: { title: (items) => items.length ? formatShanghaiDateTime(items[0].parsed.x) : '', label: (ctx) => Number(ctx.parsed.y).toFixed(2) + ' USDC' } } },
                scales: { x: { type: 'linear', ticks: { callback: (value) => formatShanghaiDate(value / 1000) }, grid: { display: false } }, y: { ticks: { callback: (value) => Number(value).toFixed(2) } } },
            },
        });
        const latest = normalized[normalized.length - 1].y;
        $('userDiagnosticLatestPnl').textContent = latest.toFixed(2) + ' USDC';
    }

    function renderPositions(items) {
        const rows = Array.isArray(items) ? items : [];
        $('userDiagnosticPositionCount').textContent = rows.length + ' 个';
        $('userDiagnosticPositionsBody').innerHTML = rows.map((item) => {
            const market = item.title || item.question || item.market || item.condition_id || '-';
            const outcome = item.outcome || item.outcome_name || item.asset || '-';
            const size = item.size ?? item.quantity ?? item.position_size;
            const value = item.current_value ?? item.value ?? item.position_value;
            const price = item.cur_price ?? item.current_price ?? item.price;
            return '<tr><td title="' + safe(market).replaceAll('"', '&quot;') + '">' + shortText(market) + '</td>'
                + '<td>' + shortText(outcome) + '</td><td class="text-end">' + safe(size) + '</td>'
                + '<td class="text-end">' + safe(value) + '</td><td class="text-end">' + safe(price) + '</td></tr>';
        }).join('') || '<tr><td colspan="5" class="text-center text-muted py-3">暂无生效持仓</td></tr>';
    }

    async function poll(runId, onDone, onError, timerName) {
        const response = await fetch('/api/user-diagnostic/status/' + encodeURIComponent(runId));
        const payload = await response.json();
        if (!response.ok || payload.code !== 0) throw new Error(payload.msg || '查询诊断任务失败');
        const task = payload.data || {};
        if (task.status === 'done') return onDone(task.result || {});
        if (task.status === 'error') return onError(task.error_msg || '诊断任务执行失败');
        window[timerName] = setTimeout(() => poll(runId, onDone, onError, timerName).catch(onError), 900);
    }

    async function loadOverview() {
        $('userDiagnosticLoading').hidden = false;
        $('userDiagnosticOverview').hidden = true;
        $('userDiagnosticPositions').hidden = true;
        const response = await fetch('/api/user-diagnostic/overview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ wallet: currentWallet }) });
        const payload = await response.json();
        if (!response.ok || payload.code !== 0) throw new Error(payload.msg || '创建用户诊断任务失败');
        overviewRunId = payload.run_id;
        await poll(overviewRunId, (result) => {
            $('userDiagnosticLoading').hidden = true;
            $('userDiagnosticOverview').hidden = false;
            $('userDiagnosticPositions').hidden = false;
            if ($('userDiagnosticActivity')) $('userDiagnosticActivity').hidden = false;
            $('userDiagnosticPnlSource').textContent = '数据来源：' + safe(result.pnl_source);
            renderPnl(result.pnl);
            renderPositions(result.positions);
        }, showError, 'overviewTimer');
    }

    function toShanghaiInputValue(date) {
        const parts = new Intl.DateTimeFormat('en-CA', {
            timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
            hour: '2-digit', minute: '2-digit', hour12: false, hourCycle: 'h23',
        }).formatToParts(date).reduce((values, part) => {
            values[part.type] = part.value;
            return values;
        }, {});
        return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
    }

    function clearRangeSelection() {
        document.querySelectorAll('.diagnostic-range-button').forEach((button) => button.classList.remove('active'));
    }

    function setQuickRange(days) {
        const end = new Date();
        end.setSeconds(0, 0);
        const start = new Date(end.getTime() - Number(days) * 86400000);
        $('userDiagnosticStartDate').value = toShanghaiInputValue(start);
        $('userDiagnosticEndDate').value = toShanghaiInputValue(end);
    }

    function renderRoi(result) {
        $('userDiagnosticRoiValue').textContent = result.roi_percent == null ? '不可计算' : Number(result.roi_percent).toFixed(2) + '%';
        $('userDiagnosticInvested').textContent = money(result.invested_usdc_micros);
        $('userDiagnosticProfit').textContent = money(result.profit_usdc_micros);
        $('userDiagnosticTotalPosition').textContent = money(result.total_position_usdc_micros);
        $('userDiagnosticAveragePosition').textContent = money(result.average_position_usdc_micros);
        $('userDiagnosticMaxPosition').textContent = money(result.max_position_usdc_micros);
        $('userDiagnosticPositionCountResult').textContent = safe(result.position_count) + ' 个';
        $('userDiagnosticPositionDefinition').textContent = safe(result.position_definition) + (result.complete ? '' : '；历史数据尚未完整，结果仅代表当前已同步范围');
        $('userDiagnosticRoiResult').hidden = false;
    }

    async function submitRoi(event) {
        event.preventDefault();
        const startDate = $('userDiagnosticStartDate').value;
        const endDate = $('userDiagnosticEndDate').value;
        if (!startDate || !endDate) return showError('请填写开始时间和结束时间');
        const button = $('userDiagnosticRoiButton');
        button.disabled = true;
        $('userDiagnosticRoiResult').hidden = true;
        $('userDiagnosticRoiStatus').hidden = false;
        $('userDiagnosticRoiStatus').textContent = '正在同步 Activity 并计算 ROI...';
        try {
            const response = await fetch('/api/user-diagnostic/roi', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ wallet: currentWallet, start_date: startDate, end_date: endDate }) });
            const payload = await response.json();
            if (!response.ok || payload.code !== 0) throw new Error(payload.msg || '创建 ROI 诊断任务失败');
            roiRunId = payload.run_id;
            await poll(roiRunId, (result) => { $('userDiagnosticRoiStatus').hidden = true; renderRoi(result); }, (message) => { $('userDiagnosticRoiStatus').textContent = message; showError(message); }, 'roiTimer');
        } catch (error) { $('userDiagnosticRoiStatus').textContent = error.message; showError(error.message); }
        finally { button.disabled = false; }
    }

    window.openUserDiagnostic = function (event) {
        if (event) event.preventDefault();
        const input = $('userDiagnosticInput');
        const value = String(input.value || '').trim();
        if (!value) return showError('请输入钱包地址或 Polymarket 用户链接');
        currentWallet = value;
        $('userDiagnosticWallet').textContent = value;
        $('userDiagnosticRoiForm').reset();
        clearRangeSelection();
        $('userDiagnosticRoiResult').hidden = true;
        $('userDiagnosticRoiStatus').hidden = true;
        bootstrap.Modal.getOrCreateInstance($('userDiagnosticModal')).show();
        loadOverview().catch((error) => { $('userDiagnosticLoading').textContent = error.message; showError(error.message); });
    };

    $('userDiagnosticRoiForm')?.addEventListener('submit', submitRoi);
    document.querySelectorAll('.diagnostic-range-button').forEach((button) => {
        button.addEventListener('click', () => {
            clearRangeSelection();
            button.classList.add('active');
            setQuickRange(button.dataset.days);
        });
    });
    ['userDiagnosticStartDate', 'userDiagnosticEndDate'].forEach((id) => {
        $(id)?.addEventListener('change', clearRangeSelection);
    });
    $('userDiagnosticModal')?.addEventListener('hidden.bs.modal', () => {
        if (overviewTimer) clearTimeout(overviewTimer);
        if (roiTimer) clearTimeout(roiTimer);
        if (chart) { chart.destroy(); chart = null; }
        currentWallet = '';
    });
})();
