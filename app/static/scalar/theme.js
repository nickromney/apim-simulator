(() => {
  const control = document.getElementById('theme-select');
  const media = matchMedia('(prefers-color-scheme: dark)');
  let preference = 'system';
  try { const saved = localStorage.getItem('apim-appearance'); if (['light','dark','system'].includes(saved)) preference = saved; } catch {}
  // The console is another origin and cannot share this page's storage, so a link carries the choice.
  const address = new URL(location.href);
  const linked = address.searchParams.get('appearance');
  if (linked !== null) {
    if (['light','dark','system'].includes(linked)) { preference = linked; try { localStorage.setItem('apim-appearance', linked); } catch {} }
    address.searchParams.delete('appearance');
    history.replaceState(null, '', address);
  }
  control.value = preference;
  const apply = () => {
    document.documentElement.dataset.theme = preference === 'system' ? (media.matches ? 'dark' : 'light') : preference;
    for (const link of document.querySelectorAll('[data-app-link]')) {
      const target = new URL(link.href);
      target.searchParams.set('appearance', preference);
      link.href = target.href;
    }
    window.dispatchEvent(new Event('apim-theme-change'));
  };
  control.addEventListener('change', () => { preference = control.value; try { localStorage.setItem('apim-appearance', preference); } catch {} apply(); });
  media.addEventListener('change', apply);
  apply();
})();
