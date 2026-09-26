(() => {
function positionSafeText(v) {
    return String(v || '').replace(/[&<>"']/g, ch => ({
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#39;',
    }[ch]));
}

function positionFmtMoney(n) {
    if (n == null || n === undefined || n === '') return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    const sign = n < 0 ? '-' : '';
    const abs = Math.abs(n);
    if (abs >= 10000) return sign + (abs / 10000).toFixed(2) + '万';
    return sign + abs.toFixed(2);
}

function positionFmtFullMoney(n) {
    if (n == null || n === undefined || n === '') return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    return n.toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
}

function positionFmtSignedUsd(n) {
    if (n == null || n === undefined || n === '') return '-';
    n = parseFloat(n);
    if (!Number.isFinite(n)) return '-';
    const sign = n < 0 ? '-' : '';
    return `${sign}$${Math.abs(n).toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    })}`;
}

function fmtPnlDate(timestamp) {
    const value = Number(timestamp || 0);
    if (!Number.isFinite(value) || value <= 0) return '-';
    const date = new Date(value * 1000);
    if (Number.isNaN(date.getTime())) return '-';
    return new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai',
        month: '2-digit',
        day: '2-digit',
        hour: positionsPnlFidelity === '1h' ? '2-digit' : undefined,
        minute: positionsPnlFidelity === '1h' ? '2-digit' : undefined,
        hour12: false,
    }).format(date);
}

function fmtPnlAxisDate(timestamp) {
    const value = Number(timestamp || 0);
    if (!Number.isFinite(value) || value <= 0) return '-';
    const date = new Date(value * 1000);
    if (Number.isNaN(date.getTime())) return '-';
    const parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
    }).formatToParts(date);
    const map = {};
    parts.forEach(part => {
        if (part.type !== 'literal') map[part.type] = part.value;
    });
    return `${map.year}-${map.month}-${map.day}`;
}

function showPositionStatus(message, type = 'success', options = {}) {
    if (window.showToast) {
        window.showToast(message, type, options);
    } else if (message) {
        console.log(message);
    }
}

async function copyPositionTextToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
        return;
    }
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.style.position = 'fixed';
    textarea.style.left = '-9999px';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    document.execCommand('copy');
    textarea.remove();
}

let currentPositionsWallet = '';
let currentPositionsName = '';
let currentPositionsTab = 'active';
let currentClosedPositionsSort = { by: 'end_time', dir: 'desc' };
let positionsSubpageRequestInFlight = false;
let positionsActivityOffset = 0;
const POSITIONS_ACTIVITY_PAGE_SIZE = 10;
let positionsRawActivityOffset = 0;
let positionsRawActivityRequestInFlight = false;
const POSITIONS_RAW_ACTIVITY_PAGE_SIZE = 20;
let currentPositionsItems = [];
let currentSelfWallet = '';
let currentSelfWalletLoaded = false;
let currentSelfPositionsByCondition = new Map();
let selfPositionsLoadSeq = 0;
let positionsStatusTimer = null;
let positionsRequestInFlight = false;
let selectedPositionRowKey = '';
let selectedOrderPosition = null;
let selectedOrderPreview = null;
let orderPreviewTimer = null;
let positionMetaBatchTimer = null;
let positionOrderChartAbort = null;
let currentPositionOrderChartPoints = [];
let currentPositionOrderChartDrawPoints = [];
let positionOrderChartTimer = null;
let positionOrderChartRefreshUntil = 0;
let positionOrderChartLoading = false;
let positionsPnlInterval = 'all';
let positionsPnlFidelity = '1d';
let positionsPnlSeq = 0;
let currentPositionsPnlPoints = [];
let currentPositionsPnlDrawPoints = [];

function normalizeDateInput(value) {
    if (value == null) return '';
    let text = String(value).trim();
    if (!text) return '';
    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\+\d{2}$/.test(text)) {
        text = text.replace(' ', 'T').replace(/\+(\d{2})$/, '+$1:00');
    } else if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(text)) {
        text = text.replace(' ', 'T') + 'Z';
    } else if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+\d{2}$/.test(text)) {
        text = text.replace(/\+(\d{2})$/, '+$1:00');
    }
    return text;
}

function parsePositionDate(value) {
    const normalized = normalizeDateInput(value);
    if (!normalized) return null;
    const date = new Date(normalized);
    return isNaN(date.getTime()) ? null : date;
}

function fmtDateTimeMinute(t) {
    if (t == null || t === '') return '-';
    let date = null;
    const numeric = Number(t);
    if (Number.isFinite(numeric) && String(t).trim() !== '') {
        // 纯数字时间戳：10 位秒级（<1e12）或 13 位毫秒级
        date = new Date(numeric < 1000000000000 ? numeric * 1000 : numeric);
        if (isNaN(date.getTime())) date = null;
    }
    if (!date) {
        const normalized = normalizeDateInput(t);
        if (!normalized) return '-';
        date = new Date(normalized);
    }
    if (isNaN(date.getTime())) {
        const text = String(t || '').trim();
        return text.length >= 16 ? text.slice(0, 16).replace('T', ' ') : text || '-';
    }
    const parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
    }).formatToParts(date);
    const map = {};
    parts.forEach(part => {
        if (part.type !== 'literal') map[part.type] = part.value;
    });
    return `${map.year}-${map.month}-${map.day} ${map.hour}:${map.minute}`;
}

function formatDurationCN(ms) {
    if (ms == null || ms < 0) return '-';
    let total = Math.floor(ms / 1000);
    const days = Math.floor(total / 86400);
    total -= days * 86400;
    const hours = Math.floor(total / 3600);
    total -= hours * 3600;
    const minutes = Math.floor(total / 60);
    const seconds = total - minutes * 60;
    const parts = [];
    if (days > 0) parts.push(days + '天');
    if (hours > 0 || parts.length > 0) parts.push(hours + '时');
    const minuteSecond = `${minutes}分${String(seconds).padStart(2, '0')}秒`;
    if (parts.length > 0) {
        parts.push(minuteSecond);
        return parts.join(' ');
    }
    if (minutes > 0) return minuteSecond;
    return `${seconds}秒`;
}

function isPositionEndedPrice(currentPrice) {
    return !isNaN(currentPrice) && (currentPrice < 0.01 || currentPrice > 0.993);
}

function getPositionStatusMeta(pos, now = new Date()) {
    const currentPrice = parseFloat(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price ?? pos?.price ?? pos?.current_value_price ?? NaN);
    if (isPositionEndedPrice(currentPrice)) {
        return {
            state: 'ended',
            text: '已结束',
            className: 'position-status-ended',
        };
    }

    const startDate = parsePositionDate(pos?.eventStartTime || '');
    if (!startDate) {
        return {
            state: 'unknown',
            text: '-',
            className: 'position-status-upcoming',
        };
    }

    const diff = startDate.getTime() - now.getTime();
    if (diff > 0) {
        return {
            state: 'upcoming',
            text: '未开始 ' + formatDurationCN(diff),
            className: 'position-status-upcoming',
        };
    }

    return {
        state: 'live',
        text: '进行中 ' + formatDurationCN(now.getTime() - startDate.getTime()),
        className: 'position-status-live',
    };
}

function renderPositionStatusHtml(pos) {
    const meta = getPositionStatusMeta(pos);
    return `<span class="position-status-pill ${meta.className}">
        <span>${positionSafeText(meta.text)}</span>
    </span>`;
}

function updatePositionStatusCells() {
    document.querySelectorAll('#positionsTableBody .position-status-cell').forEach(cell => {
        const pos = {
            eventStartTime: cell.dataset.eventStartTime || '',
            curPrice: cell.dataset.curPrice || '',
            current_price: cell.dataset.curPrice || '',
        };
        cell.innerHTML = renderPositionStatusHtml(pos);
    });
}

function startPositionStatusTimer() {
    stopPositionStatusTimer();
    positionsStatusTimer = setInterval(updatePositionStatusCells, 1000);
}

function stopPositionStatusTimer() {
    if (positionsStatusTimer) {
        clearInterval(positionsStatusTimer);
        positionsStatusTimer = null;
    }
}

async function copyPositionMarketName(name, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    const marketName = String(name || '').trim();
    if (!marketName) {
        showPositionStatus('当前市场没有可复制的名称', 'warning', { id: 'copyPositionMarketName' });
        return;
    }
    try {
        await copyPositionTextToClipboard(marketName);
        showPositionStatus('已复制市场名称', 'success', { id: 'copyPositionMarketName' });
    } catch (e) {
        showPositionStatus('复制失败: ' + e.message, 'danger', { id: 'copyPositionMarketName' });
    }
}

function setPositionsTabUi(tab) {
    currentPositionsTab = tab;
    document.querySelectorAll('.positions-subtab').forEach(button => {
        const selected = button.dataset.positionTab === tab;
        button.classList.toggle('active', selected);
        button.setAttribute('aria-selected', selected ? 'true' : 'false');
    });
    const active = tab === 'active';
    const closed = tab === 'closed';
    const activity = tab === 'activity';
    const rawActivity = tab === 'raw-activity';
    document.getElementById('positionsRefreshBtn').title = active ? '刷新生效持仓' : (closed ? '刷新结束持仓' : (activity ? '刷新交易仓位汇总' : '刷新交易记录'));
    document.getElementById('positionOrderPanel').classList.toggle('d-none', !active);
    document.getElementById('positionOrderChartPanel').classList.toggle('d-none', !active);
    document.getElementById('positionsLoading').classList.toggle('d-none', !active);
    document.getElementById('positionsError').classList.toggle('d-none', !active);
    document.getElementById('positionsEmpty').classList.toggle('d-none', !active);
    document.getElementById('positionsTableWrap').classList.toggle('d-none', !active);
    document.getElementById('positionsSubpageLoading').classList.toggle('d-none', !(closed || activity));
    document.getElementById('positionsSubpageError').classList.toggle('d-none', !(closed || activity));
    document.getElementById('positionsSubpageEmpty').classList.toggle('d-none', !closed);
    // 结束持仓/交易仓位汇总 都渲染到 positionsActivityList（卡片式列表）；
    // positionsSubpageTableWrap 是通用表格容器，当前子页面不再使用，保持隐藏。
    document.getElementById('positionsSubpageTableWrap').classList.toggle('d-none', true);
    document.getElementById('positionsActivityList').classList.toggle('d-none', !(closed || activity));
    document.getElementById('positionsActivityPagination').classList.toggle('d-none', !activity);
    document.getElementById('positionsRawActivityLoading').classList.toggle('d-none', !rawActivity);
    document.getElementById('positionsRawActivityError').classList.toggle('d-none', !rawActivity);
    document.getElementById('positionsRawActivityEmpty').classList.toggle('d-none', !rawActivity);
    document.getElementById('positionsRawActivityWrap').classList.toggle('d-none', !rawActivity);
    updatePositionsPanelChrome(tab);
    resetPositionsSummary(tab);
}

function isPositionsDetailPage() {
    return Boolean(window.POSITIONS_DETAIL_PAGE);
}

function positionsTabLabel(tab = currentPositionsTab) {
    if (tab === 'closed') return '结束持仓';
    if (tab === 'activity') return '交易仓位汇总';
    if (tab === 'raw-activity') return '交易记录';
    return '生效持仓';
}

function updatePositionsPanelChrome(tab = currentPositionsTab, countText = '') {
    const title = positionsTabLabel(tab);
    const namePrefix = currentPositionsName ? `${currentPositionsName}的 ` : '';
    document.getElementById('positionsPanelTitle').textContent = namePrefix + title;
    document.getElementById('positionsPanelCount').textContent = countText || '加载中...';
    document.getElementById('positionsPanelWallet').textContent = currentPositionsWallet ? '钱包：' + currentPositionsWallet : '';
    document.getElementById('positionsPanelSource').textContent = '来源：POLYMARKET';
}

function openPositionsDetailPage(wallet, userName, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    const normalizedWallet = String(wallet || '').trim();
    if (!normalizedWallet) return;
    const params = new URLSearchParams({
        wallet: normalizedWallet,
        user_name: String(userName || '').trim(),
    });
    const url = '/positions-management/detail?' + params.toString();
    window.open(url, '_blank', 'noopener,noreferrer');
}

