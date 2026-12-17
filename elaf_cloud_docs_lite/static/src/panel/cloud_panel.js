odoo.define("elaf_cloud_docs_lite.panel", function (require) {
"use strict";

// Odoo 14: legacy module. The dialog is the 15.0 component on compat.ElafDialog (Odoo 14's OWL
// dialog); the entry is an item of the form's "Action" menu (legacy ``ActionMenus.registry``, as on 15).
const ActionMenus = require("web.ActionMenus");
const { ElafDialog, formatUtcDateTime, openDialog, useService, userHasGroup } = require("elaf_cloud_docs_lite.compat");
const { formatBytes } = require("elaf_cloud_docs_lite.dashboard");

const { Component } = owl;
const { onWillStart, useState } = owl.hooks;

// Is there an active folder rule for this model? Cached one minute per model (a rule created or
// removed in the same browser tab shows up without a reload).
const RULE_CACHE_MS = 60000;
const ruleCache = new Map();

function hasCloudRule(rpc, resModel) {
    const cached = ruleCache.get(resModel);
    if (!cached || Date.now() - cached.at > RULE_CACHE_MS) {
        const promise = rpc({ model: "elaf.cloud.dashboard", method: "has_cloud_rule", args: [resModel] }).then(
            (result) => result,
            (reason) => {
                if (reason && reason.event && reason.event.preventDefault) {
                    reason.event.preventDefault();
                }
                return false;
            }
        );
        ruleCache.set(resModel, { promise, at: Date.now() });
        return promise;
    }
    return cached.promise;
}

/**
 * Same contract as Odoo 15's ``Dialog`` subclass (``bodyTemplate``, ``footerTemplate``), on
 * compat.ElafDialog. Props: resModel, resId, close, services.
 */
class ElafCloudPanelDialog extends ElafDialog {
    setup() {
        super.setup();
        this.title = this.env._t("Cloud folder");
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.state = useState({ loading: true, error: null, data: null, busy: false });
        this.formatBytes = formatBytes;
        this.loadSeq = 0;
        onWillStart(() => this.load());
    }

    async load() {
        const seq = ++this.loadSeq;
        this.state.loading = true;
        this.state.error = null;
        try {
            const data = await this.orm.call("elaf.cloud.dashboard", "get_record_panel", [this.props.resModel, this.props.resId]);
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

    /** Server UTC datetime -> the user's time zone, Western digits. */
    localDate(value) {
        return formatUtcDateTime(value);
    }

    tone(state) {
        return { synced: "ok", cloud_only: "ok", error: "bad", needs_pro: "warn", pending: "warn", not_synced: "" }[state] || "";
    }

    badgeClass(state) {
        return { ok: "badge-success", bad: "badge-danger", warn: "badge-warning" }[this.tone(state)] || "badge-light";
    }

    async syncNow() {
        if (this.state.busy) {
            return;
        }
        this.state.busy = true;
        try {
            await this.orm.call("elaf.cloud.dashboard", "sync_record", [this.props.resModel, this.props.resId]);
            this.notification.add(this.env._t("The files of this record are queued and will be sent in a moment."), { type: "success" });
            await this.load();
        } finally {
            this.state.busy = false;
        }
    }
}
ElafCloudPanelDialog.bodyTemplate = "elaf_cloud_docs_lite.PanelDialogBody";
ElafCloudPanelDialog.footerTemplate = "elaf_cloud_docs_lite.PanelDialogFooter";
ElafCloudPanelDialog.size = "modal-lg";
ElafCloudPanelDialog.contentClass = "o_elaf_cloud_panel_dialog";

class ElafCloudPanelItem extends Component {
    open() {
        // Close the Action dropdown (legacy DropdownMenu listens to "item-selected"; ActionMenus
        // ignores an item without callback, action or url).
        this.trigger("item-selected", { item: {} });
        openDialog(ElafCloudPanelDialog, { resModel: this.props.resModel, resId: this.props.resId });
    }
}
ElafCloudPanelItem.template = "elaf_cloud_docs_lite.PanelItem";

// Shown in form views only, for a saved record of a model that has an active folder rule, to
// Cloud Documents users (16: ``action_menus`` registry; 17+: the gear menu). Odoo 14 hands the
// getter the RPC function bound to the ActionMenus component.
ActionMenus.registry.add("elaf-cloud-panel", {
    Component: ElafCloudPanelItem,
    getProps: async (props, env, rpc) => {
        if (!env.view || env.view.type !== "form") {
            return false;
        }
        const ids = props.activeIds || [];
        if (ids.length !== 1 || typeof ids[0] !== "number" || !ids[0]) {
            return false;
        }
        const resModel = env.view.model || (env.action && env.action.res_model);
        if (!resModel) {
            return false;
        }
        if (!(await userHasGroup("elaf_cloud_docs_lite.group_cloud_user"))) {
            return false;
        }
        if (!(await hasCloudRule(rpc || env.services.rpc, resModel))) {
            return false;
        }
        return { resModel, resId: ids[0] };
    },
});

return { ElafCloudPanelDialog, ElafCloudPanelItem };
});
