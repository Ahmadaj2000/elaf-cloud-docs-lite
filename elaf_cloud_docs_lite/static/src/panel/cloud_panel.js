/** @odoo-module **/

import { Component, onWillStart, useState, useSubEnv } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { Dialog } from "@web/core/dialog/dialog";
import { deserializeDateTime } from "@web/core/l10n/dates";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { registry } from "@web/core/registry";
import { patch } from "@web/core/utils/patch";
import { useService } from "@web/core/utils/hooks";
import { FormController } from "@web/views/form/form_controller";
import { formatBytes } from "../dashboard/cloud_dashboard";

// Odoo 17: the items of the form view's gear menu do not get the form model in their environment
// (19.0: env.model). The form controller hands its root record to its children.
patch(FormController.prototype, {
    setup() {
        super.setup(...arguments);
        const controller = this;
        useSubEnv({ elafCloudRoot: () => controller.model && controller.model.root });
    },
});

function formRoot(env) {
    return env.elafCloudRoot ? env.elafCloudRoot() : null;
}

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
        // Odoo 17 sets the Arabic numbering system globally for luxon: force Latin digits.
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
    static props = {};

    setup() {
        this.dialog = useService("dialog");
    }

    open() {
        const root = formRoot(this.env);
        this.dialog.add(ElafCloudPanelDialog, { resModel: root.resModel, resId: root.resId });
    }
}

registry.category("cogMenu").add(
    "elaf-cloud-panel",
    {
        Component: ElafCloudPanelItem,
        groupNumber: 20,
        isDisplayed: async (env) => {
            const root = formRoot(env);
            if (!root || !root.resId) {
                return false;
            }
            if (!(await env.services.user.hasGroup("elaf_cloud_docs_lite.group_cloud_user"))) {
                return false;
            }
            return hasCloudRule(env.services.orm, root.resModel);
        },
    },
    { sequence: 60 }
);