function resetPositionsSummary(tab = currentPositionsTab) {
    const countLabel = document.getElementById('positionsSummaryCountLabel');
    const currentLabel = document.getElementById('positionsSummaryCurrentLabel');
    const buyLabel = document.getElementById('positionsSummaryBuyLabel');
    if (tab === 'closed') {
        countLabel.textContent = '结束持仓';
        currentLabel.textContent = '已实现盈亏（USDC）';
        buyLabel.textContent = '数量合计';
    } else if (tab === 'activity') {
        countLabel.textContent = '交易仓位';
        currentLabel.textContent = '投资金额（USDC）';
        buyLabel.textContent = '净现金收益（USDC）';
    } else if (tab === 'raw-activity') {
        countLabel.textContent = '交易记录';
        currentLabel.textContent = '当前页（USDC）';
        buyLabel.textContent = '金额合计（USDC）';
    } else {
        countLabel.textContent = '生效持仓';
        currentLabel.textContent = '当前价值（USDC）';
        buyLabel.textContent = '买入价值（USDC）';
    }
    document.getElementById('positionsSummaryCount').textContent = '-';
    document.getElementById('positionsSummaryCurrentValue').textContent = '-';
    document.getElementById('positionsSummaryBuyValue').textContent = '-';
}

function setPositionsPnlRangeUi() {
    document.querySelectorAll('.positions-pnl-ranges button').forEach(button => {
        const selected = button.dataset.pnlInterval === positionsPnlInterval
            && button.dataset.pnlFidelity === positionsPnlFidelity;
        button.classList.toggle('active', selected);
    });
}

function normalizePositionsPnlPoints(data) {
    const raw = Array.isArray(data) ? data : (Array.isArray(data?.history) ? data.history : []);
    return raw.map(item => {
        const t = Number(item?.t ?? item?.timestamp ?? item?.time ?? 0);
        const p = Number(item?.p ?? item?.pnl ?? item?.value ?? item?.profit ?? 0);
        return { t, p };
    }).filter(item => Number.isFinite(item.t) && item.t > 0 && Number.isFinite(item.p))
        .sort((a, b) => a.t - b.t);
}

function setPositionsPnlPlaceholder(text) {
    const placeholder = document.getElementById('positionsPnlPlaceholder');
    if (!placeholder) return;
    placeholder.textContent = text || '';
    placeholder.style.display = text ? 'flex' : 'none';
}

function updatePositionsPnlValue(points) {
    const valueEl = document.getElementById('positionsPnlValue');
    const subtitleEl = document.getElementById('positionsPnlSubtitle');
    if (!valueEl || !subtitleEl) return;
    if (!points.length) {
        valueEl.textContent = '-';
        valueEl.classList.remove('negative');
        subtitleEl.textContent = '暂无数据';
        return;
    }
    const last = points[points.length - 1];
    valueEl.textContent = positionFmtSignedUsd(last.p);
    valueEl.classList.toggle('negative', last.p < 0);
    subtitleEl.textContent = positionsPnlInterval === 'all' ? '历史累计' : '区间累计';
}

function drawPositionsPnlAxisOnCanvas(ctx, points, width, height) {
    if (!ctx || !points || points.length < 2) return;
    const lastIndex = points.length - 1;
    const indexes = [0, 0.25, 0.5, 0.75].map(ratio => Math.round(lastIndex * ratio));
    const y = height - 9;
    ctx.save();
    ctx.font = '700 11px ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    indexes.forEach(index => {
        const point = points[Math.max(0, Math.min(lastIndex, index))];
        const label = fmtPnlAxisDate(point.t);
        const x = Math.max(24, Math.min(width - 24, point.x || 0));
        const textWidth = ctx.measureText(label).width;
        const padX = 6;
        const padY = 2;
        const boxW = textWidth + padX * 2;
        const boxH = 15;
        const boxX = Math.max(2, Math.min(width - boxW - 2, x - boxW / 2));
        const boxY = y - boxH / 2;
        ctx.fillStyle = 'rgba(255, 255, 255, 0.88)';
        ctx.strokeStyle = 'rgba(210, 220, 235, 0.95)';
        ctx.lineWidth = 1;
        if (ctx.roundRect) {
            ctx.beginPath();
            ctx.roundRect(boxX, boxY, boxW, boxH, 5);
            ctx.fill();
            ctx.stroke();
        } else {
            ctx.fillRect(boxX, boxY, boxW, boxH);
            ctx.strokeRect(boxX, boxY, boxW, boxH);
        }
        ctx.fillStyle = '#506174';
        ctx.fillText(label, x, y + 0.5);
    });
    ctx.restore();
}

function drawPositionsPnlChart(points = currentPositionsPnlPoints) {
    const canvas = document.getElementById('positionsPnlChart');
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(320, Math.floor(rect.width || canvas.clientWidth || 900));
    const height = Math.max(160, Math.floor(rect.height || canvas.clientHeight || 180));
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    currentPositionsPnlDrawPoints = [];
    updatePositionsPnlValue(points);
    if (!points || points.length < 2) {
        setPositionsPnlPlaceholder(points && points.length ? '' : '暂无盈亏曲线数据');
        return;
    }
    setPositionsPnlPlaceholder('');

    const padX = 2;
    const padTop = 18;
    const padBottom = 18;
    const minP = Math.min(...points.map(point => point.p));
    const maxP = Math.max(...points.map(point => point.p));
    const range = Math.max(1, maxP - minP);
    const xStep = (width - padX * 2) / Math.max(1, points.length - 1);
    const yFor = value => padTop + (maxP - value) / range * (height - padTop - padBottom);
    const drawPoints = points.map((point, idx) => ({
        ...point,
        x: padX + idx * xStep,
        y: yFor(point.p),
    }));
    currentPositionsPnlDrawPoints = drawPoints;

    const areaGradient = ctx.createLinearGradient(0, padTop, 0, height);
    areaGradient.addColorStop(0, 'rgba(41, 91, 255, 0.20)');
    areaGradient.addColorStop(0.75, 'rgba(126, 83, 235, 0.05)');
    areaGradient.addColorStop(1, 'rgba(126, 83, 235, 0)');
    ctx.beginPath();
    ctx.moveTo(drawPoints[0].x, height - padBottom);
    drawPoints.forEach(point => ctx.lineTo(point.x, point.y));
    ctx.lineTo(drawPoints[drawPoints.length - 1].x, height - padBottom);
    ctx.closePath();
    ctx.fillStyle = areaGradient;
    ctx.fill();

    const lineGradient = ctx.createLinearGradient(0, 0, width, 0);
    lineGradient.addColorStop(0, '#7b4ce2');
    lineGradient.addColorStop(1, '#2454ff');
    ctx.beginPath();
    drawPoints.forEach((point, idx) => {
        if (idx === 0) ctx.moveTo(point.x, point.y);
        else ctx.lineTo(point.x, point.y);
    });
    ctx.strokeStyle = lineGradient;
    ctx.lineWidth = 3.2;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    ctx.stroke();
    drawPositionsPnlAxisOnCanvas(ctx, drawPoints, width, height);
}

async function loadPositionsPnl({ silent = false } = {}) {
    if (!currentPositionsWallet) return;
    const seq = ++positionsPnlSeq;
    setPositionsPnlRangeUi();
    if (!silent) setPositionsPnlPlaceholder('加载盈亏曲线...');
    try {
        const params = new URLSearchParams({
            wallet: currentPositionsWallet,
            interval: positionsPnlInterval,
            fidelity: positionsPnlFidelity,
        });
        const resp = await fetch('/api/followed-accounts/pnl?' + params.toString());
        const result = await resp.json();
        if (seq !== positionsPnlSeq) return;
        if (result.code !== 0) throw new Error(result.msg || '加载盈亏曲线失败');
        currentPositionsPnlPoints = normalizePositionsPnlPoints(result.data);
        drawPositionsPnlChart(currentPositionsPnlPoints);
    } catch (e) {
        if (seq === positionsPnlSeq) {
            currentPositionsPnlPoints = [];
            drawPositionsPnlChart([]);
            setPositionsPnlPlaceholder('盈亏曲线加载失败');
        }
    }
}

function switchPositionsPnlRange(interval, fidelity, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    positionsPnlInterval = interval || 'all';
    positionsPnlFidelity = fidelity || '1d';
    loadPositionsPnl();
}

function handlePositionsPnlMouseMove(event) {
    const tooltip = document.getElementById('positionsPnlTooltip');
    const canvas = document.getElementById('positionsPnlChart');
    if (!tooltip || !canvas || !currentPositionsPnlDrawPoints.length) return;
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    let best = currentPositionsPnlDrawPoints[0];
    let bestDist = Math.abs(best.x - x);
    for (const point of currentPositionsPnlDrawPoints) {
        const dist = Math.abs(point.x - x);
        if (dist < bestDist) {
            best = point;
            bestDist = dist;
        }
    }
    // 动态展示到左上角盈亏数字区：数值 = 悬浮点价格，副标题 = 悬浮点时间
    const valueEl = document.getElementById('positionsPnlValue');
    const subtitleEl = document.getElementById('positionsPnlSubtitle');
    if (valueEl) {
        valueEl.textContent = positionFmtSignedUsd(best.p);
        valueEl.classList.toggle('negative', best.p < 0);
    }
    if (subtitleEl) subtitleEl.textContent = fmtPnlDate(best.t);
    tooltip.innerHTML = `${positionSafeText(fmtPnlDate(best.t))}<span class="pnl">${positionSafeText(positionFmtSignedUsd(best.p))}</span>`;
    tooltip.style.display = 'block';
    tooltip.style.left = `${Math.max(70, Math.min(rect.width - 70, best.x))}px`;
    tooltip.style.top = `${Math.max(44, best.y)}px`;
}

function clearPositionsPnlChart() {
    positionsPnlSeq += 1;
    currentPositionsPnlPoints = [];
    currentPositionsPnlDrawPoints = [];
    updatePositionsPnlValue([]);
    setPositionsPnlPlaceholder('加载盈亏曲线...');
    const tooltip = document.getElementById('positionsPnlTooltip');
    if (tooltip) tooltip.style.display = 'none';
    const canvas = document.getElementById('positionsPnlChart');
    if (canvas) {
        const ctx = canvas.getContext('2d');
        ctx.clearRect(0, 0, canvas.width, canvas.height);
    }
}

function updateActivePositionsSummary(items) {
    let currentValue = 0;
    let buyValue = 0;
    for (const pos of items || []) {
        currentValue += parseUsdLikeValue(pos?.currentValue ?? pos?.current_value ?? pos?.position_value ?? pos?.value) || 0;
        buyValue += getPositionBuyValue(pos) || 0;
    }
    const count = (items || []).length;
    const totalPnl = currentValue - buyValue;
    const summaryEl = document.getElementById('positionsCurrentValueSummary');
    if (summaryEl) {
        summaryEl.textContent = (totalPnl >= 0 ? '+' : '') + positionFmtFullMoney(totalPnl);
        summaryEl.className = 'positions-head-summary ' + (totalPnl >= 0 ? 'positions-pnl-positive' : 'positions-pnl-negative');
    }
    updatePositionsPanelChrome('active', `共 ${count} 条持仓`);
    document.getElementById('positionsSummaryCount').textContent = String(count);
    document.getElementById('positionsSummaryCurrentValue').textContent = positionFmtFullMoney(currentValue);
    document.getElementById('positionsSummaryBuyValue').textContent = positionFmtFullMoney(buyValue);
}

function updateSubpagePositionsSummary(items, tab, serverSummary = null) {
    let amountTotal = 0;
    let sizeTotal = 0;
    for (const item of items || []) {
        if (tab === 'closed') {
            amountTotal += parseUsdLikeValue(item?.realizedPnl ?? item?.realized_pnl ?? item?.realizedPnlUsd) || 0;
            sizeTotal += parseUsdLikeValue(item?.size ?? item?.quantity) || 0;
        } else if (tab === 'activity') {
            amountTotal += parseUsdLikeValue(item?.investedUsdc) || 0;
            sizeTotal += parseUsdLikeValue(item?.netCashPnl) || 0;
        } else {
            amountTotal += parseUsdLikeValue(item?.usdcSize ?? item?.usdc_size ?? item?.amount) || 0;
            sizeTotal += parseUsdLikeValue(item?.size ?? item?.quantity ?? item?.shares) || 0;
        }
    }
    const count = tab === 'activity' && serverSummary
        ? Number(serverSummary.total || 0)
        : (items || []).length;
    if (tab === 'activity' && serverSummary?.summary) {
        amountTotal = parseUsdLikeValue(serverSummary.summary.investedUsdc) || 0;
        sizeTotal = parseUsdLikeValue(serverSummary.summary.netCashPnl) || 0;
    }
    updatePositionsPanelChrome(tab, tab === 'activity' ? `共 ${count} 个交易仓位` : `共 ${count} 条记录`);
    document.getElementById('positionsSummaryCount').textContent = String(count);
    document.getElementById('positionsSummaryCurrentValue').textContent = positionFmtFullMoney(amountTotal);
    document.getElementById('positionsSummaryBuyValue').textContent = tab === 'activity'
        ? positionFmtFullMoney(sizeTotal)
        : sizeTotal.toLocaleString('zh-CN', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        });
}

function hidePositionPanels() {
    document.getElementById('positionsLoading').classList.add('d-none');
    document.getElementById('positionsError').classList.add('d-none');
    document.getElementById('positionsEmpty').classList.add('d-none');
    document.getElementById('positionsTableWrap').classList.add('d-none');
    closePositionOrderPanel();
}

