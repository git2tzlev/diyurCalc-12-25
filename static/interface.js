/* Progressive presentation only: leave report data and action handlers intact. */
document.addEventListener('DOMContentLoaded', () => {
  const path = window.location.pathname.replace(/\/$/, '') || '/';
  document.querySelectorAll('.app-header a[href]').forEach(link => {
    const target = new URL(link.href, window.location.origin).pathname;
    const isGuide = target === '/' && path.startsWith('/guide/');
    if (target === path || isGuide) link.setAttribute('aria-current', 'page');
  });

  document.querySelectorAll('main table').forEach(table => {
    let parent = table.parentElement;
    while (parent && parent.tagName !== 'MAIN') {
      if (/(auto|scroll)/.test(getComputedStyle(parent).overflowX)) return;
      parent = parent.parentElement;
    }
    const region = document.createElement('div');
    region.className = 'data-table-scroll';
    region.setAttribute('role', 'region');
    region.setAttribute('aria-label', 'טבלת נתונים — גלילה אופקית');
    region.tabIndex = 0;
    table.before(region);
    region.appendChild(table);
  });
});
