(() => {
    const $ = (id) => document.getElementById(id);
    const safe = (value) => String(value ?? '-');
    const shortText = (value) => {
        const text = safe(value);
        return text.length > 48 ? text.slice(0, 20) + '...' + text.slice(-18) : text;
    };
    const showError = (message) => window.showToast ? window.showToast(message, 'danger') : window.alert(message);

    function renderResults(wallets) {
        const wrap = $('pbResult');
        wrap.innerHTML = (Array.isArray(wallets) ? wallets : []).map((item) => {
            const wallet = safe(item.wallet);
            const head = '<div class="pb-wallet-head">'
                + '<span class="wallet-addr" title="' + wallet + '">' + wallet + '</span>'
                + '<span class="text-muted">' + item.count + ' 个 · ' + safe(item.total_value) + ' USDC</span></div>';
            let body;
            if (item.error) {
                body = '<div class="pb-error">查询失败：' + safe(item.error) + '</div>';
            } else if (!Array.isArray(item.positions) || !item.positions.length) {
                body = '<div class="text-muted" style="font-size:.78rem;">暂无生效持仓</div>';
            } else {
                body = '<div class="table-responsive"><table class="table table-sm pb-table">'
                    + '<thead><tr><th>市场</th><th>结果</th><th class="text-end">数量</th><th class="text-end">当前价值</th><th class="text-end">当前价格</th></tr></thead><tbody>'
                    + item.positions.map((p) => {
                        const market = p.title || p.slug || p.conditionId || '-';
                        const outcome = p.outcome ?? p.outcomeIndex ?? p.asset ?? '-';
                        const size = p.size ?? '-';
                        const value = p.currentValue ?? p.current_value ?? p.value ?? '-';
                        const price = p.curPrice ?? p.price ?? '-';
                        return '<tr><td title="' + safe(market).replaceAll('"', '&quot;') + '">' + shortText(market) + '</td>'
                            + '<td>' + safe(outcome) + '</td><td class="text-end">' + safe(size) + '</td>'
                            + '<td class="text-end">' + safe(value) + '</td><td class="text-end">' + safe(price) + '</td></tr>';
                    }).join('') + '</tbody></table></div>';
            }
            return '<div class="pb-wallet">' + head + body + '</div>';
        }).join('') || '<div class="text-muted" style="font-size:.78rem;">无结果</div>';
    }

    async function load() {
        const input = String($('pbWallets').value || '').trim();
        if (!input) return showError('请输入钱包地址');
        const button = $('pbButton');
        const status = $('pbStatus');
        button.disabled = true;
        status.hidden = false;
        status.textContent = '正在查询，请稍候...';
        try {
            const response = await fetch('/api/user-diagnostic/positions-batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ wallets: input }),
            });
            const payload = await response.json();
            if (!response.ok || payload.code !== 0) throw new Error(payload.msg || '批量查询失败');
            renderResults(payload.data.wallets);
            status.textContent = '查询完成';
        } catch (error) {
            status.textContent = '';
            showError(error.message || '批量查询失败');
        } finally {
            button.disabled = false;
        }
    }

    $('pbButton')?.addEventListener('click', load);
    $('pbWallets')?.addEventListener('keydown', (event) => {
        if ((event.ctrlKey || event.metaKey) && event.key === 'Enter') load();
    });
})();