function pickPositionText(pos, keys, fallback = '-') {
    for (const key of keys) {
        const value = pos?.[key];
        if (value != null && String(value).trim() !== '') return String(value);
    }
    return fallback;
}

function parseUsdLikeValue(value) {
    if (value == null || value === '') return null;
    if (typeof value === 'number') return value;
    let text = String(value).trim().replace(/^\$/, '').replace(/,/g, '');
    let mult = 1;
    const suffix = text.slice(-1).toUpperCase();
    if (suffix === 'K') {
        mult = 1000;
        text = text.slice(0, -1);
    } else if (suffix === 'M') {
        mult = 1000000;
        text = text.slice(0, -1);
    }
    const num = parseFloat(text);
    return isNaN(num) ? null : num * mult;
}

function pickPositionMoney(pos, keys) {
    for (const key of keys) {
        const value = pos?.[key];
        const parsed = parseUsdLikeValue(value);
        if (parsed != null) return positionFmtMoney(parsed);
    }
    return '-';
}

function pickPositionRaw(pos, keys) {
    for (const key of keys) {
        const value = pos?.[key];
        if (value != null && String(value).trim() !== '') return String(value);
    }
    return '-';
}

function selectPositionRow(row) {
    if (!row) return;
    if (row.classList.contains('position-own-holding-detail-row')) {
        row = row.previousElementSibling;
        if (!row) return;
    }
    document.querySelectorAll('#positionsTableBody tr.position-row-selected').forEach(item => {
        item.classList.remove('position-row-selected');
    });
    row.classList.add('position-row-selected');
    if (row.nextElementSibling?.classList?.contains('position-own-holding-detail-row')) {
        row.nextElementSibling.classList.add('position-row-selected');
    }
    selectedPositionRowKey = row.dataset.positionKey || '';
}

function selectPositionRowByIndex(index) {
    const row = document.querySelector(`#positionsTableBody tr[data-position-index="${Number(index)}"]`);
    selectPositionRow(row);
}

function bindPositionRowSelection() {
    document.addEventListener('click', event => {
        const target = event.target;
        if (!target || typeof target.closest !== 'function') return;
        const row = target.closest('#positionsTableBody tr[data-position-index]');
        if (row) selectPositionRow(row);
    }, true);
}

function getPositionBuyValue(pos) {
    const totalBought = parseUsdLikeValue(pos?.totalBought ?? pos?.total_bought ?? pos?.size ?? pos?.quantity ?? pos?.amount ?? pos?.shares);
    const avgPrice = parseFloat(pos?.avgPrice ?? pos?.avg_price ?? pos?.averagePrice ?? pos?.average_price);
    if (totalBought == null || !Number.isFinite(avgPrice)) return null;
    return totalBought * avgPrice;
}

function sortPositionsByBuyValue(items) {
    return (items || []).map((pos, index) => ({
        pos,
        index,
        buyValue: getPositionBuyValue(pos),
    })).sort((a, b) => {
        const aValue = a.buyValue == null ? -Infinity : a.buyValue;
        const bValue = b.buyValue == null ? -Infinity : b.buyValue;
        return bValue - aValue || a.index - b.index;
    }).map(item => item.pos);
}

function renderPositionRows(items) {
    const tbody = document.getElementById('positionsTableBody');
    if (!items || items.length === 0) {
        tbody.innerHTML = '';
        currentPositionsItems = [];
        selectedPositionRowKey = '';
        updateActivePositionsSummary([]);
        document.getElementById('positionsEmpty').classList.remove('d-none');
        document.getElementById('positionsTableWrap').classList.add('d-none');
        return;
    }

    document.getElementById('positionsEmpty').classList.add('d-none');
    document.getElementById('positionsTableWrap').classList.remove('d-none');
    items = sortPositionsByBuyValue(items);
    currentPositionsItems = items;
    updateActivePositionsSummary(items);
    tbody.innerHTML = items.map((pos, idx) => {
        const positionKey = String(pos?.asset || pos?.token_id || pos?.tokenId || pos?.conditionId || pos?.slug || idx);
        const isSelected = positionKey === selectedPositionRowKey;
        const marketRaw = pickPositionText(pos, ['title', 'question', 'market_name', 'marketName', 'asset_name', 'assetName', 'token_name', 'tokenName', 'slug', 'market'], '-');
        const market = positionSafeText(marketRaw);
        const marketType = positionSafeText(pickPositionText(pos, ['marketType', 'market_type'], '-'));
        const marketIcon = String(pos?.icon || pos?.market_icon || pos?.marketIcon || '').trim();
        const marketSlug = getPositionMarketSlug(pos);
        const marketUrlSlug = String(pos?.eventSlug || pos?.event_slug || pos?.slug || '').trim();
        const marketUrl = marketUrlSlug ? `https://polymarket.com/zh/event/${encodeURIComponent(marketUrlSlug)}` : 'https://polymarket.com/zh/events';
        const eventStartRaw = pos?.eventStartTime || '';
        const eventStartTime = positionSafeText(fmtDateTimeMinute(eventStartRaw));
        const direction = positionSafeText(pickPositionText(pos, ['outcome', 'side', 'direction', 'position', 'token_outcome', 'tokenOutcome'], '-'));
        const avgPrice = positionSafeText(fmtDecimal(pos?.avgPrice ?? pos?.avg_price ?? pos?.averagePrice ?? pos?.average_price, 3));
        const curPrice = positionSafeText(fmtDecimal(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price, 3));
        const avgPriceNum = parseFloat(pos?.avgPrice ?? pos?.avg_price ?? pos?.averagePrice ?? pos?.average_price);
        const curPriceNum = parseFloat(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price);
        const totalBought = parseUsdLikeValue(pos?.totalBought ?? pos?.total_bought ?? pos?.size ?? pos?.quantity ?? pos?.amount ?? pos?.shares);
        const buyValue = totalBought == null
            ? '-'
            : positionSafeText(positionFmtMoney(totalBought * (avgPriceNum || 0)));
        const currentValueNum = parseUsdLikeValue(pos?.currentValue ?? pos?.current_value ?? pos?.position_value ?? pos?.value);
        const currentValue = positionSafeText(currentValueNum == null ? '-' : positionFmtMoney(currentValueNum));
        const winValue = totalBought == null
            ? '-'
            : positionSafeText(positionFmtMoney(totalBought));
        const pnlRatioValue = avgPriceNum == null || curPriceNum == null || avgPriceNum === 0
            ? null
            : (curPriceNum - avgPriceNum) / avgPriceNum;
        const pnlRatio = pnlRatioValue == null ? '-' : fmtPctValue(pnlRatioValue);
        const pnlRatioClass = pnlRatioValue == null ? '' : positionChangeClass(pnlRatioValue);
        const ownHoldingMatches = getOwnHoldingMatchesForPosition(pos);
        return `<tr data-position-index="${idx}" data-position-key="${positionSafeText(positionKey)}" data-market-slug="${positionSafeText(marketSlug)}" data-meta-loaded="${eventStartRaw && marketType !== '-' ? '1' : '0'}" data-has-original-icon="${marketIcon ? '1' : '0'}" data-has-original-type="${marketType !== '-' ? '1' : '0'}" data-has-original-start="${eventStartRaw ? '1' : '0'}" class="${isSelected ? 'position-row-selected' : ''}" onclick="selectPositionRow(this)">
            <td>
                <div class="position-action-cell">
                    <button type="button" class="follow-op-trade-btn" title="下单" onclick="openPositionOrderPanel(${idx}, event)">下单</button>
                    <div class="position-own-holding-toggle ${ownHoldingMatches.length ? '' : 'd-none'}">持仓v</div>
                </div>
            </td>
            <td>
                <div class="position-market-cell">
                    ${marketIcon ? `<img class="position-market-icon" src="${positionSafeText(marketIcon)}" alt="" loading="lazy">` : ''}
                    <a class="position-market-link" href="${positionSafeText(marketUrl)}" target="_blank" rel="noopener" title="${market}（在 Polymarket 打开）">
                        <span class="position-title">${market}</span>
                    </a>
                    <button type="button" class="position-market-copy-btn" title="复制市场名称" data-market-name="${positionSafeText(marketRaw)}" onclick="copyPositionMarketName(this.dataset.marketName, event)">
                        <i class="bi bi-copy"></i>
                    </button>
                </div>
            </td>
            <td>${direction}</td>
            <td class="text-end">${avgPrice}</td>
            <td class="text-end">${curPrice}</td>
            <td class="text-end"><span class="${pnlRatioClass}">${positionSafeText(pnlRatio)}</span></td>
            <td class="text-end">${buyValue}</td>
            <td class="text-end">${currentValue}</td>
            <td class="text-end">${winValue}</td>
            <td class="position-type-cell">${marketType}</td>
            <td class="position-status-cell" data-event-start-time="${positionSafeText(eventStartRaw)}" data-cur-price="${positionSafeText(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price ?? '')}">${renderPositionStatusHtml(pos)}</td>
            <td class="position-start-time-cell">${eventStartTime}</td>
        </tr>
        <tr class="position-own-holding-detail-row ${isSelected ? 'position-row-selected' : ''} ${ownHoldingMatches.length ? '' : 'd-none'}" data-position-detail-index="${idx}" onclick="selectPositionRow(this)">
            <td colspan="12">
                <div class="position-own-holding-details">${renderOwnHoldingDetails(pos)}</div>
            </td>
        </tr>`;
    }).join('');
    schedulePositionMetaBatchLoad();
}

function getSelectedOrderKind() {
    const checked = document.querySelector('input[name="positionOrderKind"]:checked');
    return checked ? checked.value : 'limit';
}

function getPositionRowData(index) {
    const idx = Number(index);
    if (isNaN(idx) || idx < 0 || idx >= currentPositionsItems.length) return null;
    return currentPositionsItems[idx] || null;
}

function fillOrderPanelFromPosition(pos) {
    if (!pos) return;
    const marketRaw = pickPositionText(pos, ['title', 'question', 'market_name', 'marketName', 'asset_name', 'assetName', 'token_name', 'tokenName', 'slug', 'market'], '-');
    const marketTitle = String(marketRaw || '-');
    const outcome = pickPositionText(pos, ['outcome', 'side', 'direction', 'position', 'token_outcome', 'tokenOutcome'], '-');
    const tokenId = String(pos?.asset || pos?.token_id || pos?.tokenId || pos?.clob_token_id || '').trim();
    const currentPrice = parseFloat(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price ?? NaN);
    document.getElementById('positionOrderMarketMeta').textContent = marketTitle;
    document.getElementById('positionOrderOutcomeDisplay').textContent = outcome || '-';
    document.getElementById('positionOrderCurrentPriceDisplay').textContent = isNaN(currentPrice) ? '-' : fmtDecimal(currentPrice, 3);
    document.getElementById('positionOrderPanel').dataset.tokenId = tokenId;
    document.getElementById('positionOrderPanel').dataset.marketSlug = getPositionMarketSlug(pos);
    selectedOrderPosition = pos;
}

function syncOrderPanelMode(resetExecutionType = false) {
    const kind = getSelectedOrderKind();
    document.getElementById('positionOrderPriceWrap').classList.toggle('d-none', kind !== 'limit');
    scheduleOrderPreview();
}

function openPositionOrderPanel(index, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    const pos = getPositionRowData(index);
    if (!pos) return;
    selectPositionRowByIndex(index);
    const panel = document.getElementById('positionOrderPanel');
    const chartPanel = document.getElementById('positionOrderChartPanel');
    panel.classList.add('active');
    chartPanel.classList.add('active');
    fillOrderPanelFromPosition(pos);
    document.getElementById('positionOrderPrice').value = fmtDecimal(parseFloat(pos?.curPrice ?? pos?.cur_price ?? pos?.currentPrice ?? pos?.current_price ?? 0), 3);
    document.getElementById('positionOrderPreviewStatus').textContent = '';
    if (!String(document.getElementById('positionOrderAmount').value || '').trim()) {
        document.getElementById('positionOrderPreviewWin').textContent = '-';
        document.getElementById('positionOrderEstimatedPrice').textContent = '-';
        document.getElementById('positionOrderWarnings').textContent = '输入金额后自动预估。';
    }
    const marketRadio = document.querySelector('input[name="positionOrderKind"][value="market"]');
    if (marketRadio) marketRadio.checked = true;
    syncOrderPanelMode(false);
    panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
    startPositionOrderChartAutoRefresh();
}

