odoo.define("elaf_cloud_docs_lite.comparison", function (require) {
"use strict";

// Odoo 14: legacy module; the OWL 1 component is the 15.0 code (see cloud_dashboard.js).
const core = require("web.core");
const { makeClientAction, useService } = require("elaf_cloud_docs_lite.compat");
const { formatBytes, formatInt, labels } = require("elaf_cloud_docs_lite.dashboard");

const { Component } = owl;
const { onWillStart, useState } = owl.hooks;

class ElafCloudComparison extends Component {
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({ loading: true, error: null, data: null });
        this.formatInt = formatInt;
        this.formatBytes = formatBytes;
        this.labels = labels;
        this.loadSeq = 0;
        onWillStart(() => this.load());
    }

    async load() {
        const seq = ++this.loadSeq;
        this.state.loading = true;
        this.state.error = null;
        try {
            const data = await this.orm.call("elaf.cloud.dashboard", "get_edition_comparison", []);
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

    isBool(value) {
        return value === true || value === false;
    }

    openDashboard() {
        this.action.doAction("elaf_cloud_docs_lite.action_cloud_dashboard");
    }
}

ElafCloudComparison.template = "elaf_cloud_docs_lite.Comparison";

core.action_registry.add("elaf_cloud_docs_lite.comparison", makeClientAction(ElafCloudComparison));

return { ElafCloudComparison };
});
