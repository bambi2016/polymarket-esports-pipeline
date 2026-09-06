(function () {
    const state = {
        scores: new Map(),
        loading: new Set(),
    };

    function text(v) {
        return String(v == null ? '' : v).replace(/[&<>"']/g, ch => ({
            '&': '&amp;',
            '<': '&lt;',
            '>': '&gt;',
            '"': '&quot;',
            "'": '&#39;',
        }[ch]));
    }

    function fmtMoney(v) {
        const n = Number(v || 0);
        if (!Number.isFinite(n)) return '-';
        return '$' + n.toLocaleString(undefined, { maximumFractionDigits: 2 });
    }

    function fmtInt(v) {
        const n = Number(v || 0);
        if (!Number.isFinite(n)) return '-';
        return Math.round(n).toLocaleString();
    }

    function fmtPercent(v) {
        if (v == null || v === '') return '--';
        const n = Number(v);
        if (!Number.isFinite(n)) return '--';
        return (n * 100).toFixed(2) + '%';
    }

    function fmtRoiMetric(metrics, period) {
        const value = fmtPercent(metrics[period + '_roi']);
        if (metrics[period + '_roi_complete']) return value;
        return `${value} <i class="bi bi-exclamation-triangle-fill text-warning ms-1" title="历史数据不完整" aria-label="历史数据不完整"></i>`;
    }

    function fmtScore(v) {
        const n = Number(v);
        return Number.isFinite(n) ? n.toFixed(1) : '-';
    }

    function levelClass(score) {
        if (Number(score) >= 75) return 'score-high';
        if (Number(score) >= 55) return 'score-mid';
        return 'score-low';
    }

    function scoreSummaryFromSaved(wallet, saved) {
        if (!saved || saved.account_score == null || saved.account_score === '') return null;
        return {
            wallet: String(wallet || '').toLowerCase(),
            score: {
                expert_score: Number(saved.account_score),
                hidden_master_score: saved.hidden_master_score == null ? null : Number(saved.hidden_master_score),
                confidence: saved.score_confidence == null ? null : Number(saved.score_confidence),
            },
            generated_at: saved.score_generated_at || '',
        };
    }

    function renderScoreCell(wallet, saved) {
        const key = String(wallet || '').toLowerCase();
        if (state.loading.has(key)) {
            return '<span class="account-score-badge score-loading">计算中</span>';
        }
        const result = state.scores.get(key) || scoreSummaryFromSaved(key, saved);
        if (!result) return '<span class="text-muted">-</span>';
        const score = result.score || {};
        return `<button type="button" class="account-score-badge ${levelClass(score.expert_score)} border-0" title="查看评分详情" onclick="openAccountScoreDetail('${text(key)}')">${fmtScore(score.expert_score)}</button>`;
    }

    function metricRow(label, value) {
        return `<div class="account-score-metric"><span>${text(label)}</span><span>${value}</span></div>`;
    }

    function dimensionCards(score) {
        const dims = score.dimension_scores || {};
        return Object.keys(dims).map(key => {
            const d = dims[key] || {};
            const value = Number(d.score || 0);
            const unavailable = !d.available;
            return `<div class="account-score-dimension">
                <div class="dimension-head">
                    <span>${text(d.label || key)}</span>
                    <span>${unavailable ? '数据不足' : fmtScore(value)}</span>
                </div>
                <div class="account-score-bar"><span style="width:${Math.max(0, Math.min(100, value))}%"></span></div>
            </div>`;
        }).join('');
    }

    function cleanupModalBackdropIfIdle() {
        const hasVisibleModal = !!document.querySelector('.modal.show');
        if (hasVisibleModal) return;
        document.querySelectorAll('.modal-backdrop').forEach(backdrop => backdrop.remove());
        document.body.classList.remove('modal-open');
        document.body.style.removeProperty('overflow');
        document.body.style.removeProperty('padding-right');
    }

    function showAccountScoreModal(modalEl) {
        if (!modalEl || !window.bootstrap) return;
        const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
        if (!modalEl.dataset.scoreCleanupBound) {
            modalEl.addEventListener('hidden.bs.modal', cleanupModalBackdropIfIdle);
            modalEl.dataset.scoreCleanupBound = '1';
        }
        modal.show();
    }

    function renderDetail(result) {
        const metrics = result.metrics || {};
        const score = result.score || {};
        const penalty = ((score.penalties || {}).max_profit_dependency) || {};
        const lifetimeContext = score.lifetime_roi_context || {};
        const roiTrend = score.roi_trend || {};
        const missing = score.missing_fields || [];
        const ratio = penalty.ratio == null ? '-' : fmtPercent(penalty.ratio);
        return `
            <div class="account-score-hero">
                <div class="account-score-card">
                    <div class="label">专家质量分</div>
                    <div class="value">${fmtScore(score.expert_score)}</div>
                    <div class="hint">扣除单次盈利依赖后</div>
                </div>
                <div class="account-score-card">
                    <div class="label">隐藏大佬分</div>
                    <div class="value">${fmtScore(score.hidden_master_score)}</div>
                    <div class="hint">含关注量缺失的中性处理</div>
                </div>
                <div class="account-score-card">
                    <div class="label">数据置信度</div>
                    <div class="value">${fmtScore(score.confidence)}%</div>
                    <div class="hint">${missing.length ? '部分指标缺失' : '核心指标完整'}</div>
                </div>
            </div>

            <div class="alert ${Number(penalty.deduction || 0) > 0 ? 'alert-warning' : 'alert-light'} py-2 mb-2">
                最高盈利 / 总盈利：<strong>${ratio}</strong>，单次盈利依赖惩罚：<strong>-${Number(penalty.deduction || 0).toFixed(0)}</strong>
                ${penalty.message ? `<div class="small mt-1">${text(penalty.message)}</div>` : ''}
            </div>

            <div class="account-score-section-title">核心指标</div>
            <div class="account-score-grid">
                ${metricRow('生命周期ROI', fmtRoiMetric(metrics, 'all'))}
                ${metricRow('月ROI', fmtRoiMetric(metrics, 'month'))}
                ${metricRow('周ROI', fmtRoiMetric(metrics, 'week'))}
                ${metricRow('日ROI', fmtRoiMetric(metrics, 'day'))}
                ${metricRow('生效中持仓', fmtInt(metrics.active_positions))}
                ${metricRow('已结束持仓', metrics.closed_positions == null ? '数据不足' : fmtInt(metrics.closed_positions))}
                ${metricRow('持仓价值', fmtMoney(metrics.position_value))}
                ${metricRow('最高盈利', fmtMoney(metrics.max_profit))}
                ${metricRow('总盈利', fmtMoney(metrics.total_profit))}
                ${metricRow('总预测数', fmtInt(metrics.total_predictions))}
                ${metricRow('用户创建时间', text(metrics.join_time || '-'))}
                ${metricRow('近100笔最大金额', fmtMoney(metrics.max_trade_amount))}
                ${metricRow('核心中位数金额', fmtMoney(metrics.core_median_amount))}
                ${metricRow('被关注量', metrics.follower_count == null ? '数据不足' : fmtInt(metrics.follower_count))}
                ${metricRow('用户创建事件', metrics.created_events == null ? '数据不足' : fmtInt(metrics.created_events))}
                ${metricRow('ROI趋势', text(roiTrend.direction || '数据不足'))}
                ${metricRow('最近30条趋势分', roiTrend.recent_30_score == null ? '数据不足' : fmtScore(roiTrend.recent_30_score))}
                ${metricRow('最近60条趋势分', roiTrend.recent_60_score == null ? '数据不足' : fmtScore(roiTrend.recent_60_score))}
                ${metricRow('综合波动率', score.volatility && score.volatility.combined != null ? fmtPercent(score.volatility.combined) : '数据不足')}
                ${metricRow('波动稳定性分', score.volatility && score.volatility.stability_score != null ? fmtScore(score.volatility.stability_score) : '数据不足')}
            </div>

            ${lifetimeContext.message ? `<div class="alert ${lifetimeContext.negative_lifetime_exception ? 'alert-warning' : 'alert-danger'} py-2 mb-2">${text(lifetimeContext.message)}</div>` : ''}

            <div class="account-score-section-title">维度得分</div>
            <div class="account-score-dimensions">${dimensionCards(score)}</div>

            ${missing.length ? `<div class="account-score-section-title">缺失指标</div><div class="account-score-missing">${missing.map(item => `<span>${text(item)}</span>`).join('')}</div>` : ''}
        `;
    }

    function openAccountScoreModal(result) {
        const modalEl = document.getElementById('accountScoreModal');
        if (!modalEl) return;
        const title = document.getElementById('accountScoreTitle');
        const subtitle = document.getElementById('accountScoreSubtitle');
        const body = document.getElementById('accountScoreBody');
        const metrics = result.metrics || {};
        if (title) title.textContent = (metrics.user_name || '账号') + ' 评分';
        if (subtitle) subtitle.textContent = metrics.wallet || result.wallet || '';
        if (body) body.innerHTML = renderDetail(result);
        showAccountScoreModal(modalEl);
    }

    async function openAccountScoreDetail(wallet, event) {
        if (event) event.stopPropagation();
        const key = String(wallet || '').toLowerCase();
        const result = state.scores.get(key);
        if (result && result.metrics && result.score && result.score.dimension_scores) {
            openAccountScoreModal(result);
            return;
        }
        const modalEl = document.getElementById('accountScoreModal');
        const body = document.getElementById('accountScoreBody');
        const title = document.getElementById('accountScoreTitle');
        const subtitle = document.getElementById('accountScoreSubtitle');
        if (title) title.textContent = '账号评分';
        if (subtitle) subtitle.textContent = key;
        if (body) body.innerHTML = '<div class="text-center text-muted py-4">加载评分明细...</div>';
        showAccountScoreModal(modalEl);
        try {
            const resp = await fetch('/api/account-score/detail?wallet=' + encodeURIComponent(key));
            const data = await resp.json();
            if (!resp.ok || data.code !== 0) throw new Error(data.msg || '加载评分明细失败');
            state.scores.set(key, data.data);
            openAccountScoreModal(data.data);
        } catch (err) {
            if (body) body.innerHTML = '<div class="alert alert-danger mb-0">加载评分明细失败: ' + text(err.message) + '</div>';
        }
    }

    function setLoading(wallet, loading, rerender) {
        const key = String(wallet || '').toLowerCase();
        if (loading) state.loading.add(key);
        else state.loading.delete(key);
        if (typeof rerender === 'function') rerender();
    }

    async function fetchScore(wallet, options) {
        const key = String(wallet || '').toLowerCase();
        const opts = options || {};
        setLoading(key, true, opts.rerender);
        try {
            const resp = await fetch('/api/account-score/realtime?wallet=' + encodeURIComponent(key));
            const result = await resp.json();
            if (!resp.ok || result.code !== 0) throw new Error(result.msg || '评分失败');
            state.scores.set(key, result.data);
            if (typeof opts.rerender === 'function') opts.rerender();
            if (!opts.silent) openAccountScoreModal(result.data);
            return result.data;
        } catch (err) {
            if (window.showToast) {
                window.showToast('评分失败: ' + err.message, 'danger', { id: 'accountScoreError' });
            } else {
                alert('评分失败: ' + err.message);
            }
            throw err;
        } finally {
            setLoading(key, false, opts.rerender);
        }
    }

    async function batchScore(wallets, options) {
        const opts = options || {};
        const cleanWallets = Array.from(new Set((wallets || [])
            .map(wallet => String(wallet || '').toLowerCase())
            .filter(wallet => wallet.startsWith('0x'))));
        cleanWallets.forEach(wallet => state.loading.add(wallet));
        if (typeof opts.rerender === 'function') opts.rerender();
        try {
            const resp = await fetch('/api/account-score/batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ wallets: cleanWallets }),
            });
            const result = await resp.json();
            if (!resp.ok || result.code !== 0) throw new Error(result.msg || '批量评分失败');
            (result.data.items || []).forEach(item => {
                state.scores.set(String(item.wallet || '').toLowerCase(), item);
            });
            if (typeof opts.rerender === 'function') opts.rerender();
            return result.data;
        } finally {
            cleanWallets.forEach(wallet => state.loading.delete(wallet));
            if (typeof opts.rerender === 'function') opts.rerender();
        }
    }

    window.AccountScoreUI = {
        renderScoreCell,
        fetchScore,
        batchScore,
        openAccountScoreDetail,
        getScore: wallet => state.scores.get(String(wallet || '').toLowerCase()),
    };
    window.openAccountScoreDetail = openAccountScoreDetail;
})();