function closePositionOrderPanel() {
    document.getElementById('positionOrderPanel').classList.remove('active');
    document.getElementById('positionOrderChartPanel').classList.remove('active');
    selectedOrderPosition = null;
    selectedOrderPreview = null;
    document.getElementById('positionOrderPanel').dataset.tokenId = '';
    document.getElementById('positionOrderPanel').dataset.marketSlug = '';
    if (orderPreviewTimer) {
        clearTimeout(orderPreviewTimer);
        orderPreviewTimer = null;
    }
    stopPositionOrderChartAutoRefresh();
    clearPositionOrderChart();
}

function scheduleOrderPreview() {
    if (orderPreviewTimer) clearTimeout(orderPreviewTimer);
    orderPreviewTimer = setTimeout(() => {
        previewSelectedOrder().catch(e => {
            selectedOrderPreview = null;
            document.getElementById('positionOrderPreviewStatus').textContent = '预览失败';
            document.getElementById('positionOrderWarnings').textContent = e.message || '预览失败';
        });
    }, 250);
}

async function previewSelectedOrder() {
    if (!selectedOrderPosition) return;
    const tokenId = String(document.getElementById('positionOrderPanel').dataset.tokenId || '').trim();
    const amount = String(document.getElementById('positionOrderAmount').value || '').trim();
    const kind = getSelectedOrderKind();
    const payload = {
        token_id: tokenId,
        order_kind: kind,
        amount_usdc: amount,
        price: String(document.getElementById('positionOrderPrice').value || '').trim(),
        current_price: String(selectedOrderPosition?.curPrice ?? selectedOrderPosition?.cur_price ?? selectedOrderPosition?.currentPrice ?? selectedOrderPosition?.current_price ?? ''),
    };
    if (!tokenId || !amount) {
        selectedOrderPreview = null;
        document.getElementById('positionOrderPreviewStatus').textContent = '';
        document.getElementById('positionOrderPreviewWin').textContent = '-';
        document.getElementById('positionOrderEstimatedPrice').textContent = '-';
        document.getElementById('positionOrderWarnings').textContent = '输入金额后自动预估。';
        return;
    }
    document.getElementById('positionOrderPreviewStatus').textContent = '预览中...';
    const resp = await fetch('/api/trading/order-preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });
    const result = await resp.json();
    if (result.code !== 0) throw new Error(result.msg || '预览失败');
    selectedOrderPreview = result.data || null;
    renderSelectedOrderPreview(result.data || {});
}

function renderSelectedOrderPreview(data) {
    document.getElementById('positionOrderPreviewWin').textContent = data.size == null ? '-' : fmtDecimal(data.size, 2) + ' USDC';
    document.getElementById('positionOrderEstimatedPrice').textContent = data.estimated_price == null ? '-' : fmtDecimal(data.estimated_price, 4);
    const warnings = Array.isArray(data.warnings) && data.warnings.length ? data.warnings.join('；') : '';
    document.getElementById('positionOrderWarnings').textContent = warnings;
    document.getElementById('positionOrderPreviewStatus').textContent = data.valid === false ? '校验失败' : '';
}

function clearPositionOrderChart() {
    const canvas = document.getElementById('positionOrderPriceChart');
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    currentPositionOrderChartPoints = [];
    currentPositionOrderChartDrawPoints = [];
    hidePositionOrderChartTooltip();
    document.getElementById('positionOrderChartPlaceholder').style.display = 'flex';
    document.getElementById('positionOrderChartPlaceholder').textContent = '等待加载价格曲线';
    document.getElementById('positionOrderChartLastPrice').textContent = '-';
    document.getElementById('positionOrderChartRange').textContent = '-';
}

function stopPositionOrderChartAutoRefresh() {
    if (positionOrderChartTimer) {
        clearTimeout(positionOrderChartTimer);
        positionOrderChartTimer = null;
    }
    positionOrderChartRefreshUntil = 0;
    positionOrderChartLoading = false;
    if (positionOrderChartAbort) {
        positionOrderChartAbort.abort();
        positionOrderChartAbort = null;
    }
}

function refreshPositionOrderChart(event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    if (!selectedOrderPosition) return;
    startPositionOrderChartAutoRefresh();
}

function startPositionOrderChartAutoRefresh() {
    stopPositionOrderChartAutoRefresh();
    document.getElementById('positionOrderChartPanel').classList.add('active');
    positionOrderChartRefreshUntil = Date.now() + 60000;
    runPositionOrderChartRefreshTick();
}

function runPositionOrderChartRefreshTick() {
    if (!selectedOrderPosition || Date.now() > positionOrderChartRefreshUntil) {
        positionOrderChartTimer = null;
        return;
    }
    loadPositionOrderChart({ refreshPreview: true }).catch(e => {
        if (e.name !== 'AbortError') {
            const placeholder = document.getElementById('positionOrderChartPlaceholder');
            placeholder.textContent = e.message || '加载价格曲线失败';
            placeholder.style.display = 'flex';
        }
    }).finally(() => {
        if (!selectedOrderPosition || Date.now() > positionOrderChartRefreshUntil) {
            positionOrderChartTimer = null;
            return;
        }
        positionOrderChartTimer = setTimeout(runPositionOrderChartRefreshTick, 1000);
    });
}

function getSelectedOrderCurrentPrice() {
    if (!selectedOrderPosition) return NaN;
    return parseFloat(selectedOrderPosition?.curPrice ?? selectedOrderPosition?.cur_price ?? selectedOrderPosition?.currentPrice ?? selectedOrderPosition?.current_price ?? NaN);
}

function updateSelectedOrderCurrentPrice(price, refreshPreview = true) {
    const nextPrice = Number(price);
    if (!selectedOrderPosition || !Number.isFinite(nextPrice) || nextPrice <= 0) return;
    const previousPrice = getSelectedOrderCurrentPrice();
    const priceInput = document.getElementById('positionOrderPrice');
    const priceInputValue = parseFloat(priceInput.value);
    const shouldSyncLimitPrice = !Number.isFinite(priceInputValue)
        || (Number.isFinite(previousPrice) && Math.abs(priceInputValue - previousPrice) < 0.0005);

    selectedOrderPosition.curPrice = nextPrice;
    selectedOrderPosition.cur_price = nextPrice;
    selectedOrderPosition.currentPrice = nextPrice;
    selectedOrderPosition.current_price = nextPrice;
    document.getElementById('positionOrderCurrentPriceDisplay').textContent = fmtDecimal(nextPrice, 3);
    if (shouldSyncLimitPrice) {
        priceInput.value = fmtDecimal(nextPrice, 3);
    }
    if (refreshPreview && String(document.getElementById('positionOrderAmount').value || '').trim()) {
        previewSelectedOrder().catch(e => {
            selectedOrderPreview = null;
            document.getElementById('positionOrderPreviewStatus').textContent = '预览失败';
            document.getElementById('positionOrderWarnings').textContent = e.message || '预览失败';
        });
    }
}

function resizePositionOrderChartCanvas(canvas) {
    const ratio = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(240, Math.floor(rect.width || 240));
    const height = Math.max(180, Math.floor(rect.height || 180));
    canvas.width = Math.floor(width * ratio);
    canvas.height = Math.floor(height * ratio);
    const ctx = canvas.getContext('2d');
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    return { width, height };
}

function parseHistoryPoints(data) {
    const candidates = [];
    if (Array.isArray(data)) candidates.push(...data);
    if (Array.isArray(data?.history)) candidates.push(...data.history);
    if (Array.isArray(data?.prices)) candidates.push(...data.prices);
    if (Array.isArray(data?.data)) candidates.push(...data.data);
    return candidates.map(item => {
        if (Array.isArray(item)) {
            if (item.length >= 2) return { ts: item[0], price: Number(item[1]) };
            return { ts: null, price: Number(item[0]) };
        }
        if (item && typeof item === 'object') {
            return {
                ts: item.timestamp ?? item.time ?? item.t ?? item.x ?? null,
                price: Number(item.price ?? item.p ?? item.value ?? item.close ?? item.last ?? item.y),
            };
        }
        return { ts: null, price: Number(item) };
    }).filter(p => Number.isFinite(p.price));
}

function drawPositionOrderChart(points) {
    const canvas = document.getElementById('positionOrderPriceChart');
    const placeholder = document.getElementById('positionOrderChartPlaceholder');
    const ctx = canvas.getContext('2d');
    const size = resizePositionOrderChartCanvas(canvas);
    ctx.clearRect(0, 0, size.width, size.height);
    if (!points || points.length < 2) {
        currentPositionOrderChartDrawPoints = [];
        placeholder.textContent = '暂无足够价格数据';
        placeholder.style.display = 'flex';
        return;
    }
    const plotPoints = points.filter(p => Number.isFinite(p.price));
    const values = plotPoints.map(p => p.price);
    if (plotPoints.length < 2) {
        currentPositionOrderChartDrawPoints = [];
        placeholder.textContent = '暂无足够价格数据';
        placeholder.style.display = 'flex';
        return;
    }
    const min = Math.min(...values);
    const max = Math.max(...values);
    const padX = 14;
    const padY = 16;
    const w = size.width;
    const h = size.height;
    const innerW = Math.max(1, w - padX * 2);
    const innerH = Math.max(1, h - padY * 2);
    const scaleX = plotPoints.length > 1 ? innerW / (plotPoints.length - 1) : innerW;
    const scaleY = max === min ? 0 : innerH / (max - min);
    currentPositionOrderChartDrawPoints = [];

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = '#fff';
    ctx.fillRect(0, 0, w, h);
    ctx.strokeStyle = '#e2e8f0';
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(padX, padY);
    ctx.lineTo(padX, h - padY);
    ctx.lineTo(w - padX, h - padY);
    ctx.stroke();

    ctx.strokeStyle = '#0d6efd';
    ctx.lineWidth = 2;
    ctx.beginPath();
    plotPoints.forEach((point, idx) => {
        const value = point.price;
        const x = padX + idx * scaleX;
        const y = max === min ? h / 2 : h - padY - ((value - min) * scaleY);
        currentPositionOrderChartDrawPoints.push({ x, y, price: value, ts: point.ts });
        if (idx === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
    });
    ctx.stroke();

    ctx.fillStyle = '#0d6efd';
    currentPositionOrderChartDrawPoints.forEach(point => {
        ctx.beginPath();
        ctx.arc(point.x, point.y, 2.4, 0, Math.PI * 2);
        ctx.fill();
    });

    placeholder.style.display = 'none';
    document.getElementById('positionOrderChartLastPrice').textContent = fmtDecimal(values[values.length - 1], 3);
    document.getElementById('positionOrderChartRange').textContent = fmtDecimal(min, 3) + ' - ' + fmtDecimal(max, 3);
}

function fmtHistoryPointTime(ts) {
    if (ts == null || ts === '') return '-';
    const numeric = Number(ts);
    const date = Number.isFinite(numeric)
        ? new Date(numeric < 1000000000000 ? numeric * 1000 : numeric)
        : new Date(String(ts));
    if (isNaN(date.getTime())) return String(ts);
    const parts = new Intl.DateTimeFormat('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
    }).formatToParts(date);
    const map = {};
    parts.forEach(part => {
        if (part.type !== 'literal') map[part.type] = part.value;
    });
    return `${map.year}-${map.month}-${map.day} ${map.hour}:${map.minute}:${map.second}`;
}

function hidePositionOrderChartTooltip() {
    const tooltip = document.getElementById('positionOrderChartTooltip');
    if (tooltip) tooltip.style.display = 'none';
}

function handlePositionOrderChartHover(event) {
    if (!currentPositionOrderChartDrawPoints.length) return;
    const canvas = document.getElementById('positionOrderPriceChart');
    const tooltip = document.getElementById('positionOrderChartTooltip');
    const box = canvas.closest('.position-order-chart-box');
    const rect = canvas.getBoundingClientRect();
    const x = event.clientX - rect.left;
    let nearest = currentPositionOrderChartDrawPoints[0];
    let nearestDistance = Math.abs(nearest.x - x);
    currentPositionOrderChartDrawPoints.forEach(point => {
        const distance = Math.abs(point.x - x);
        if (distance < nearestDistance) {
            nearest = point;
            nearestDistance = distance;
        }
    });
    tooltip.innerHTML = `${positionSafeText(fmtHistoryPointTime(nearest.ts))}<span class="price">价格 ${positionSafeText(fmtDecimal(nearest.price, 3))}</span>`;
    tooltip.style.display = 'block';
    const boxRect = box.getBoundingClientRect();
    const left = Math.min(Math.max(nearest.x, 72), Math.max(72, boxRect.width - 72));
    const top = Math.max(36, nearest.y);
    tooltip.style.left = left + 'px';
    tooltip.style.top = top + 'px';
}

async function loadPositionOrderChart({ refreshPreview = true } = {}) {
    if (positionOrderChartLoading) return;
    const panel = document.getElementById('positionOrderPanel');
    const marketSlug = String(panel.dataset.marketSlug || '').trim();
    const tokenId = String(panel.dataset.tokenId || '').trim();
    const market = tokenId || marketSlug;
    if (!market) {
        clearPositionOrderChart();
        return;
    }
    if (positionOrderChartAbort) positionOrderChartAbort.abort();
    const controller = new AbortController();
    positionOrderChartAbort = controller;
    positionOrderChartLoading = true;
    const placeholder = document.getElementById('positionOrderChartPlaceholder');
    placeholder.textContent = '加载曲线中...';
    placeholder.style.display = 'flex';
    try {
        const resp = await fetch('/api/trading/price-history?market=' + encodeURIComponent(market) + '&interval=1h&fidelity=1', {
            signal: controller.signal,
        });
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '加载价格曲线失败');
        currentPositionOrderChartPoints = parseHistoryPoints(result.data);
        drawPositionOrderChart(currentPositionOrderChartPoints);
        const latest = currentPositionOrderChartPoints[currentPositionOrderChartPoints.length - 1];
        if (latest && Number.isFinite(latest.price)) {
            updateSelectedOrderCurrentPrice(latest.price, refreshPreview);
        }
    } finally {
        if (positionOrderChartAbort === controller) {
            positionOrderChartLoading = false;
            positionOrderChartAbort = null;
        }
    }
}

