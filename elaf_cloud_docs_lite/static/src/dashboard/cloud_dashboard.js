odoo.define("elaf_cloud_docs_lite.dashboard", function (require) {
"use strict";

// Odoo 14: legacy module (no ES modules); the OWL 1 component is the 15.0 code, mounted by a legacy
// client action (compat.makeClientAction) and given Odoo 15's services by compat.useService.
const core = require("web.core");
const { makeClientAction, sprintf, useService } = require("elaf_cloud_docs_lite.compat");

const _t = core._t;
const { Component } = owl;
const { onWillStart, useState } = owl.hooks;

/** Western digits whatever the user language (spec §7). */
function formatInt(value) {
    return Math.round(Number(value) || 0).toLocaleString("en-US");
}

function formatBytes(value) {
    let n = Number(value) || 0;
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) {
        n /= 1024;
        i++;
    }
    return `${n.toLocaleString("en-US", { maximumFractionDigits: i ? 1 : 0 })} ${units[i]}`;
}

/**
 * Whole sentences with their numbers (one translatable string each): the word order and the noun
 * form after a number can be adapted in every language.
 */
const labels = {
    accountsHint(k) {
        const parts = [sprintf(_t("%(count)s connected"), { count: formatInt(k.accounts_connected) })];
        if (k.accounts_error) {
            parts.push(sprintf(_t("%(count)s in error"), { count: formatInt(k.accounts_error) }));
        }
        if (k.accounts_demo) {
            parts.push(sprintf(_t("%(count)s demo"), { count: formatInt(k.accounts_demo) }));
        }
        return parts.join(" · ");
    },
    inTotal: (count) => sprintf(_t("%(count)s in total"), { count: formatInt(count) }),
    pending: (count) => sprintf(_t("%(count)s pending"), { count: formatInt(count) }),
    queueHint(k) {
        const parts = [sprintf(_t("%(count)s failed"), { count: formatInt(k.failed) })];
        if (k.needs_pro) {
            parts.push(sprintf(_t("%(count)s waiting for Pro"), { count: formatInt(k.needs_pro) }));
        }
        return parts.join(" · ");
    },
    cloudOnly: (count) => sprintf(_t("%(count)s cloud-only files"), { count: formatInt(count) }),
    filesOf: (u) => sprintf(_t("%(used)s of %(limit)s files"), { used: formatInt(u.files_used), limit: formatInt(u.files_limit) }),
    rulesOf: (u) => sprintf(_t("%(used)s of %(limit)s folder rules"), { used: formatInt(u.rules_used), limit: formatInt(u.rules_limit) }),
    accountsOf: (u) => sprintf(_t("%(used)s of %(limit)s cloud accounts"), { used: formatInt(u.accounts_used), limit: formatInt(u.accounts_limit) }),
    filesLeft: (count) => sprintf(_t("%(count)s files left"), { count: formatInt(count) }),
    waitingForPro: (count) => sprintf(_t("%(count)s files waiting for Pro"), { count: formatInt(count) }),
};

class ElafCloudDashboard extends Component {
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = useState({ loading: true, error: null, data: null, busy: false });
        this.loadSeq = 0;
        this.formatInt = formatInt;
        this.formatBytes = formatBytes;
        this.labels = labels;
        onWillStart(() => this.load());
    }

    async load() {
        // Only the latest request may update the page: an older, slower answer never wins.
        const seq = ++this.loadSeq;
        this.state.loading = true;
        this.state.error = null;
        try {
            const data = await this.orm.call("elaf.cloud.dashboard", "get_dashboard_data", []);
            if (seq === this.loadSeq) {
                this.state.data = data;
            }
        } catch (e) {
            if (seq === this.loadSeq) {
                this.state.error = (e && e.data && e.data.message) || (e && e.message) || String(e);
            }
        } finally {
            if (seq === this.loadSeq) {
                this.state.loading = false;
            }
        }
    }

    open(key) {
        const act = this.state.data && this.state.data.actions[key];
        if (act) {
            this.action.doAction(act);
        }
    }

    // OWL 1 passes the event as the last argument of a template handler call.
    onKpiKey(key, ev) {
        if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            this.open(key);
        }
    }

    openRecord(model, id) {
        this.action.doAction({ type: "ir.actions.act_window", res_model: model, res_id: id, views: [[false, "form"]] });
    }

    openAccounts() {
        this.action.doAction("elaf_cloud_docs_lite.action_cloud_account");
    }

    openRules() {
        this.action.doAction("elaf_cloud_docs_lite.action_cloud_rule");
    }

    openComparison() {
        this.action.doAction("elaf_cloud_docs_lite.action_cloud_comparison");
    }

    async retry(jobId) {
        if (this.state.busy) {
            return;
        }
        this.state.busy = true;
        try {
            await this.orm.call("elaf.cloud.dashboard", "retry_job", [jobId]);
            this.notification.add(_t("The job is queued again."), { type: "success" });
            await this.load();
        } finally {
            this.state.busy = false;
        }
    }

    async runNow() {
        if (this.state.busy) {
            return;
        }
        this.state.busy = true;
        try {
            await this.orm.call("elaf.cloud.dashboard", "run_now", []);
            this.notification.add(_t("The sync queue will run in a moment."), { type: "info" });
        } finally {
            this.state.busy = false;
        }
    }

    accountTone(state) {
        return { connected: "ok", error: "bad", demo: "", draft: "warn" }[state] || "";
    }

    quotaPct(account) {
        if (!account.quota_total) {
            return 0;
        }
        return Math.min(100, Math.round((account.quota_used * 100) / account.quota_total));
    }

    get milestoneText() {
        const d = this.state.data;
        if (!d || !d.milestone) {
            return "";
        }
        const u = d.usage;
        if (d.milestone === "exhausted") {
            return sprintf(_t("The Lite allowance of %(limit)s files is used. Files already synced stay available; new files wait in the queue as “Needs Pro” (%(waiting)s now)."), { limit: formatInt(u.files_limit), waiting: formatInt(u.needs_pro) });
        }
        if (d.milestone === "warn") {
            return sprintf(_t("%(used)s of %(limit)s files of the Lite allowance are used."), { used: formatInt(u.files_used), limit: formatInt(u.files_limit) });
        }
        return sprintf(_t("Your first files are in the cloud. The Lite edition syncs up to %(limit)s files in total."), { limit: formatInt(u.files_limit) });
    }
}

ElafCloudDashboard.template = "elaf_cloud_docs_lite.Dashboard";

core.action_registry.add("elaf_cloud_docs_lite.dashboard", makeClientAction(ElafCloudDashboard));

return { ElafCloudDashboard, formatBytes, formatInt, labels };
});
