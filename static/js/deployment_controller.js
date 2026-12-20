/**
 * deployment_controller.js — log-panel auto-follow for the deployment
 * controller console. The scaling form's submit spinner is owned by the
 * shared spinner system in main.js (the form is in its selector list),
 * which also carries the bfcache restore this module's duplicate lacked.
 */

function scrollLogPanelsToLatest(root) {
    const logPanels = root.querySelectorAll('[data-log-panel]');
    logPanels.forEach((panel) => {
        panel.scrollTop = panel.scrollHeight;
    });
}

document.addEventListener('DOMContentLoaded', () => {
    scrollLogPanelsToLatest(document);
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { scrollLogPanelsToLatest };
}