window.addEventListener('resize', () => {
    if (document.getElementById('positionOrderChartPanel').classList.contains('active') && selectedOrderPosition) {
        drawPositionOrderChart(currentPositionOrderChartPoints);
    }
});

document.getElementById('positionOrderPriceChart').addEventListener('mousemove', handlePositionOrderChartHover);
document.getElementById('positionOrderPriceChart').addEventListener('mouseleave', hidePositionOrderChartTooltip);

async function submitSelectedOrder() {
    if (!selectedOrderPosition) return;
    const tokenId = String(document.getElementById('positionOrderPanel').dataset.tokenId || '').trim();
    const amount = String(document.getElementById('positionOrderAmount').value || '').trim();
    const payload = {
        market_title: document.getElementById('positionOrderMarketMeta').textContent || '',
        outcome: document.getElementById('positionOrderOutcomeDisplay').textContent || '',
        token_id: tokenId,
        order_kind: getSelectedOrderKind(),
        amount_usdc: amount,
        price: String(document.getElementById('positionOrderPrice').value || '').trim(),
        current_price: String(selectedOrderPosition?.curPrice ?? selectedOrderPosition?.cur_price ?? selectedOrderPosition?.currentPrice ?? selectedOrderPosition?.current_price ?? ''),
        confirm: true,
    };
    const btn = document.getElementById('positionOrderSubmitBtn');
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span>';
    try {
        const resp = await fetch('/api/trading/place-order', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '下单失败');
        showPositionStatus(result.msg || '下单成功');
        closePositionOrderPanel();
    } catch (e) {
        showPositionStatus('下单失败: ' + e.message, 'danger');
    } finally {
        btn.disabled = false;
        btn.innerHTML = oldHtml;
    }
}

function renderPositionsSubpageRows(items, tab) {
    if (tab === 'activity') {
        renderPositionsActivityRows(items);
        return;
    }
    if (tab === 'closed') {
        renderPositionsClosedRows(items);
        return;
    }
    const head = document.getElementById('positionsSubpageHead');
    const body = document.getElementById('positionsSubpageBody');
    const columns = [
        { title: '市场', keys: ['title', 'question', 'market', 'slug'], cls: 'positions-market-subcell' },
        { title: '方向', keys: ['outcome', 'side'], cls: 'positions-direction-subcell' },
        { title: '数量', keys: ['size', 'quantity'], cls: 'text-end', type: 'decimal' },
        { title: '平均价格', keys: ['avgPrice', 'avg_price'], cls: 'text-end', type: 'price' },
        { title: '已实现盈亏', keys: ['realizedPnl', 'realized_pnl', 'realizedPnlUsd'], cls: 'text-end', type: 'money' },
        { title: '结束时间', keys: ['timestamp', 'endDate', 'end_date'], type: 'date' },
    ];
    head.innerHTML = columns.map(column => `<th class="${column.cls || ''}">${column.title}</th>`).join('');
    body.innerHTML = (items || []).map(item => `<tr>${columns.map(column => {
        const value = pickPositionText(item, column.keys, '-');
        return `<td class="${column.cls || ''}">${formatPositionsSubpageValue(value, column.type)}</td>`;
    }).join('')}</tr>`).join('');
}

function getActivitySide(item) {
    const raw = pickPositionText(item, ['side', 'type', 'tradeType', 'action'], '').toUpperCase();
    const sellValues = ['SELL', 'ASK', '卖出'];
    const buyValues = ['BUY', 'BID', '买入'];
    const redeemValues = ['REDEEM', '兑换'];
    const rebateValues = ['TAKER_REBATE', 'REBATE', 'MAKER_REBATE', '返佣', '吃单返佣'];
    const lossValues = ['LOSS', 'LOSE', '亏损', 'REALIZED_LOSS', 'NEGATIVE_PNL'];
    if (sellValues.includes(raw)) return { label: '卖出', className: 'sell' };
    if (buyValues.includes(raw)) return { label: '买入', className: 'buy' };
    if (redeemValues.includes(raw)) return { label: '兑换', className: 'redeem' };
    if (rebateValues.includes(raw)) return { label: '吃单返佣', className: 'rebate' };
    if (lossValues.includes(raw)) return { label: '亏损', className: 'loss' };
    const pnl = parseUsdLikeValue(item?.cashPnl ?? item?.cash_pnl ?? item?.realizedPnl ?? item?.realized_pnl ?? item?.pnl);
    if (pnl != null && pnl < 0) return { label: '亏损', className: 'loss' };
    return { label: raw || '其他', className: 'other' };
}

function formatActivityPrice(value) {
    const price = parseFloat(value);
    if (!Number.isFinite(price)) return '';
    const cents = price > 1 ? price : price * 100;
    return Math.round(cents) + '¢';
}

function formatActivityShares(value) {
    const shares = parseUsdLikeValue(value);
    if (shares == null) return '-';
    return shares.toLocaleString('zh-CN', {
        minimumFractionDigits: shares % 1 === 0 ? 0 : 1,
        maximumFractionDigits: 1,
    }) + ' 份额';
}

