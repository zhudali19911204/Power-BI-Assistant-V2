import { escapeHtml } from './html.js';
import { codeBlock } from './code_blocks.js';
import { icon } from './icons.js';
import { tr } from './i18n.js';
import { WIDE_TABLE_COLUMNS } from './table_reader.js';
import MarkdownIt from './vendor/markdown-it.mjs';

export { escapeHtml };

// Use the locally bundled browser build so desktop use never needs npm or a CDN.
// Model-provided HTML stays literal; only the parser's own elements can enter the DOM.
const parser = new MarkdownIt({ html: false, breaks: true, linkify: false, typographer: false });

parser.renderer.rules.fence = (tokens, index) =>
  codeBlock(tokens[index].content.replace(/\n$/, ''), tokens[index].info.trim().split(/\s+/)[0]) + '\n';
parser.renderer.rules.code_block = (tokens, index) =>
  codeBlock(tokens[index].content.replace(/\n$/, '')) + '\n';

// Keep references readable without loading model-supplied remote images into the local app.
parser.renderer.rules.image = (tokens, index, options, env, renderer) =>
  escapeHtml(renderer.renderInlineAsText(tokens[index].children, options, env));
parser.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
  tokens[index].attrSet('target', '_blank');
  tokens[index].attrSet('rel', 'noopener noreferrer');
  return renderer.renderToken(tokens, index, options);
};

// Table alignment uses classes rather than inline styles, in line with the desktop CSP.
for (const rule of ['th_open', 'td_open']) {
  parser.renderer.rules[rule] = (tokens, index, options, env, renderer) => {
    const token = tokens[index],
      style = token.attrIndex('style');
    if (style >= 0) {
      const align = /^text-align:(left|center|right)$/.exec(token.attrs[style][1]);
      token.attrs.splice(style, 1);
      if (align) token.attrJoin('class', 'md-align-' + align[1]);
    }
    if (rule === 'th_open') token.attrSet('scope', 'col');
    // Let long identifiers wrap in a small table while keeping ordinary words and amounts intact.
    if (/\S{40}/u.test(tokens[index + 1].content)) token.attrJoin('class', 'md-long-token');
    return renderer.renderToken(tokens, index, options) + '<span class="table-cell-text">';
  };
}
for (const rule of ['th_close', 'td_close']) {
  parser.renderer.rules[rule] = (tokens, index, options, env, renderer) =>
    '</span>' + renderer.renderToken(tokens, index, options);
}
parser.renderer.rules.table_open = (tokens, index, options, env) => {
  let columns = 0;
  for (let i = index + 1; i < tokens.length && tokens[i].type !== 'thead_close'; i++) {
    if (tokens[i].type === 'th_open') columns++;
  }
  const wide = columns >= WIDE_TABLE_COLUMNS;
  const toolbar =
    wide && env.expandTables
      ? `<div class="analysis-table-toolbar"><span>${tr('{0} 列', columns)}</span><button type="button" class="text-link" data-reply-table-expand aria-haspopup="dialog">${icon('expand')}${tr('放大查看')}</button></div>`
      : '';
  return `<div class="markdown-table">${toolbar}<div class="markdown-table-scroll" tabindex="0" role="region" aria-label="${tr('可滚动表格')}"><table${wide ? ' class="wide-data-table"' : ''}>\n`;
};
parser.renderer.rules.table_close = () => '</table></div></div>\n';

export function markdown(text, { expandTables = false } = {}) {
  return parser.render(String(text ?? ''), { expandTables });
}
