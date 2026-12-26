/* 真实网络提示、提交防连点和本地浏览器打印。 */
(() => {
  const banner = document.getElementById('offline');
  const updateNetwork = () => { if (banner) banner.hidden = navigator.onLine; };
  addEventListener('online', updateNetwork);
  addEventListener('offline', updateNetwork);
  updateNetwork();
  document.querySelectorAll('[data-print]').forEach(button => button.addEventListener('click', () => window.print()));
  // 打印必须包含折叠的计算明细和逐日数字，结束或取消打印后恢复原来的展开状态。
  const printDetails = new Map();
  addEventListener('beforeprint', () => {
    document.querySelectorAll('.more-details:has(.metrics), .chart-table').forEach(details => {
      if (!printDetails.has(details)) printDetails.set(details, details.open);
      details.open = true;
    });
  });
  addEventListener('afterprint', () => {
    printDetails.forEach((wasOpen, details) => { details.open = wasOpen; });
    printDetails.clear();
  });
  document.querySelectorAll('form[data-command]').forEach(form => {
    form.addEventListener('submit', event => {
      if (!navigator.onLine) { event.preventDefault(); updateNetwork(); return; }
      if (form.dataset.submitting) { event.preventDefault(); return; }
      form.dataset.submitting = 'true';
      const button = form.querySelector('button[type=submit]');
      button.disabled = true;
      button.textContent = '正在保存，请留在这页…';
    });
  });
  // 返回上一页时恢复可用性；命令幂等仍由服务端保障。
  addEventListener('pageshow', () => document.querySelectorAll('form[data-command]').forEach(form => {
    delete form.dataset.submitting;
    const button = form.querySelector('button[type=submit]');
    button.disabled = false;
    button.textContent = '保存';
  }));
  const packagingNode = document.getElementById('packaging-data');
  if (packagingNode) {
    const data = JSON.parse(packagingNode.textContent);
    const preview = document.getElementById('quantity-preview');
    const updatePreview = () => {
      if (document.querySelector('[name=business_date]').value !== data._business_date) {
        preview.textContent = '日期改了，数量换算先暂停。保存时会按那天的每箱片数核对。';
        return;
      }
      const rows = ['', 'line2_', 'line3_'].flatMap((prefix, index) => {
        const pack = data[document.querySelector(`[name=${prefix}product_id]`)?.value];
        const quantity = Number(document.querySelector(`[name=${prefix}quantity]`)?.value);
        if (!pack || !Number.isFinite(quantity) || quantity <= 0) return [];
        let text = `第${index + 1}行：${quantity}${pack.base_unit}`;
        if (pack.base_unit === '片' && pack.pieces_per_box) {
          text += ` / ${Math.floor(quantity / pack.pieces_per_box)}箱 ${quantity % pack.pieces_per_box}片`;
          if (pack.area_per_piece) text += ` / ${Number((quantity * Number(pack.area_per_piece)).toFixed(6))}㎡`;
        }
        return [text];
      });
      preview.textContent = rows.length ? `${rows.join('；')}。只是换算数量，保存后再核对订单。` : '选好商品、填总片数后，就能看到是多少箱、多少平方米。';
    };
    document.getElementById('command-form').addEventListener('input', updatePreview);
    document.getElementById('command-form').addEventListener('change', updatePreview);
    updatePreview();
  }
  // 图上选择只更新查看日期；金额原文来自只读接口，不在浏览器重新算账。
  document.querySelectorAll('[data-trend]').forEach(chart => {
    const selector = chart.querySelector('[data-chart-select]');
    const readout = chart.querySelector('[data-chart-readout]');
    if (!selector || !readout) return;
    selector.addEventListener('change', () => {
      const selected = selector.selectedOptions[0];
      if (!selected) return;
      readout.textContent = `${selected.value}：卖出 ${selected.dataset.sales} 元 · 收款 ${selected.dataset.receipts} 元${selected.dataset.recorded === '无' ? '（当天没登记）' : ''}`;
      chart.querySelectorAll('[data-day]').forEach(day => day.classList.toggle('selected-day', day.dataset.day === selected.value));
    });
  });
  document.getElementById('receipt')?.scrollIntoView({block:'nearest'});
})();