function formatActivityMoney(value) {
    const amount = parseUsdLikeValue(value);
    if (amount == null) return '-';
    return '$' + amount.toLocaleString('en-US', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
}

function formatActivityRelativeTime(value) {
    if (value == null || value === '') return '-';
    const numeric = Number(value);
    let date = Number.isFinite(numeric)
        ? new Date(numeric < 1000000000000 ? numeric * 1000 : numeric)
        : parsePositionDate(value);
    if (!date || isNaN(date.getTime())) return fmtDateTimeMinute(value);
    const diffSeconds = Math.max(0, Math.floor((Date.now() - date.getTime()) / 1000));
    if (diffSeconds < 60) return diffSeconds + ' 秒前';
    const minutes = Math.floor(diffSeconds / 60);
    if (minutes < 60) return minutes + ' 分钟前';
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + ' 小时前';
    const days = Math.floor(hours / 24);
    if (days < 7) return days + ' 天前';
    return fmtDateTimeMinute(date.toISOString());
}

function getActivityLink(item) {
    const tx = pickPositionText(item, ['transactionHash', 'transaction_hash', 'txHash'], '');
    if (tx && tx !== '-') return 'https://polygonscan.com/tx/' + encodeURIComponent(tx);
    return getPolymarketMarketLink(item);
}

function getPolymarketMarketLink(item) {
    const slug = pickPositionText(item, ['eventSlug', 'event_slug', 'slug'], '');
    if (slug && slug !== '-') return 'https://polymarket.com/zh/event/' + encodeURIComponent(slug);
    return '';
}

function renderPositionsActivityRows(items) {
    const list = document.getElementById('positionsActivityList');
    if (!items || !items.length) {
        list.innerHTML = '<div class="positions-empty">暂无交易仓位汇总</div>';
        return;
    }
    list.innerHTML = (items || []).map(item => {
        const marketRaw = pickPositionText(item, ['title', 'question', 'market', 'slug'], '-');
        const outcome = pickPositionText(item, ['outcome', 'outcomeName', 'assetName', 'asset_name'], '-');
        const price = formatActivityPrice(item?.averageBuyPrice);
        const buyFills = Number(item?.buyFills || 0);
        const sellFills = Number(item?.sellFills || 0);
        const buyShares = formatActivityShares(item?.buyShares);
        const invested = formatActivityMoney(item?.investedUsdc);
        const returned = formatActivityMoney(item?.returnedUsdc);
        const netCashPnl = parseUsdLikeValue(item?.netCashPnl) || 0;
        const pnlClass = netCashPnl >= 0 ? 'buy' : 'loss';
        const time = formatActivityRelativeTime(item?.lastTimestamp);
        const icon = String(item?.icon || item?.marketIcon || item?.market_icon || '').trim();
        const marketLink = getPolymarketMarketLink(item);
        return `<div class="positions-activity-card">
            <div class="positions-activity-side other">汇总</div>
            <div class="positions-activity-icon-wrap">
                ${icon ? `<img class="positions-activity-icon" src="${positionSafeText(icon)}" alt="" loading="lazy">` : `<div class="positions-activity-icon-placeholder">P</div>`}
            </div>
            <div class="positions-activity-main">
                <div class="positions-activity-market-line">
                    ${marketLink ? `<a class="positions-activity-market" href="${positionSafeText(marketLink)}" target="_blank" rel="noopener">${positionSafeText(marketRaw)}</a>` : `<div class="positions-activity-market">${positionSafeText(marketRaw)}</div>`}
                    <button type="button" class="position-market-copy-btn" title="复制盘口名称" aria-label="复制盘口名称" onclick="copyPositionMarketName(this.dataset.marketName, event)" data-market-name="${positionSafeText(marketRaw)}">
                        <i class="bi bi-copy"></i>
                    </button>
                </div>
                <div class="positions-activity-detail">
                    <span class="positions-activity-outcome neutral">${positionSafeText(outcome)}${price ? ' 平均 ' + positionSafeText(price) : ''}</span>
                    <span class="positions-activity-shares">买入 ${buyFills} 次 / 卖出 ${sellFills} 次 · ${positionSafeText(buyShares)}</span>
                </div>
            </div>
            <div class="positions-activity-right">
                <div class="positions-activity-amount">投资 ${positionSafeText(invested)}</div>
                <div class="positions-activity-outcome ${pnlClass}">回款 ${positionSafeText(returned)} · 净现金 ${positionSafeText(formatActivityMoney(netCashPnl))}</div>
                <div class="positions-activity-time">
                    <span>${positionSafeText(time)}</span>
                    ${marketLink ? `<a class="positions-activity-link" href="${positionSafeText(marketLink)}" target="_blank" rel="noopener" title="打开市场"><i class="bi bi-box-arrow-up-right"></i></a>` : ''}
                </div>
            </div>
        </div>`;
    }).join('');
}

function getClosedCostValue(item) {
    const totalBought = parseUsdLikeValue(item?.totalBought ?? item?.total_bought);
    const price = parseFloat(item?.avgPrice ?? item?.avg_price ?? item?.price);
    if (totalBought != null && Number.isFinite(price)) return totalBought * price;
    const direct = parseUsdLikeValue(item?.usdcSize ?? item?.usdc_size ?? item?.amount ?? item?.totalValue ?? item?.total_value ?? item?.initialValue ?? item?.initial_value ?? item?.grossInitialValue ?? item?.gross_initial_value);
    if (direct != null) return direct;
    const size = parseUsdLikeValue(item?.size ?? item?.quantity ?? item?.shares);
    if (size != null && Number.isFinite(price)) return size * price;
    return null;
}

function getClosedPnlPercent(item, pnl, cost) {
    const raw = parseFloat(item?.percentRealizedPnl ?? item?.percent_realized_pnl ?? item?.percentPnl ?? item?.percent_pnl ?? item?.pnlPercent ?? item?.pnl_percent);
    if (Number.isFinite(raw)) return Math.abs(raw) <= 1 ? raw * 100 : raw;
    if (cost && Number.isFinite(pnl)) return (pnl / cost) * 100;
    return null;
}

function getClosedEndTimeValue(item) {
    return item?.timestamp
        ?? item?.closedAt
        ?? item?.closed_at
        ?? item?.settledAt
        ?? item?.settled_at
        ?? item?.endDate
        ?? item?.end_date
        ?? item?.endTime
        ?? item?.end_time
        ?? '';
}

function formatClosedEndTime(item) {
    const raw = getClosedEndTimeValue(item);
    const numeric = Number(raw);
    if (Number.isFinite(numeric) && numeric > 0) {
        const milliseconds = numeric < 1000000000000 ? numeric * 1000 : numeric;
        return fmtDateTimeMinute(new Date(milliseconds).toISOString());
    }
    return fmtDateTimeMinute(raw);
}

function getClosedSortTimestamp(item) {
    const raw = getClosedEndTimeValue(item);
    if (raw == null || raw === '') return null;
    const numeric = Number(raw);
    if (Number.isFinite(numeric)) {
        return numeric < 1000000000000 ? numeric * 1000 : numeric;
    }
    const date = parsePositionDate(raw);
    return date ? date.getTime() : null;
}

function getClosedPnlValue(item) {
    const value = parseUsdLikeValue(item?.realizedPnl ?? item?.realized_pnl ?? item?.realizedPnlUsd ?? item?.pnl);
    return value == null ? null : value;
}

function sortClosedPositions(items) {
    const direction = currentClosedPositionsSort.dir === 'asc' ? 1 : -1;
    return (items || []).map((item, index) => ({ item, index })).sort((a, b) => {
        const aValue = currentClosedPositionsSort.by === 'profit'
            ? getClosedPnlValue(a.item)
            : getClosedSortTimestamp(a.item);
        const bValue = currentClosedPositionsSort.by === 'profit'
            ? getClosedPnlValue(b.item)
            : getClosedSortTimestamp(b.item);
        const aMissing = aValue == null;
        const bMissing = bValue == null;
        if (aMissing && !bMissing) return 1;
        if (!aMissing && bMissing) return -1;
        if (!aMissing && !bMissing && aValue !== bValue) return (aValue - bValue) * direction;
        return a.index - b.index;
    }).map(entry => entry.item);
}

function closedPositionsSortIcon(field) {
    if (currentClosedPositionsSort.by !== field) return 'bi bi-arrow-down-up';
    return currentClosedPositionsSort.dir === 'desc' ? 'bi bi-arrow-down' : 'bi bi-arrow-up';
}

function switchClosedPositionsSort(field, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    if (!['end_time', 'profit'].includes(field)) return;
    if (currentClosedPositionsSort.by === field) {
        currentClosedPositionsSort.dir = currentClosedPositionsSort.dir === 'desc' ? 'asc' : 'desc';
    } else {
        currentClosedPositionsSort = { by: field, dir: 'desc' };
    }
    loadPositionsSubpage('closed');
}

function renderPositionsClosedRows(items) {
    const list = document.getElementById('positionsActivityList');
    const header = `<div class="positions-closed-header">
        <div>结果</div>
        <div>盘口</div>
        <button type="button" class="positions-closed-sort-btn" onclick="switchClosedPositionsSort('end_time', event)">结束时间 <i class="bi ${closedPositionsSortIcon('end_time')}"></i></button>
        <div>总交易金额</div>
        <button type="button" class="positions-closed-sort-btn" onclick="switchClosedPositionsSort('profit', event)">盈利金额 <i class="bi ${closedPositionsSortIcon('profit')}"></i></button>
        <div></div>
    </div>`;
    const rows = sortClosedPositions(items).map(item => {
        const marketRaw = pickPositionText(item, ['title', 'question', 'market', 'slug'], '-');
        const outcome = pickPositionText(item, ['outcome', 'outcomeName', 'assetName', 'asset_name', 'side'], '-');
        const price = formatActivityPrice(pickPositionText(item, ['avgPrice', 'avg_price', 'price'], ''));
        const shares = formatActivityShares(pickPositionText(item, ['size', 'quantity', 'shares'], ''));
        const cost = getClosedCostValue(item);
        const pnl = parseUsdLikeValue(item?.realizedPnl ?? item?.realized_pnl ?? item?.realizedPnlUsd ?? item?.pnl);
        const closeValue = parseUsdLikeValue(item?.currentValue ?? item?.current_value ?? item?.value ?? item?.redeemedValue ?? item?.redeemed_value ?? item?.proceeds)
            ?? (cost != null && pnl != null ? cost + pnl : null);
        const pnlPct = getClosedPnlPercent(item, pnl, cost);
        const icon = String(item?.icon || item?.marketIcon || item?.market_icon || '').trim();
        const marketLink = getPolymarketMarketLink(item);
        const resultWin = (pnl || 0) >= 0;
        const pnlClass = resultWin ? 'win' : 'loss';
        const pnlPercentText = pnlPct == null ? '' : ` (${pnlPct.toFixed(2)}%)`;
        const endTime = formatClosedEndTime(item);
        return `<div class="positions-closed-card">
            <div class="positions-closed-result ${pnlClass}">
                <i class="bi ${resultWin ? 'bi-check-circle-fill' : 'bi-x-circle-fill'}"></i>
                <span>${resultWin ? '已赢利' : '已亏损'}</span>
            </div>
            <div class="positions-activity-icon-wrap">
                ${icon ? `<img class="positions-activity-icon" src="${positionSafeText(icon)}" alt="" loading="lazy">` : `<div class="positions-activity-icon-placeholder">P</div>`}
            </div>
            <div class="positions-activity-main">
                ${marketLink ? `<a class="positions-activity-market" href="${positionSafeText(marketLink)}" target="_blank" rel="noopener">${positionSafeText(marketRaw)}</a>` : `<div class="positions-activity-market">${positionSafeText(marketRaw)}</div>`}
                <div class="positions-closed-line">${positionSafeText(shares)} ${positionSafeText(outcome)}${price ? ' at ' + positionSafeText(price) : ''}</div>
            </div>
            <div class="positions-closed-end-time">${positionSafeText(endTime)}</div>
            <div class="positions-closed-money">${positionSafeText(cost == null ? '-' : formatActivityMoney(cost))}</div>
            <div class="positions-closed-pnl ${pnlClass}">
                <div class="positions-closed-close-value">${positionSafeText(closeValue == null ? '-' : formatActivityMoney(closeValue))}</div>
                <div>${positionSafeText(pnl == null ? '' : formatActivityMoney(pnl) + pnlPercentText)}</div>
            </div>
            <div class="positions-closed-action">
                ${marketLink ? `<a class="positions-activity-link" href="${positionSafeText(marketLink)}" target="_blank" rel="noopener" title="打开市场"><i class="bi bi-upload"></i></a>` : ''}
            </div>
        </div>`;
    }).join('');
    list.innerHTML = header + rows;
}

function formatPositionsSubpageValue(value, type) {
    if (value == null || value === '') return '-';
    if (type === 'price') return positionSafeText(fmtDecimal(value, 3));
    if (type === 'decimal') return positionSafeText(fmtDecimal(value, 2));
    if (type === 'money') {
        const amount = parseUsdLikeValue(value);
        return positionSafeText(amount == null ? value : positionFmtMoney(amount));
    }
    if (type === 'date') return positionSafeText(fmtDateTimeMinute(value));
    if (type === 'side') {
        const raw = String(value || '').toUpperCase();
        const label = raw === 'SELL' || raw === 'ASK' ? '卖出' : raw === 'BUY' || raw === 'BID' ? '买入' : value;
        const cls = raw === 'SELL' || raw === 'ASK' ? 'positions-side-sell' : 'positions-side-buy';
        return `<span class="${cls}">${positionSafeText(label)}</span>`;
    }
    if (type === 'status') {
        return `<span class="positions-subpage-status">${positionSafeText(value)}</span>`;
    }
    return positionSafeText(value);
}

async function loadPositionsSubpage(tab, pageDelta = 0) {
    if (!currentPositionsWallet || positionsSubpageRequestInFlight) return;
    if (tab !== 'closed' && tab !== 'activity') return;
    if (tab === 'activity') {
        positionsActivityOffset = Math.max(0, positionsActivityOffset + pageDelta * POSITIONS_ACTIVITY_PAGE_SIZE);
    }
    positionsSubpageRequestInFlight = true;
    const loading = document.getElementById('positionsSubpageLoading');
    const error = document.getElementById('positionsSubpageError');
    const empty = document.getElementById('positionsSubpageEmpty');
    const table = document.getElementById('positionsSubpageTableWrap');
    const activityList = document.getElementById('positionsActivityList');
    const pagination = document.getElementById('positionsActivityPagination');
    const prevBtn = document.getElementById('positionsActivityPrev');
    const nextBtn = document.getElementById('positionsActivityNext');
    loading.classList.remove('d-none');
    error.classList.add('d-none');
    empty.classList.add('d-none');
    table.classList.add('d-none');
    if (tab === 'activity') {
        activityList.classList.remove('d-none');
        pagination.classList.remove('d-none');
        if (prevBtn) prevBtn.disabled = true;
        if (nextBtn) nextBtn.disabled = true;
    } else if (tab === 'closed') {
        activityList.classList.remove('d-none');
    }
    try {
        const endpoint = tab === 'closed' ? '/api/followed-accounts/closed-positions' : '/api/followed-accounts/activity';
        const params = new URLSearchParams({
            wallet: currentPositionsWallet,
            limit: String(tab === 'activity' ? POSITIONS_ACTIVITY_PAGE_SIZE : 30),
            offset: String(tab === 'activity' ? positionsActivityOffset : 0),
        });
        if (tab === 'closed') {
            params.set('sort_by', currentClosedPositionsSort.by);
            params.set('sort_dir', currentClosedPositionsSort.dir);
        }
        const resp = await fetch(endpoint + '?' + params.toString());
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '加载记录失败');
        const items = Array.isArray(result.data) ? result.data : [];
        updateSubpagePositionsSummary(items, tab, result);
        renderPositionsSubpageRows(items, tab);
        if (tab === 'activity') {
            updatePositionsActivityPagination(items.length, result.total);
        } else if (tab === 'closed') {
            // 结束持仓卡片已渲染进 positionsActivityList，仅无数据时显示空态
            if (!items.length) empty.classList.remove('d-none');
        } else if (items.length) {
            table.classList.remove('d-none');
        } else {
            empty.classList.remove('d-none');
        }
    } catch (e) {
        error.textContent = '加载记录失败: ' + e.message;
        error.classList.remove('d-none');
    } finally {
        loading.classList.add('d-none');
        positionsSubpageRequestInFlight = false;
    }
}

function updatePositionsActivityPagination(rowsLength, total) {
    const info = document.getElementById('positionsActivityPageInfo');
    const prevBtn = document.getElementById('positionsActivityPrev');
    const nextBtn = document.getElementById('positionsActivityNext');
    const page = Math.floor(positionsActivityOffset / POSITIONS_ACTIVITY_PAGE_SIZE) + 1;
    if (info) {
        info.textContent = total != null && total > 0
            ? `第 ${page} 页 · 共 ${total} 个交易仓位`
            : `第 ${page} 页 · 每页 ${POSITIONS_ACTIVITY_PAGE_SIZE} 条`;
    }
    if (prevBtn) prevBtn.disabled = positionsActivityOffset <= 0;
    if (nextBtn) nextBtn.disabled = rowsLength < POSITIONS_ACTIVITY_PAGE_SIZE;
}

function switchPositionsTab(tab) {
    if (!['active', 'closed', 'activity', 'raw-activity'].includes(tab)) return;
    setPositionsTabUi(tab);
    document.getElementById('positionsModalTitle').textContent = '';
    if (tab === 'active') {
        loadPositions();
    } else if (tab === 'raw-activity') {
        loadRawActivity(0);
    } else {
        loadPositionsSubpage(tab);
    }
}

async function viewPositions(wallet, userName, event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    if (isPositionsDetailPage()) {
        initPositionsDetailPage(wallet, userName);
        return;
    }
    currentPositionsWallet = String(wallet || '').trim();
    currentPositionsName = String(userName || '').trim();
    currentClosedPositionsSort = { by: 'end_time', dir: 'desc' };
    positionsPnlInterval = 'all';
    positionsPnlFidelity = '1d';
    setPositionsTabUi('active');
    const modalEl = document.getElementById('positionsModal');
    const modal = bootstrap.Offcanvas.getOrCreateInstance(modalEl);
    document.getElementById('positionsModalTitle').textContent = '';
    modal.show();
    clearPositionsPnlChart();
    loadPositionsPnl().catch(() => {});
    await loadPositions();
}

