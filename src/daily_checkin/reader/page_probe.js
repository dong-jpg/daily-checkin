() => {
  const positive = value => /^[1-9][0-9]*$/.test(value || "") &&
    Number.isSafeInteger(Number(value));
  const rows = [];
  for (const wrapper of document.querySelectorAll(".post-stream > .topic-post[data-post-number]")) {
    const article = wrapper.querySelector(":scope > article.onscreen-post[data-post-id][data-topic-id]");
    if (!article || !positive(wrapper.dataset.postNumber) ||
        !positive(article.dataset.topicId) || !positive(article.dataset.postId)) continue;
    const rect = article.getBoundingClientRect();
    const style = getComputedStyle(article);
    if (rect.width <= 0 || rect.height <= 0 || style.visibility !== "visible" ||
        style.display === "none") continue;
    const markers = [...article.querySelectorAll(".topic-meta-data .post-infos .read-state")]
      .filter(node => node.closest("article") === article &&
        !node.closest(".cooked, .embedded-posts, .reply"));
    rows.push({topic: Number(article.dataset.topicId), id: Number(article.dataset.postId),
      number: Number(wrapper.dataset.postNumber), supported: markers.length === 1,
      read: markers.length === 1 && markers[0].classList.contains("read"),
      visible: rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth});
  }
  const topics = new Set(rows.map(row => row.topic));
  const unique = new Set(rows.map(row => row.id)).size === rows.length &&
    new Set(rows.map(row => row.number)).size === rows.length;
  const topic = topics.size === 1 && unique ? rows[0].topic : null;
  const visible = topic === null ? [] : rows.filter(row => row.visible);
  let identity = null;
  const preload = document.querySelector('script#data-preloaded[type="application/json"]');
  if (preload && preload.textContent.length <= 2097152) {
    try {
      const outer = JSON.parse(preload.textContent);
      if (typeof outer.currentUser === "string" && outer.currentUser.length <= 65536)
        identity = {current_user: JSON.parse(outer.currentUser)};
    } catch (_) { /* Unsupported boot data remains unknown. */ }
  }
  return {
    topic_id: topic,
    visible_posts: visible.map(row => row.number),
    unread_posts: visible.filter(row => row.supported && !row.read).map(row => row.number),
    visible_ids: visible.map(row => row.id),
    marker_supported: visible.length > 0 && visible.every(row => row.supported),
    at_bottom: scrollY + innerHeight >= document.documentElement.scrollHeight - 3,
    visibility: document.visibilityState === "visible" ? "visible" : "hidden",
    identity
  };
}
