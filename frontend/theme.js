import { tr } from './i18n.js';
import { icon } from './icons.js';

export function mountTheme(doc, { save, onError }) {
  const root = doc.documentElement;
  const button = doc.querySelector('#theme-toggle');
  const themeColor = doc.querySelector('meta[name="theme-color"]');

  function updateTitle() {
    button.title = tr(root.dataset.theme === 'dark' ? '切换到浅色主题' : '切换到深色主题');
  }

  function apply(theme) {
    const dark = theme === 'dark';
    root.dataset.theme = theme;
    button.setAttribute('aria-pressed', String(dark));
    button.innerHTML = icon(dark ? 'sun' : 'moon');
    themeColor.content = dark ? '#191d23' : '#f5c542';
    updateTitle();
  }

  apply(root.dataset.theme === 'dark' ? 'dark' : 'light');
  doc.addEventListener('languagechange', updateTitle);
  let saves = Promise.resolve();
  button.onclick = () => {
    const next = root.dataset.theme === 'light' ? 'dark' : 'light';
    apply(next);
    const write = saves
      .then(() => save(next))
      .catch(() => {
        if (saves === write) onError(tr('主题偏好未保存，重启后请重新选择。'));
      });
    saves = write;
    return write;
  };
}
