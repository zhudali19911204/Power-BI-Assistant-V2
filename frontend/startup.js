const help = document.getElementById('startup-help');
import('./app.js')
  .then((app) => app.ready)
  .then(
    () => help.remove(),
    (error) => {
      const detail = help.querySelector('[data-startup-error]');
      detail.textContent = (error && error.message) || String(error);
      detail.hidden = false;
      help.open = true;
    }
  );
