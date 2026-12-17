/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { Dialog } from "@web/core/dialog/dialog";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { formatBytes } from "../dashboard/cloud_dashboard";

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

export class ElafCloudPanelDialog extends Component {
    static template = "elaf_cloud_docs_lite.PanelDialog";
    static components = { Dialog };
    static props = { resModel: String, resId: Number, close: Function };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.state = useState({ loading: true, error: null, data: null, busy: false });
        this.formatBytes = formatBytes;
        this.dialogTitle = _t("Cloud folder");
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
        // Odoo 16/17 set the Arabic numbering system globally for luxon: force Latin digits.
        return deserializeDateTime(value).reconfigure({ locale: "en", numberingSystem: "latn" }).toFormat("yyyy-MM-dd HH:mm");
    }

    tone(state) {
        return { synced: "ok", cloud_only: "ok", error: "bad", needs_pro: "warn", pending: "warn", not_synced: "" }[state] || "";
    }

    async syncNow() {
        if (this.state.busy) {
            return;
        }
        this.state.busy = true;
        try {
            await this.orm.call("elaf.cloud.dashboard", "sync_record", [this.props.resModel, this.props.resId]);
            this.notification.add(_t("The files of this record are queued and will be sent in a moment."), { type: "success" });
            await this.load();
        } finally {
            this.state.busy = false;
        }
    }
}

export class ElafCloudPanelItem extends Component {
    static template = "elaf_cloud_docs_lite.PanelItem";
    static components = { DropdownItem };
    static props = { resModel: String, resId: Number };

    setup() {
        this.dialog = useService("dialog");
    }

    open() {
        this.dialog.add(ElafCloudPanelDialog, { resModel: this.props.resModel, resId: this.props.resId });
    }
}

// Odoo 16: the form view's "Action" menu takes its extra items from the "action_menus" registry
// (17+: the gear menu, "cogMenu"). Shown in form views only, for a saved record of a model that has
// an active folder rule, to Cloud Documents users.
registry.category("action_menus").add("elaf-cloud-panel", {
    Component: ElafCloudPanelItem,
    getProps: async (props, env) => {
        if (!env.config || env.config.viewType !== "form") {
            return false;
        }
        const ids = props.getActiveIds ? props.getActiveIds() : [];
        if (ids.length !== 1 || !ids[0]) {
            return false;
        }
        if (!(await env.services.user.hasGroup("elaf_cloud_docs_lite.group_cloud_user"))) {
            return false;
        }
        if (!(await hasCloudRule(env.services.orm, props.resModel))) {
            return false;
        }
        return { resModel: props.resModel, resId: ids[0] };
    },
});
