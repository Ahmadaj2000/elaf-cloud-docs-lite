import { Component, onWillStart, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { formatBytes, formatInt, labels } from "../dashboard/cloud_dashboard";

export class ElafCloudComparison extends Component {
    static template = "elaf_cloud_docs_lite.Comparison";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = proxy({ loading: true, error: null, data: null });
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

registry.category("actions").add("elaf_cloud_docs_lite.comparison", ElafCloudComparison);
