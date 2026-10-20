// Shared WMV top nav: Mind map · Copy · Scripts · Library. Relative links (all pages live under /wmv/).
// Pages with <nav id="wmv-nav"> get it inline; others (the mind map) get a small floating pill.
(function () {
  const links = [['./', 'Mind map'], ['copy', 'Copy'], ['scripts', 'Scripts'], ['library', 'Library']];
  const here = location.pathname.replace(/\/+$/, '').split('/').pop();
  const current = here === 'wmv' || here === '' ? './' : here;
  const css = `
  .wmv-nav{display:flex;gap:4px;align-items:center;font:500 13px -apple-system,'Inter',sans-serif}
  .wmv-nav a{color:#8888a0;text-decoration:none;padding:6px 10px;border-radius:8px;white-space:nowrap}
  .wmv-nav a:hover{color:#e0e0e8;background:#1e1e2e}
  .wmv-nav a.on{color:#111;background:#f4c430}
  .wmv-nav-float{position:fixed;left:50%;bottom:14px;transform:translateX(-50%);z-index:50;background:#12121acc;
    border:1px solid #1e1e2e;border-radius:12px;padding:4px;backdrop-filter:blur(6px)}`;
  const style = document.createElement('style');
  style.textContent = css;
  document.head.appendChild(style);
  function render() {
    let host = document.getElementById('wmv-nav');
    if (!host) {
      host = document.createElement('nav');
      host.className = 'wmv-nav-float';
      document.body.appendChild(host);
    }
    host.classList.add('wmv-nav');
    host.textContent = '';
    for (const [href, label] of links) {
      const a = document.createElement('a');
      a.href = href;
      a.textContent = label;
      if (href === current) a.className = 'on';
      host.appendChild(a);
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', render);
  else render();
})();