async function loadRawActivity(pageDelta = 0) {
    if (!currentPositionsWallet || positionsRawActivityRequestInFlight) return;
    positionsRawActivityRequestInFlight = true;
    const targetOffset = Math.max(0, positionsRawActivityOffset + pageDelta * POSITIONS_RAW_ACTIVITY_PAGE_SIZE);
    const loading = document.getElementById('positionsRawActivityLoading');
    const error = document.getElementById('positionsRawActivityError');
    const empty = document.getElementById('positionsRawActivityEmpty');
    const wrap = document.getElementById('positionsRawActivityWrap');
    const prevBtn = document.getElementById('positionsRawActivityPrev');
    const nextBtn = document.getElementById('positionsRawActivityNext');
    const info = document.getElementById('positionsRawActivityPageInfo');
    loading.classList.remove('d-none');
    error.classList.add('d-none');
    empty.classList.add('d-none');
    wrap.classList.add('d-none');
    if (prevBtn) prevBtn.disabled = true;
    if (nextBtn) nextBtn.disabled = true;
    try {
        const params = new URLSearchParams({
            wallet: currentPositionsWallet,
            limit: String(POSITIONS_RAW_ACTIVITY_PAGE_SIZE),
            offset: String(targetOffset),
        });
        const resp = await fetch('/api/followed-accounts/raw-activity?' + params.toString());
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '加载交易记录失败');
        const rows = Array.isArray(result.data) ? result.data : [];
        positionsRawActivityOffset = targetOffset;
        renderPositionsRawActivityRows(rows);
        updatePositionsPanelChrome('raw-activity', `共 ${rows.length} 条记录`);
        document.getElementById('positionsSummaryCount').textContent = String(rows.length);
        const sizeTotal = rows.reduce((sum, item) => sum + (parseUsdLikeValue(item?.size) || 0), 0);
        const amountTotal = rows.reduce((sum, item) => sum + (parseUsdLikeValue(item?.usdcSize ?? item?.usdc_size ?? item?.amount) || 0), 0);
        document.getElementById('positionsSummaryCurrentValue').textContent = sizeTotal.toLocaleString('zh-CN', {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        });
        document.getElementById('positionsSummaryBuyValue').textContent = positionFmtFullMoney(amountTotal);
        if (rows.length) {
            wrap.classList.remove('d-none');
        } else {
            empty.classList.remove('d-none');
        }
        const page = Math.floor(targetOffset / POSITIONS_RAW_ACTIVITY_PAGE_SIZE) + 1;
        if (info) {
            info.textContent = '第 ' + page + ' 页 · 每页 ' + POSITIONS_RAW_ACTIVITY_PAGE_SIZE + ' 条' + (rows.length >= POSITIONS_RAW_ACTIVITY_PAGE_SIZE ? ' · 还有更多' : '');
        }
        if (prevBtn) prevBtn.disabled = targetOffset <= 0;
        if (nextBtn) nextBtn.disabled = rows.length < POSITIONS_RAW_ACTIVITY_PAGE_SIZE;
    } catch (e) {
        error.textContent = '加载交易记录失败: ' + e.message;
        error.classList.remove('d-none');
    } finally {
        loading.classList.add('d-none');
        positionsRawActivityRequestInFlight = false;
    }
}

function formatRawActivityTime(item) {
    const raw = pickPositionText(item, ['timestamp', 'createdAt', 'created_at'], '');
    const numeric = Number(raw);
    if (Number.isFinite(numeric) && numeric > 0) {
        const ms = numeric < 1000000000000 ? numeric * 1000 : numeric;
        return fmtDateTimeMinute(new Date(ms).toISOString());
    }
    return fmtDateTimeMinute(raw);
}

function formatRawActivityPrice(item) {
    const price = parseFloat(pickPositionText(item, ['price'], ''));
    if (!Number.isFinite(price)) return '-';
    return price.toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 4,
    });
}

function formatRawActivityShares(item) {
    const size = parseUsdLikeValue(item?.size);
    if (size == null) return '-';
    return size.toLocaleString('zh-CN', {
        minimumFractionDigits: 0,
        maximumFractionDigits: 1,
    });
}

function formatRawActivityMoney(item) {
    const amount = parseUsdLikeValue(item?.usdcSize ?? item?.usdc_size ?? item?.amount);
    if (amount == null) return '-';
    return '$' + amount.toLocaleString('zh-CN', {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
}

function renderPositionsRawActivityRows(rows) {
    const head = document.getElementById('positionsRawActivityHead');
    const body = document.getElementById('positionsRawActivityBody');
    const columns = [
        { title: '时间', cls: 'text-nowrap' },
        { title: '类型', cls: '' },
        { title: '市场', cls: '' },
        { title: '数量', cls: 'text-end' },
        { title: '价格', cls: 'text-end' },
        { title: '金额', cls: 'text-end' },
    ];
    head.innerHTML = columns.map(column => `<th class="${column.cls}">${column.title}</th>`).join('');
    body.innerHTML = (rows || []).map(item => {
        const marketRaw = pickPositionText(item, ['title', 'question', 'market', 'slug'], '-');
        const outcome = pickPositionText(item, ['outcome', 'outcomeName', 'assetName', 'asset_name'], '-');
        const side = getActivitySide(item);
        const tx = pickPositionText(item, ['transactionHash', 'transaction_hash', 'txHash'], '');
        const txLink = tx && tx !== '-' ? 'https://polygonscan.com/tx/' + encodeURIComponent(tx) : '';
        const conditionId = pickPositionText(item, ['condition_id', 'conditionId'], '');
        // 市场名 → 点击跳转 Polymarket 盘口页（按 condition_id 懒加载 slug）
        const marketCell = conditionId
            ? `<a href="javascript:;" class="position-market-link" onclick="openPolymarketMarket('${positionSafeText(conditionId)}', event)" title="打开 Polymarket 盘口页">${positionSafeText(marketRaw)}</a>`
            : `<span>${positionSafeText(marketRaw)}</span>`;
        // 交易哈希保留 Polygonscan 小图标
        const txIcon = txLink
            ? `<a class="position-tx-link" href="${positionSafeText(txLink)}" target="_blank" rel="noopener" title="在 Polygonscan 查看交易"><i class="bi bi-box-arrow-up-right" style="font-size:0.7rem;"></i></a>`
            : '';
        // 兑换（REDEEM）金额为 0 → 类型/金额均显示红色「亏损」
        const moneyRaw = parseUsdLikeValue(item?.usdcSize ?? item?.usdc_size ?? item?.amount);
        const isRedeemLoss = side.className === 'redeem' && (moneyRaw == null || moneyRaw === 0);
        const sideCell = isRedeemLoss
            ? '<span class="positions-subpage-status positions-side-loss">亏损</span>'
            : `<span class="positions-subpage-status positions-side-${positionSafeText(side.className)}">${positionSafeText(side.label)}</span>`;
        const moneyCell = isRedeemLoss
            ? '<span class="text-danger fw-semibold">亏损</span>'
            : positionSafeText(formatRawActivityMoney(item));
        return `<tr>
            <td class="text-nowrap positions-subpage-time">${positionSafeText(formatRawActivityTime(item))}</td>
            <td>${sideCell}</td>
            <td title="${positionSafeText(marketRaw)}">${marketCell}${txIcon}${outcome !== '-' ? `<div class="text-muted" style="font-size:11px;">${positionSafeText(outcome)}</div>` : ''}</td>
            <td class="text-end">${positionSafeText(formatRawActivityShares(item))}</td>
            <td class="text-end">${positionSafeText(formatRawActivityPrice(item))}</td>
            <td class="text-end">${moneyCell}</td>
        </tr>`;
    }).join('');
}

// 按 condition_id 查询市场 slug 并跳转 Polymarket 盘口页（懒加载，带后端缓存）
async function openPolymarketMarket(conditionId, event) {
    if (event) { event.preventDefault(); event.stopPropagation(); }
    if (!conditionId) { window.open('https://polymarket.com', '_blank'); return; }
    try {
        const resp = await fetch('/api/followed-accounts/market-slug?condition_id=' + encodeURIComponent(conditionId));
        const result = await resp.json();
        const slug = result?.data?.slug;
        if (slug) {
            window.open('https://polymarket.com/market/' + encodeURIComponent(slug), '_blank');
        } else {
            window.open('https://polymarket.com', '_blank');
        }
    } catch (e) {
        console.error(e);
        window.open('https://polymarket.com', '_blank');
    }
}

async function loadPositionsProfileStats() {
    const wrap = document.getElementById('positionsProfileStats');
    if (!wrap) return;
    wrap.classList.add('d-none');
    const params = new URLSearchParams();
    // 优先传 wallet：后端走 polynode-trader 接口（实时、准确）；没有 wallet 才按用户名查
    if (currentPositionsWallet) params.set('wallet', currentPositionsWallet);
    if (!params.has('wallet') && currentPositionsName) params.set('user_name', currentPositionsName);
    if (!params.has('wallet') && !params.has('user_name')) return;
    try {
        const resp = await fetch('/api/followed-accounts/profile-stats?' + params.toString());
        const result = await resp.json();
        if (result.code !== 0) return;
        const stats = result.data || {};
        const setStat = (id, value) => {
            const el = document.getElementById(id);
            if (el) el.textContent = value;
        };
        setStat('pstatPositionValue', positionFmtMoney(stats.position_value));
        setStat('pstatTotalPnl', positionFmtMoney(stats.total_pnl));
        setStat('pstatTotalVolume', positionFmtMoney(stats.total_volume));
        setStat('pstatMaxWin', positionFmtMoney(stats.max_win));
        setStat('pstatTotalPredictions', String(stats.total_predictions ?? 0));
        const pnlVal = parseFloat(stats.total_pnl);
        const volVal = parseFloat(stats.total_volume);
        let allRoi = '--';
        if (!isNaN(pnlVal) && !isNaN(volVal) && volVal > 0) {
            allRoi = (pnlVal / volVal * 100).toFixed(2) + '%';
        }
        setStat('pstatAllRoi', allRoi);
        wrap.classList.remove('d-none');
    } catch (e) {
        // 实时抓取失败时静默隐藏，不影响页面其他功能
    }
}

async function initPositionsDetailPage(wallet, userName) {
    currentPositionsWallet = String(wallet || '').trim();
    currentPositionsName = String(userName || '').trim();
    currentClosedPositionsSort = { by: 'end_time', dir: 'desc' };
    positionsPnlInterval = 'all';
    positionsPnlFidelity = '1d';
    if (currentPositionsName || currentPositionsWallet) {
        document.title = `${currentPositionsName || currentPositionsWallet} - 持仓详情`;
    }
    setPositionsTabUi('active');
    clearPositionsPnlChart();
    loadPositionsPnl().catch(() => {});
    loadPositionsProfileStats();
    await loadPositions();
}

async function loadPositions({ silent = false } = {}) {
    if (!currentPositionsWallet || positionsRequestInFlight) return;
    positionsRequestInFlight = true;
    currentSelfPositionsByCondition = new Map();
    selfPositionsLoadSeq += 1;
    if (!silent) {
        hidePositionPanels();
        document.getElementById('positionsLoading').classList.remove('d-none');
    }

    try {
        const resp = await fetch('/api/followed-accounts/positions?wallet=' + encodeURIComponent(currentPositionsWallet));
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '加载持仓失败');
        const items = Array.isArray(result.data) ? result.data : [];
        document.getElementById('positionsLoading').classList.add('d-none');
        renderPositionRows(items);
        updatePositionStatusCells();
        startPositionStatusTimer();
        loadSelfPositionsForComparison();
    } catch (e) {
        if (!silent) {
            document.getElementById('positionsLoading').classList.add('d-none');
            const errorBox = document.getElementById('positionsError');
            errorBox.textContent = '加载持仓失败: ' + e.message;
            errorBox.classList.remove('d-none');
        }
    } finally {
        positionsRequestInFlight = false;
    }
}

async function refreshPositions(event) {
    if (event) {
        event.preventDefault();
        event.stopPropagation();
    }
    const btn = document.getElementById('positionsRefreshBtn');
    if (!currentPositionsWallet) return;
    const oldHtml = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm" role="status" aria-hidden="true"></span>';
    try {
        loadPositionsPnl({ silent: true }).catch(() => {});
        if (currentPositionsTab === 'active') {
            await loadPositions();
        } else if (currentPositionsTab === 'raw-activity') {
            await loadRawActivity(0);
        } else {
            await loadPositionsSubpage(currentPositionsTab);
        }
    } finally {
        btn.disabled = false;
        btn.innerHTML = oldHtml;
    }
}

document.getElementById('positionsModal').addEventListener('hidden.bs.offcanvas', () => {
    stopPositionStatusTimer();
    closePositionOrderPanel();
    stopPositionMetaBatchTimer();
    currentPositionsItems = [];
    currentSelfPositionsByCondition = new Map();
    selfPositionsLoadSeq += 1;
    currentPositionsWallet = '';
    currentPositionsName = '';
    currentPositionsTab = 'active';
    positionsSubpageRequestInFlight = false;
    clearPositionsPnlChart();
});

function stopPositionMetaBatchTimer() {
    if (positionMetaBatchTimer) {
        clearTimeout(positionMetaBatchTimer);
        positionMetaBatchTimer = null;
    }
}

function schedulePositionMetaBatchLoad() {
    stopPositionMetaBatchTimer();
    positionMetaBatchTimer = setTimeout(() => {
        loadPositionMetaBatches().catch(() => {});
    }, 150);
}

function getPositionMarketSlug(pos) {
    return String(pos?.slug || pos?.marketSlug || pos?.market_slug || pos?.eventSlug || pos?.event_slug || '').trim();
}

async function loadPositionMetaBatches() {
    const batches = [];
    const seen = new Set();
    for (const pos of currentPositionsItems || []) {
        const slug = getPositionMarketSlug(pos);
        if (!slug || seen.has(slug)) continue;
        seen.add(slug);
        batches.push(slug);
    }
    if (!batches.length) return;

    const missing = batches.filter(slug => {
        return !Array.from(document.querySelectorAll('#positionsTableBody tr')).some(row => {
            const cellSlug = row.dataset.marketSlug || '';
            return cellSlug === slug && row.dataset.metaLoaded === '1';
        });
    });
    if (!missing.length) return;

    for (let i = 0; i < missing.length; i += 5) {
        const slugs = missing.slice(i, i + 5);
        const resp = await fetch('/api/followed-accounts/positions/meta', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ slugs }),
        });
        const result = await resp.json();
        if (result.code !== 0) continue;
        const metaMap = result.data || {};
        applyPositionMetaMap(metaMap);
    }
}

