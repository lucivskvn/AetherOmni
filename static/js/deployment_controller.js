/**
 * deployment_controller.js — log-panel auto-follow and deploy-submit spinner
 * for the deployment controller console.
 */

function scrollLogPanelsToLatest(root) {
    const logPanels = root.querySelectorAll('[data-log-panel]');
    logPanels.forEach((panel) => {
        panel.scrollTop = panel.scrollHeight;
    });
}

function markDeployButtonBusy(btn) {
    btn.innerHTML = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" class="spinner" style="margin-right: 8px;"><line x1="12" y1="2" x2="12" y2="6"/><line x1="12" y1="18" x2="12" y2="22"/><line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/><line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/><line x1="2" y1="12" x2="6" y2="12"/><line x1="18" y1="12" x2="22" y2="12"/><line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/><line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/></svg> Provisioning Cluster Revision...`;
    btn.disabled = true;
    btn.setAttribute('aria-disabled', 'true');
    btn.style.pointerEvents = 'none';
    btn.style.opacity = '0.85';
}

function bindDeployFormSpinner(root) {
    const deployForm = root.querySelector('.deploy-grid form');
    if (!deployForm) return;
    deployForm.addEventListener('submit', () => {
        const btn = deployForm.querySelector('button[type="submit"]');
        if (!btn) return;
        markDeployButtonBusy(btn);
    });
}

document.addEventListener('DOMContentLoaded', () => {
    scrollLogPanelsToLatest(document);
    bindDeployFormSpinner(document);
});

if (typeof module !== 'undefined' && module.exports) {
    module.exports = { scrollLogPanelsToLatest, markDeployButtonBusy, bindDeployFormSpinner };
}
