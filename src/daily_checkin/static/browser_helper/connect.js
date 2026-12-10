/* Content script for the local helper page. Only runs on http://127.0.0.1 and
 * only signals the background when this page carries the relay meta marker. */

(() => {
  if (window.top !== window) return;
  const marker = document.querySelector('meta[name="daily-checkin-browser-relay"]');
  if (!marker || location.pathname !== '/browser-login.html') return;
  chrome.runtime.sendMessage({type: 'connect'});
})();
