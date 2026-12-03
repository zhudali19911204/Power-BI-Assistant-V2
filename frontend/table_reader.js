import { serviceText, tr } from './i18n.js';
import { escapeHtml as esc } from './html.js';

export const WIDE_TABLE_COLUMNS = 6;

export function resultTable(columns, rows) {
  const wide = columns.length >= WIDE_TABLE_COLUMNS;
  const content = (html) => (wide ? `<span class="table-cell-text">${html}</span>` : html);
  const cell = (value) =>
    value === null || value === undefined ? `<span class="analysis-null">${tr('空值')}</span>` : esc(value);
  const headers = columns.map((column) => `<th scope="col">${content(esc(column))}</th>`).join('');
  const body = rows
    .map((row) => {
      const cells = columns.map((column) => `<td>${content(cell(row[column]))}</td>`).join('');
      return `<tr>${cells}</tr>`;
    })
    .join('');
  return `<table${wide ? ' class="wide-data-table"' : ''}><thead><tr>${headers}</tr></thead><tbody>${body}</tbody></table>`;
}

/** Enlarge the displayed reply table or the rows saved for a particular query. */
export function createTableTools(dialog, { getQuery, onNotice = () => {} }) {
  const body = dialog.querySelector('[data-table-reader-body]');
  const summary = dialog.querySelector('[data-table-reader-summary]');
  const download = dialog.querySelector('[data-table-reader-download]');
  const footer = dialog.querySelector('.table-reader-footer');
  const title = dialog.querySelector('#table-reader-title');
  let opener = null;
  dialog.addEventListener('close', () => {
    body.replaceChildren();
    summary.replaceChildren();
    download.removeAttribute('href');
    if (opener?.isConnected) opener.focus();
    opener = null;
  });
  dialog.addEventListener('cancel', (event) => {
    event.preventDefault();
    dialog.close();
  });
  return {
    handleClick(button) {
      if (button.hasAttribute('data-table-reader-close')) {
        dialog.close();
        return true;
      }
      const replyTable = button.hasAttribute('data-reply-table-expand');
      if (replyTable) {
        const table = button.closest('.markdown-table')?.querySelector('table');
        if (!table) return false;
        title.textContent = tr('回复中的表格');
        summary.textContent = tr(
          '{0} 行 · {1} 列',
          table.querySelectorAll('tbody tr').length,
          table.querySelectorAll('thead th').length
        );
        if (button.closest('.message.streaming'))
          summary.textContent += ' · ' + tr('正在生成，显示打开时的内容');
        body.replaceChildren(table.cloneNode(true));
        download.removeAttribute('href');
      } else {
        if (!button.hasAttribute('data-table-expand')) return false;
        const query = getQuery(button.dataset.tableExpand);
        if (!query?.ok || !query.rows?.length) {
          onNotice(tr('本条结果暂不可用，请返回对话后重试'));
          return true;
        }
        title.textContent = `${query.label || tr('分析结果')} · ${query.title || tr('结果表格')}`;
        summary.innerHTML = `<p>${tr('本次已保留 {0} 行 · {1} 列{2}', query.rows.length, (query.columns || []).length, query.truncated ? ` ${tr('· 结果已截断，仅显示已保留部分')}` : '')}</p>
        ${query.created_at ? `<p>${tr('查询时间：{0}', esc(query.created_at))}</p>` : ''}
        ${(query.warnings || []).map((w) => `<p>${esc(serviceText(w))}</p>`).join('')}`;
        body.innerHTML = resultTable(query.columns || [], query.rows);
        download.href = `/api/analysis/${encodeURIComponent(query.id)}/csv`;
        download.textContent = tr('下载本次结果 CSV{0}', query.truncated ? tr('（已截断）') : '');
      }
      opener = button;
      footer.hidden = replyTable;
      body.classList.toggle('markdown-table', replyTable);
      body.setAttribute('aria-label', replyTable ? tr('可滚动表格') : tr('分析结果表格，可横向或纵向滚动'));
      body.scrollTop = 0;
      body.scrollLeft = 0;
      if (!dialog.open) dialog.showModal();
      return true;
    },
  };
}
