/* The DNR rule rewrites the site's OAuth callback to this page with the
 * original query preserved. Reconstruct and hand it to the background. */

(() => {
  const restored = location.hash.slice(1) + location.search;
  history.replaceState(null, '', location.pathname);
  chrome.runtime.sendMessage({type: 'callback', url: restored});
})();
