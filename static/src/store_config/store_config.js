/** @odoo-module **/
import { Component, onMounted, onWillStart, onWillUnmount, useRef, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { ConfirmationDialog } from "@web/core/confirmation_dialog/confirmation_dialog";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

const PAGES = {
    preview: "/grg_config/static/src/store_config/pos-app.html",
    designer: "/grg_config/static/src/store_config/pos-designer.html",
};
const MODEL = "stock.warehouse";

function clone(o) {
    return JSON.parse(JSON.stringify(o ?? {}));
}
function canonical(o) {
    // key order independent comparison
    const sort = (v) =>
        Array.isArray(v) ? v.map(sort)
        : v && typeof v === "object" ? Object.keys(v).sort().reduce((a, k) => ((a[k] = sort(v[k])), a), {})
        : v;
    return JSON.stringify(sort(o ?? {}));
}
function summarize(cfg) {
    const stores = Array.isArray(cfg?.stores) ? cfg.stores
        : Array.isArray(cfg?.categories) ? [{ categories: cfg.categories }] : [];
    let categories = 0, products = 0, variants = 0;
    for (const s of stores) {
        for (const c of s?.categories || []) {
            categories++;
            for (const p of c?.products || []) {
                products++;
                variants += (p?.variants || []).length;
            }
        }
    }
    return { stores: stores.length, categories, products, variants };
}

export class GrgStoreConfig extends Component {
    static template = "grg_config.StoreConfig";
    static props = { ...standardFieldProps };

    setup() {
        this.orm = useService("orm");
        this.notification = useService("notification");
        this.dialog = useService("dialog");
        this.frame = useRef("frame");
        this.fileInput = useRef("file");
        this.state = useState({
            loading: true, info: null, tab: "preview", frameKey: 1, full: false,
            working: {}, baseVersion: null, baseHash: canonical({}), dirty: false,
            jsonText: "{}", jsonError: null, note: "", busy: false,
            apply: null, // {version, warnings, acks, loading, error}
        });
        this.onMessage = this.onMessage.bind(this);
        onWillStart(() => this.load(true));
        onMounted(() => window.addEventListener("message", this.onMessage));
        onWillUnmount(() => window.removeEventListener("message", this.onMessage));
    }

    // ------------------------------------------------------------ data
    get whId() {
        return this.props.record.resId;
    }
    get summary() {
        return summarize(this.state.working);
    }
    get frameSrc() {
        return `${PAGES[this.state.tab]}?k=${this.state.frameKey}`;
    }
    async load(pickLatest = false) {
        if (!this.whId) {
            this.state.loading = false;
            return;
        }
        this.state.loading = true;
        try {
            const info = await this.orm.call(MODEL, "grg_store_config_info", [[this.whId]], { with_config: true, versions_limit: 50 });
            this.state.info = info;
            if (pickLatest) {
                const latest = info.versions[0];
                if (latest) {
                    await this.openVersion(latest.version, true);
                } else {
                    this.setWorking(info.config || {}, null, false);
                }
            }
        } finally {
            this.state.loading = false;
        }
    }
    setWorking(cfg, version, dirty) {
        this.state.working = clone(cfg);
        this.state.baseVersion = version;
        if (!dirty) {
            this.state.baseHash = canonical(cfg);
        }
        this.state.dirty = dirty;
        this.state.jsonText = JSON.stringify(cfg ?? {}, null, 2);
        this.state.jsonError = null;
        this.state.frameKey++;
    }
    markChanged(cfg) {
        this.state.working = clone(cfg);
        this.state.dirty = canonical(cfg) !== this.state.baseHash;
    }
    async openVersion(version, silent = false) {
        const go = async () => {
            const res = await this.orm.call(MODEL, "grg_store_config_get_version", [[this.whId]], { version });
            this.setWorking(res.config || {}, res.version, false);
            if (!silent) {
                this.notification.add(_t("Version %s loaded. Edit it and save a new version, or apply it.", version), { type: "info" });
            }
        };
        if (this.state.dirty && !silent) {
            this.dialog.add(ConfirmationDialog, {
                title: _t("Discard unsaved changes?"),
                body: _t("Your changes are not saved as a version yet. Open version %s anyway?", version),
                confirmLabel: _t("Discard and open"),
                confirm: go,
                cancel: () => {},
            });
        } else {
            await go();
        }
    }

    // ------------------------------------------------------------ iframe bridge
    onMessage(ev) {
        const fr = this.frame.el;
        if (!fr || ev.source !== fr.contentWindow || ev.origin !== window.location.origin) {
            return;
        }
        const d = ev.data || {};
        if (d.type === "grg-ready") {
            const wh = this.state.info || {};
            const seed = {
                version: 2, currency: "₹", types: [],
                stores: [{ id: `s_${this.whId}`, name: wh.warehouse_name || _t("Main store"), categories: [] }],
            };
            fr.contentWindow.postMessage({ type: "grg-config", config: clone(this.state.working), seed }, window.location.origin);
        } else if (d.type === "grg-save" && this.state.tab === "designer") {
            this.markChanged(d.config || {});
            this.state.jsonText = JSON.stringify(this.state.working, null, 2);
        }
    }
    setTab(tab) {
        if (this.state.tab === "json" && this.state.jsonError && tab !== "json") {
            this.notification.add(_t("Fix the JSON error first (or reset the JSON)."), { type: "warning" });
            return;
        }
        this.state.tab = tab;
        this.state.frameKey++;
    }
    reloadFrame() {
        this.state.frameKey++;
    }
    toggleFull() {
        this.state.full = !this.state.full;
    }

    // ------------------------------------------------------------ JSON tab / import / export
    onJsonInput(ev) {
        const text = ev.target.value;
        this.state.jsonText = text;
        if (!text.trim()) {
            this.state.jsonError = null;
            this.markChanged({});
            return;
        }
        try {
            const obj = JSON.parse(text);
            if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
                throw new Error(_t("The configuration must be a JSON object { … }"));
            }
            this.state.jsonError = null;
            this.markChanged(obj);
        } catch (e) {
            this.state.jsonError = e.message;
        }
    }
    formatJson() {
        if (!this.state.jsonError) {
            this.state.jsonText = JSON.stringify(this.state.working, null, 2);
        }
    }
    resetJson() {
        this.state.jsonText = JSON.stringify(this.state.working, null, 2);
        this.state.jsonError = null;
    }
    pickFile() {
        this.fileInput.el?.click();
    }
    async onFile(ev) {
        const file = ev.target.files?.[0];
        ev.target.value = "";
        if (!file) {
            return;
        }
        try {
            const obj = JSON.parse(await file.text());
            if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
                throw new Error("not an object");
            }
            this.markChanged(obj);
            this.state.jsonText = JSON.stringify(obj, null, 2);
            this.state.jsonError = null;
            this.state.frameKey++;
            this.notification.add(_t("%s imported. Save it as a new version to keep it.", file.name), { type: "success" });
        } catch {
            this.notification.add(_t("%s is not a valid store configuration JSON file.", file.name), { type: "danger" });
        }
    }
    exportJson() {
        const wh = (this.state.info?.warehouse_name || "warehouse").replace(/[^\w-]+/g, "_");
        const v = this.state.baseVersion ? `_v${this.state.baseVersion}${this.state.dirty ? "_edited" : ""}` : "";
        const blob = new Blob([JSON.stringify(this.state.working, null, 2)], { type: "application/json" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = `store_config_${wh}${v}.json`;
        a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    }
    async copyJson() {
        try {
            await navigator.clipboard.writeText(JSON.stringify(this.state.working, null, 2));
            this.notification.add(_t("JSON copied"), { type: "info" });
        } catch {
            this.notification.add(_t("Clipboard not available (needs HTTPS)"), { type: "warning" });
        }
    }
    discard() {
        if (this.state.baseVersion) {
            this.openVersion(this.state.baseVersion, true);
        } else {
            this.setWorking(this.state.info?.config || {}, null, false);
        }
    }

    // ------------------------------------------------------------ save / apply
    async saveVersion() {
        if (this.state.jsonError) {
            this.notification.add(_t("Fix the JSON error before saving."), { type: "danger" });
            return null;
        }
        this.state.busy = true;
        try {
            const res = await this.orm.call(MODEL, "grg_store_config_save", [[this.whId], this.state.working], { note: this.state.note || false });
            this.state.note = "";
            this.state.baseVersion = res.version;
            this.state.baseHash = canonical(this.state.working);
            this.state.dirty = false;
            await this.load(false);
            this.notification.add(res.message, { type: res.created ? "success" : "info" });
            return res.version;
        } finally {
            this.state.busy = false;
        }
    }
    async startApply(version) {
        if (version === undefined) {
            version = this.state.baseVersion;
            if (this.state.dirty || !version) {
                version = await this.saveVersion();
                if (!version) {
                    return;
                }
            }
        }
        this.state.apply = { version, warnings: [], acks: {}, loading: true, error: null };
        try {
            const res = await this.orm.call(MODEL, "grg_store_config_check", [[this.whId]], { version });
            const acks = {};
            for (const w of res.warnings) {
                if (w.level !== "info") {
                    acks[w.code] = false;
                }
            }
            Object.assign(this.state.apply, { warnings: res.warnings, acks, isLive: res.is_live, liveVersion: res.live_version, loading: false });
        } catch (e) {
            this.state.apply = null;
            throw e;
        }
    }
    get allAcked() {
        const a = this.state.apply;
        return a && !a.loading && Object.values(a.acks).every(Boolean);
    }
    get dangerCount() {
        return (this.state.apply?.warnings || []).filter((w) => w.level === "danger").length;
    }
    get warnCount() {
        return (this.state.apply?.warnings || []).filter((w) => w.level === "warning").length;
    }
    get ackCount() {
        return Object.keys(this.state.apply?.acks || {}).length;
    }
    toggleAck(code) {
        this.state.apply.acks[code] = !this.state.apply.acks[code];
    }
    ackAll() {
        for (const k of Object.keys(this.state.apply.acks)) {
            this.state.apply.acks[k] = true;
        }
    }
    closeApply() {
        this.state.apply = null;
    }
    async confirmApply() {
        if (!this.allAcked) {
            return;
        }
        const version = this.state.apply.version;
        this.state.apply.loading = true;
        try {
            const res = await this.orm.call(MODEL, "grg_store_config_apply", [[this.whId]], { version, confirm: true });
            this.state.apply = null;
            await this.load(false);
            this.notification.add(res.message, { type: "success" });
        } catch (e) {
            this.state.apply.loading = false;
            throw e;
        }
    }

    // ------------------------------------------------------------ display helpers
    levelIcon(level) {
        return { danger: "fa-exclamation-circle", warning: "fa-exclamation-triangle", info: "fa-info-circle" }[level];
    }
    fmtDate(s) {
        if (!s) {
            return "";
        }
        const d = luxon.DateTime.fromSQL(s, { zone: "utc" }).toLocal();
        return d.toFormat("dd LLL yyyy, HH:mm");
    }
    fmtSize(n) {
        return n > 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n || 0} B`;
    }
    summaryText(s) {
        if (!s) {
            return "";
        }
        return `${s.stores || 0} store · ${s.categories || 0} cat · ${s.products || 0} products` + (s.variants ? ` · ${s.variants} variants` : "");
    }
    isBlank(obj) {
        return !obj || !Object.keys(obj).length;
    }
}

export const grgStoreConfig = {
    component: GrgStoreConfig,
    displayName: _t("Store Configuration"),
    supportedTypes: ["integer"],
};
registry.category("fields").add("grg_store_config", grgStoreConfig);