function applyPositionMetaMap(metaMap) {
    if (!metaMap || typeof metaMap !== 'object') return;
    const rows = Array.from(document.querySelectorAll('#positionsTableBody tr'));
    rows.forEach(row => {
        const slug = row.dataset.marketSlug || '';
        const meta = metaMap[slug];
        if (!meta) return;
        const iconCell = row.querySelector('.position-market-icon');
        const typeCell = row.querySelector('.position-type-cell');
        const statusCell = row.querySelector('.position-status-cell');
        const startCell = row.querySelector('.position-start-time-cell');
        if (row.dataset.hasOriginalType !== '1' && (meta.marketType || meta.market_type) && typeCell) {
            typeCell.textContent = meta.marketType || meta.market_type;
        }
        if (meta.icon && row.dataset.hasOriginalIcon !== '1' && !iconCell) {
            const marketCell = row.querySelector('.position-market-cell');
            if (marketCell) {
                const img = document.createElement('img');
                img.className = 'position-market-icon';
                img.alt = '';
                img.loading = 'lazy';
                img.src = meta.icon;
                marketCell.insertBefore(img, marketCell.firstChild);
            }
        } else if (meta.icon && row.dataset.hasOriginalIcon !== '1' && iconCell) {
            iconCell.src = meta.icon;
        }
        if (meta.eventStartTime && row.dataset.hasOriginalStart !== '1' && startCell) {
            startCell.textContent = fmtDateTimeMinute(meta.eventStartTime);
        }
        if (meta.eventStartTime && row.dataset.hasOriginalStart !== '1' && statusCell) {
            statusCell.dataset.eventStartTime = meta.eventStartTime;
        }
        row.dataset.metaLoaded = '1';
    });
    updatePositionStatusCells();
}

function fmtDecimal(n, digits = 4) {
    if (n == null || n === undefined || n === '') return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    return n.toFixed(digits);
}

function fmtPctValue(n) {
    if (n == null || n === undefined || n === '') return '-';
    n = parseFloat(n);
    if (isNaN(n)) return '-';
    return (n * 100).toFixed(2) + '%';
}

function positionChangeClass(n) {
    if (n == null || n === undefined || n === '') return '';
    n = parseFloat(n);
    if (isNaN(n)) return '';
    if (Math.abs(n) <= 0.02) return 'position-flat';
    return n > 0 ? 'position-rise' : 'position-fall';
}

function normalizePositionId(value) {
    return String(value || '').trim().toLowerCase();
}

function getPositionConditionId(pos) {
    return normalizePositionId(pos?.conditionId ?? pos?.condition_id ?? pos?.condition);
}

function getPositionAssetId(pos) {
    return normalizePositionId(
        pos?.asset
        ?? pos?.asset_id
        ?? pos?.token_id
        ?? pos?.tokenId
        ?? pos?.clob_token_id
        ?? pos?.clobTokenId
    );
}

function fmtOwnHoldingAvgPrice(value) {
    const price = parsePositionPrice(value);
    if (!Number.isFinite(price)) return '-';
    return (price * 100).toFixed(1) + '%';
}

function parsePositionPrice(value) {
    if (value == null || value === '') return null;
    const text = String(value).trim();
    if (!text) return null;
    const parsed = parseFloat(text.replace(/[$,\s]/g, ''));
    if (!Number.isFinite(parsed)) return null;
    if (text.includes('%')) return parsed / 100;
    return parsed;
}

function getPositionAvgPriceValue(pos) {
    return parsePositionPrice(
        pos?.avgPrice
        ?? pos?.avg_price
        ?? pos?.averagePrice
        ?? pos?.average_price
        ?? pos?.averageBuyPrice
        ?? pos?.average_buy_price
        ?? pos?.entryPrice
        ?? pos?.entry_price
    );
}

function getPositionSizeValue(pos) {
    const value = parseUsdLikeValue(pos?.size ?? pos?.quantity ?? pos?.shares);
    return value != null && Number.isFinite(value) ? value : null;
}

function renderOwnHoldingShareRatioHtml(pos, match) {
    const targetSize = getPositionSizeValue(pos);
    const ownSize = getPositionSizeValue(match);
    if (targetSize == null || ownSize == null || targetSize <= 0) return '';
    const ratio = ownSize / targetSize;
    if (!Number.isFinite(ratio)) return '';
    return `<span>份额比：${(ratio * 100).toFixed(3)}%</span>`;
}

function renderOwnHoldingSlippageHtml(pos, match, reverse) {
    if (reverse) {
        console.debug('[持仓v] 反向持仓不展示滑点', {
            conditionId: getPositionConditionId(pos),
            targetAsset: getPositionAssetId(pos),
            ownAsset: getPositionAssetId(match),
        });
        return '';
    }
    const targetAvgPrice = getPositionAvgPriceValue(pos);
    const ownAvgPrice = getPositionAvgPriceValue(match);
    if (targetAvgPrice == null || ownAvgPrice == null || targetAvgPrice === 0) {
        console.debug('[持仓v] 滑点暂无法计算', {
            conditionId: getPositionConditionId(pos),
            targetAsset: getPositionAssetId(pos),
            ownAsset: getPositionAssetId(match),
            targetAvgPrice,
            ownAvgPrice,
            targetPosition: pos,
            ownPosition: match,
        });
        return '<span class="position-own-holding-slippage-missing" title="缺少可计算的平均买入价格">滑点 -</span>';
    }
    const diffRatio = (targetAvgPrice - ownAvgPrice) / targetAvgPrice;
    const cls = diffRatio >= 0 ? 'position-own-holding-slippage-positive' : 'position-own-holding-slippage-negative';
    return `<span class="${cls}">滑点 ${positionSafeText(fmtPctValue(diffRatio))}</span>`;
}

function getOwnHoldingMatchesForPosition(pos) {
    const conditionId = getPositionConditionId(pos);
    if (!conditionId || !currentSelfPositionsByCondition.size) return [];
    return currentSelfPositionsByCondition.get(conditionId) || [];
}

function renderOwnHoldingDetails(pos) {
    const matches = getOwnHoldingMatchesForPosition(pos);
    if (!matches.length) return '';
    const rowAsset = getPositionAssetId(pos);
    return matches.map(match => {
        const amount = parseUsdLikeValue(match?.initialValue ?? match?.initial_value);
        const amountText = amount == null ? '-' : positionFmtFullMoney(amount);
        const avgText = fmtOwnHoldingAvgPrice(getPositionAvgPriceValue(match));
        const curText = fmtOwnHoldingAvgPrice(match?.curPrice ?? match?.cur_price ?? match?.currentPrice ?? match?.current_price);
        const matchAsset = getPositionAssetId(match);
        const reverse = rowAsset && matchAsset && rowAsset !== matchAsset;
        const slippageHtml = renderOwnHoldingSlippageHtml(pos, match, reverse);
        const shareRatioHtml = renderOwnHoldingShareRatioHtml(pos, match);
        return `<div class="position-own-holding-detail">
            <span class="position-own-holding-detail-label">持仓</span>
            <span>金额 ${positionSafeText(amountText)}</span>
            <span>均价： ${positionSafeText(avgText)} </span>
            <span>当前价格 ${positionSafeText(curText)}</span>
            ${slippageHtml}
            ${shareRatioHtml}
            ${reverse ? '<span class="position-own-holding-reverse">反向</span>' : ''}
        </div>`;
    }).join('');
}

function applySelfPositionBadges() {
    document.querySelectorAll('#positionsTableBody tr[data-position-index]').forEach(row => {
        const idx = Number(row.dataset.positionIndex);
        const toggle = row.querySelector('.position-own-holding-toggle');
        const detailRow = document.querySelector(`#positionsTableBody tr[data-position-detail-index="${idx}"]`);
        const detail = detailRow?.querySelector('.position-own-holding-details');
        if (!toggle || !detail || !Number.isFinite(idx)) return;
        const pos = currentPositionsItems[idx];
        const matches = getOwnHoldingMatchesForPosition(pos);
        toggle.classList.toggle('d-none', matches.length === 0);
        detailRow.classList.toggle('d-none', matches.length === 0);
        detail.innerHTML = renderOwnHoldingDetails(pos);
    });
}

function buildSelfPositionsConditionMap(items) {
    const next = new Map();
    (items || []).forEach(item => {
        const conditionId = getPositionConditionId(item);
        if (!conditionId) return;
        if (!next.has(conditionId)) next.set(conditionId, []);
        next.get(conditionId).push(item);
    });
    currentSelfPositionsByCondition = next;
}

async function getConfiguredSelfWallet() {
    if (currentSelfWalletLoaded) return currentSelfWallet;
    const resp = await fetch('/api/current-wallet');
    const result = await resp.json();
    if (result.code !== 0) throw new Error(result.msg || '获取当前钱包失败');
    currentSelfWallet = normalizePositionId(result.data?.wallet || '');
    currentSelfWalletLoaded = true;
    return currentSelfWallet;
}

async function loadSelfPositionsForComparison() {
    const seq = ++selfPositionsLoadSeq;
    currentSelfPositionsByCondition = new Map();
    applySelfPositionBadges();
    try {
        const wallet = await getConfiguredSelfWallet();
        if (!wallet || seq !== selfPositionsLoadSeq || !currentPositionsWallet) return;
        if (normalizePositionId(currentPositionsWallet) === wallet) {
            return;
        }
        const resp = await fetch('/api/followed-accounts/positions?wallet=' + encodeURIComponent(wallet));
        const result = await resp.json();
        if (result.code !== 0) throw new Error(result.msg || '加载自己的持仓失败');
        if (seq !== selfPositionsLoadSeq) return;
        buildSelfPositionsConditionMap(Array.isArray(result.data) ? result.data : []);
        applySelfPositionBadges();
    } catch (e) {
        console.warn('Load self positions for comparison failed:', e);
    }
}

window.viewPositions = viewPositions;
window.openPositionsDetailPage = openPositionsDetailPage;
window.initPositionsDetailPage = initPositionsDetailPage;
window.refreshPositions = refreshPositions;
window.switchPositionsTab = switchPositionsTab;
window.switchPositionsPnlRange = switchPositionsPnlRange;
window.switchClosedPositionsSort = switchClosedPositionsSort;
window.openPositionOrderPanel = openPositionOrderPanel;
window.refreshPositionOrderChart = refreshPositionOrderChart;
window.submitSelectedOrder = submitSelectedOrder;
window.closePositionOrderPanel = closePositionOrderPanel;
window.syncOrderPanelMode = syncOrderPanelMode;
window.scheduleOrderPreview = scheduleOrderPreview;
window.previewSelectedOrder = previewSelectedOrder;
window.copyPositionMarketName = copyPositionMarketName;
window.selectPositionRow = selectPositionRow;
window.selectPositionRowByIndex = selectPositionRowByIndex;
document.getElementById('positionsActivityPrev')?.addEventListener('click', () => loadPositionsSubpage('activity', -1));
document.getElementById('positionsActivityNext')?.addEventListener('click', () => loadPositionsSubpage('activity', 1));
document.getElementById('positionsRawActivityPrev')?.addEventListener('click', () => loadRawActivity(-1));
document.getElementById('positionsRawActivityNext')?.addEventListener('click', () => loadRawActivity(1));
bindPositionRowSelection();
const positionsPnlCanvas = document.getElementById('positionsPnlChart');
if (positionsPnlCanvas) {
    positionsPnlCanvas.addEventListener('mousemove', handlePositionsPnlMouseMove);
    positionsPnlCanvas.addEventListener('mouseleave', () => {
        const tooltip = document.getElementById('positionsPnlTooltip');
        if (tooltip) tooltip.style.display = 'none';
        // 移出曲线后，左上角盈亏数字恢复为最后一个点
        updatePositionsPnlValue(currentPositionsPnlPoints);
    });
}
window.addEventListener('resize', () => {
    if (currentPositionsPnlPoints.length) {
        drawPositionsPnlChart(currentPositionsPnlPoints);
    }
});
})();
