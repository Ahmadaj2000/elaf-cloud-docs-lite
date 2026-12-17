/** @odoo-module **/

import ActionMenus from "web.ActionMenus";
import { Dialog } from "@web/core/dialog/dialog";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatBytes } from "../dashboard/cloud_dashboard";

// Odoo 15: OWL 1 (global ``owl``; hooks under ``owl.hooks``).
const { Component } = owl;
const { onWillStart, useState } = owl.hooks;

// Is there an active folder rule for this model? Cached one minute per model (a rule created or
// removed in the same browser tab shows up without a reload).
const RULE_CACHE_MS = 60000;
const ruleCache = new Map();

async function hasCloudRule(orm, resModel) {
    const cached = ruleCache.get(resModel);
    if (!cached || Date.now() - cached.at > RULE_CACHE_MS) {
        const promise = orm.call("elaf.cloud.dashboard", "has_cloud_rule", [resModel]).catch(() => false);
        ruleCache.set(resModel, { promise, at: Date.now() });
        return promise;
    }
    return cached.promise;
}

/**
 * Odoo 15: the dialog service only opens subclasses of ``Dialog``, whose template renders
 * ``bodyTemplate`` and ``footerTemplate`` (16+: a ``Dialog`` component with slots).
 * Props: resModel, resId, close.
 */
export class ElafCloudPanelDialog extends Dialog {
    static bodyTemplate = "elaf_cloud_docs_lite.PanelDialogBody";
    static footerTemplate = "elaf_cloud_docs_lite.PanelDialogFooter";
    static size = "modal-lg";
    static contentClass = "o_elaf_cloud_panel_dialog";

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
        if (!value) {
            return "";
        }
        // Odoo 15-17 set the Arabic numbering system globally for luxon: force Latin digits.
        return deserializeDateTime(value).reconfigure({ locale: "en", numberingSystem: "latn" }).toFormat("yyyy-MM-dd HH:mm");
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

// Odoo 15: the form view (legacy) renders its "Action" menu with the legacy ``ActionMenus``
// component, whose extra items come from ``ActionMenus.registry`` and live in the legacy
// environment. This small service hands them the services of the web client (orm, dialog, user).
let panelServices = null;

registry.category("services").add("elaf_cloud_panel", {
    dependencies: ["orm", "dialog", "user"],
    start(env, { orm, dialog, user }) {
        panelServices = { orm, dialog, user };
        return panelServices;
    },
});

export class ElafCloudPanelItem extends Component {
    static template = "elaf_cloud_docs_lite.PanelItem";

    open() {
        // Close the Action dropdown (legacy DropdownMenu listens to "item-selected"; ActionMenus
        // ignores an item without callback, action or url).
        this.trigger("item-selected", { item: {} });
        panelServices.dialog.add(ElafCloudPanelDialog, { resModel: this.props.resModel, resId: this.props.resId });
    }
}

// Shown in form views only, for a saved record of a model that has an active folder rule, to
// Cloud Documents users (16: ``action_menus`` registry; 17+: the gear menu).
ActionMenus.registry.add("elaf-cloud-panel", {
    Component: ElafCloudPanelItem,
    getProps: async (props, env) => {
        if (!panelServices || !env.view || env.view.type !== "form") {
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
        if (!(await panelServices.user.hasGroup("elaf_cloud_docs_lite.group_cloud_user"))) {
            return false;
        }
        if (!(await hasCloudRule(panelServices.orm, resModel))) {
            return false;
        }
        return { resModel, resId: ids[0] };
    },
});
