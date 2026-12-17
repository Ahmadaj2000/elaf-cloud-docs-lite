odoo.define("elaf_cloud_docs_lite.compat", function (require) {
    "use strict";

    /**
     * Odoo 14 compatibility layer (same approach as Dashboard Studio 14 and Access Studio 14).
     *
     * Odoo 14 runs the legacy web client: no ES modules, no service-based action registry, no
     * `useService`, no dialog service. The OWL 1 components of the 15.0 code are kept and mounted
     * by a legacy client action (`AbstractAction` + `ComponentWrapper`). This module gives them the
     * part of Odoo 15's API they use, with the same shapes:
     *
     *  - `useService(name)`: `orm`, `action`, `notification`. The client action (or the record
     *    panel) builds the services and passes them to the root component in its props; the root
     *    component shares them with its children through its sub-environment.
     *  - `orm.call` rejects like Odoo 15 (`{message, data: {message}}`) and marks the legacy RPC
     *    error handled; an error no component catches is shown as a danger notification.
     *  - `ElafDialog`: Odoo 15's `Dialog` contract (`bodyTemplate`, `footerTemplate`, `size`,
     *    `contentClass`, `title`, `close`) rendered in Odoo 14's OWL dialog (`web.OwlDialog`).
     *  - `openDialog(Class, props)`: mounts a dialog outside any view (15: the dialog service).
     *  - `sprintf` (15: `@web/core/utils/strings`), `formatUtcDateTime` (15: luxon).
     */
    const AbstractAction = require("web.AbstractAction");
    const core = require("web.core");
    const OwlDialog = require("web.OwlDialog");
    const session = require("web.session");
    const { ComponentWrapper } = require("web.OwlCompatibility");

    const { Component, QWeb } = owl;
    const { useSubEnv } = owl.hooks;

    const sprintf = _.str.sprintf;

    /** An Odoo 15 RPCError-like object from a legacy RPC rejection ({message, event}). */
    function rpcError(reason) {
        if (reason && reason.event && reason.event.preventDefault) {
            // handled here: no legacy crash dialog (an uncaught error is notified below)
            reason.event.preventDefault();
        }
        const err = reason && reason.message && typeof reason.message === "object" ? reason.message : reason;
        const data = (err && err.data) || {};
        const message = data.message || (err && typeof err.message === "string" && err.message) || String(err);
        return { elafCloudRpcError: true, message, data: Object.assign({ message }, data) };
    }

    /** View type of the legacy view registry: actions built by the server may say 'tree'. */
    function legacyAction(action) {
        if (action && typeof action === "object" && Array.isArray(action.views)) {
            return Object.assign({}, action, {
                views: action.views.map(([id, type]) => [id, type === "tree" ? "list" : type]),
            });
        }
        return action;
    }

    /**
     * Services with Odoo 15's shapes. `rpc(params)` and `notify(params)` are the legacy functions
     * (a widget's `_rpc` / `displayNotification`, or the environment's services); `doAction` is
     * given by client actions only.
     */
    function makeServices({ rpc, notify, doAction }) {
        return {
            orm: {
                call(model, method, args, kwargs) {
                    return rpc({ model, method, args: args || [], kwargs: kwargs || {} })
                        .then((result) => result, (reason) => Promise.reject(rpcError(reason)));
                },
            },
            action: {
                doAction(action, options) {
                    const opts = {};
                    if (options && options.onClose) {
                        opts.on_close = options.onClose;
                    }
                    return doAction(legacyAction(action), opts);
                },
            },
            notification: {
                add(message, options) {
                    const o = options || {};
                    return notify({ message, title: o.title, type: o.type || "warning", sticky: !!o.sticky });
                },
            },
        };
    }

    /** Services outside a client action (record panel), from the legacy environment. */
    function makeEnvServices() {
        const env = Component.env;
        return makeServices({
            rpc: (params) => env.services.rpc(params),
            notify: (params) => env.services.notification.notify(params),
            doAction: () => Promise.resolve(),
        });
    }

    // An RPC error no component catches: Odoo 15 shows it in an error dialog; here a notification
    // (the legacy crash manager only reports Error instances).
    window.addEventListener("unhandledrejection", (ev) => {
        if (ev.reason && ev.reason.elafCloudRpcError) {
            ev.preventDefault();
            Component.env.services.notification.notify({ message: ev.reason.message, type: "danger" });
        }
    });

    /**
     * Odoo 15's useService. The root component receives the services in its props and shares
     * them with its children through its sub-environment.
     */
    function useService(name) {
        const component = Component.current;
        if (!component.env.elafCloudServices) {
            const services = component.props.services;
            if (!services) {
                throw new Error("Cloud Documents: no services for " + component.constructor.name);
            }
            useSubEnv({ elafCloudServices: services });
        }
        return component.env.elafCloudServices[name];
    }

    /** Legacy client action mounting an OWL 1 component (15: registry.category("actions")). */
    function makeClientAction(OwlComponent) {
        return AbstractAction.extend({
            hasControlPanel: false,

            init(parent, action) {
                this._super(...arguments);
                this.action = action;
            },

            async start() {
                await this._super(...arguments);
                this.services = makeServices({
                    rpc: (params) => this._rpc(params),
                    notify: (params) => this.displayNotification(params),
                    doAction: (action, options) => this.do_action(action, options),
                });
                this.component = new ComponentWrapper(this, OwlComponent, {
                    action: this.action,
                    services: this.services,
                });
                await this.component.mount(this.el);
            },

            on_attach_callback() {
                this._super(...arguments);
                if (this.component) {
                    this.component.on_attach_callback();
                }
            },

            on_detach_callback() {
                if (this.component) {
                    this.component.on_detach_callback();
                }
                this._super(...arguments);
            },

            destroy() {
                if (this.component) {
                    this.component.destroy();
                    this.component = null;
                }
                this._super(...arguments);
            },
        });
    }

    // ------------------------------------------------------------------ dialogs
    if (!QWeb.components.ElafCloudOwlDialog) {
        QWeb.registerComponent("ElafCloudOwlDialog", OwlDialog);
    }

    const OWL_SIZES = { "modal-xl": "extra-large", "modal-lg": "large", "modal-md": "medium", "modal-sm": "small" };

    /** Odoo 15's Dialog contract (bodyTemplate, footerTemplate, size, contentClass, title, close). */
    class ElafDialog extends Component {
        setup() {
            this.close = this.close.bind(this);
            this.contentClass = this.constructor.contentClass;
            this.size = this.constructor.size;
            this.title = this.constructor.title;
        }

        get owlSize() {
            return OWL_SIZES[this.size] || "large";
        }

        get owlContentClass() {
            return this.contentClass || "";
        }

        close() {
            this.props.close();
        }
    }
    ElafDialog.template = "elaf_cloud_docs_lite.Dialog";
    ElafDialog.bodyTemplate = "elaf_cloud_docs_lite.DialogBodyEmpty";
    ElafDialog.footerTemplate = "elaf_cloud_docs_lite.DialogFooterDefault";
    ElafDialog.contentClass = null;
    ElafDialog.size = "modal-lg";
    ElafDialog.title = "Odoo";

    /**
     * Mounts a dialog outside any view (15: `dialog.add(Class, props)`): the dialog gets `close`
     * and, unless given, the environment's services. Returns the close function.
     */
    function openDialog(DialogClass, props) {
        const target = document.createElement("div");
        target.className = "o_elaf_cloud_dialog_root";
        document.body.appendChild(target);
        let dialog = null;
        const close = () => {
            if (dialog) {
                dialog.destroy();
                dialog = null;
            }
            target.remove();
        };
        dialog = new DialogClass(null, Object.assign({ services: makeEnvServices() }, props, { close }));
        dialog.mount(target).catch((error) => {
            close();
            throw error;
        });
        return close;
    }

    /** Server UTC datetime -> the user's time zone (as Odoo 14's own fields), Western digits. */
    function formatUtcDateTime(value) {
        if (!value) {
            return "";
        }
        const date = moment.utc(value, "YYYY-MM-DD HH:mm:ss");
        date.add(session.getTZOffset(date.toDate()), "minutes");
        return date.locale("en").format("YYYY-MM-DD HH:mm");
    }

    /** Odoo 15's `user.hasGroup`. */
    function userHasGroup(group) {
        return session.user_has_group(group);
    }

    return {
        ElafDialog,
        _t: core._t,
        formatUtcDateTime,
        makeClientAction,
        openDialog,
        sprintf,
        useService,
        userHasGroup,
    };
});
