// Shared WMV top nav: Mind map · Reels · Ideas · Gaps · Copy · Scripts · Library · Clean up. Relative links (all pages live under /wmv/).
// Every page has <nav id="wmv-nav"> in its header; a page without one gets a small floating pill as a fallback.
(function () {
  const links = [['./', 'Mind map'], ['reels', 'Reels'], ['ideas', 'Ideas'], ['gaps', 'Gaps'], ['copy', 'Copy'], ['scripts', 'Scripts'], ['library', 'Library'], ['cleanup', 'Clean up']];
  const here = location.pathname.replace(/\/+$/, '').split('/').pop();
  const current = here === 'wmv' || here === '' ? './' : here;
  const css = `
  .wmv-nav{display:flex;gap:4px;align-items:center;font:500 13px -apple-system,'Inter',sans-serif;
    min-width:0;max-width:100%;overflow-x:auto;scrollbar-width:none;-webkit-overflow-scrolling:touch}
  .wmv-nav::-webkit-scrollbar{display:none}
  .wmv-nav a{color:#8888a0;text-decoration:none;padding:6px 10px;border-radius:8px;white-space:nowrap;border:0;background:none;font-size:13px;flex:0 0 auto}
  .wmv-nav a:hover{color:#e0e0e8;background:#1e1e2e}
  .wmv-nav a.on{color:#111;background:#f4c430}
  .wmv-nav-float{position:fixed;left:50%;bottom:14px;transform:translateX(-50%);z-index:50;background:#12121acc;
    border:1px solid #1e1e2e;border-radius:12px;padding:4px;backdrop-filter:blur(6px);max-width:calc(100vw - 32px)}
  @media (max-width:520px){.wmv-nav{order:10;flex:1 0 100%}.wmv-nav a{padding:6px 8px}}`;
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
    host.setAttribute('aria-label', 'WMV pages');
    host.textContent = '';
    for (const [href, label] of links) {
      const a = document.createElement('a');
      a.href = href;
      a.textContent = label;
      if (href === current) { a.className = 'on'; a.setAttribute('aria-current', 'page'); }
      host.appendChild(a);
    }
    const on = host.querySelector('a.on');
    if (on && host.scrollWidth > host.clientWidth) host.scrollLeft = on.offsetLeft - 8;
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', render);
  else render();
})();
