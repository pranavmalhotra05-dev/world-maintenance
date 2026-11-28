/* High-value pool areas (Phoenix metro): census tracts coloured by yearly pool-service value per km2 (usa/build_pool_value.py).
   Value = pools found x $170/month x 12 x size premium (by tract median home value). Ground fill, fades out at street zoom
   so the pools themselves show. Classic script; defines window.PoolValue. */
(function () {
  "use strict";
  const MINZ = 8.5, FADEZ = 15.5, ON_TOP = { depthWriteEnabled: false, depthCompare: "always" };
  const RAMP = [[40, 30, 80], [120, 40, 140], [210, 60, 90], [255, 140, 40], [255, 225, 90]];   // low -> high
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const usd = (v) => v == null ? "?" : v >= 1e6 ? "$" + (v / 1e6).toFixed(1) + "M" : v >= 1e3 ? "$" + Math.round(v / 1e3) + "k" : "$" + Math.round(v);

  class PoolValue {
    constructor(opts = {}) { this.onUpdate = opts.onUpdate || (() => {}); this.on = false; this.d = null; this.state = "idle"; this.sel = null; this.panel = null; this.metric = "value_km2"; }
    getState() { return this.on ? { on: ["phoenix_metro"], m: this.metric } : { on: [] }; }
    setState(o = {}) { if (o.m) this.metric = o.m; if (Array.isArray(o.on) ? o.on.length : o.on) { this.on = true; this._load(); } this._render(); }
    credits() { return this.on ? "High-value areas: pools from USGS 3DEP + USDA NAIP; tracts, home values: US Census ACS 2020-2024" : ""; }
    update() {}
    async _load() {
      if (this.d || this.state === "loading") return; this.state = "loading"; this._render();
      try { const r = await fetch("data/pool_value/phoenix_metro.json"); if (!r.ok) throw new Error("HTTP " + r.status); this.d = await r.json(); this._rank(); this.state = "ok"; }
      catch (e) { this.state = "err: " + e.message; }
      this._render(); this.onUpdate();
    }
    _rank() {   // colour by rank (quintiles) so a few huge tracts do not wash the rest out
      const k = this.metric, xs = this.d.tracts.map((t) => t[k] ?? 0).sort((a, b) => a - b);
      this.cut = [0.2, 0.4, 0.6, 0.8].map((q) => xs[Math.floor(q * (xs.length - 1))]);
      const sorted = [...this.d.tracts].sort((a, b) => (b[k] ?? 0) - (a[k] ?? 0)); sorted.forEach((t, i) => { t._rank = i + 1; });
    }
    _q(t) { const v = t[this.metric] ?? 0; let i = 0; while (i < 4 && v > this.cut[i]) i++; return i; }
    layers({ globe, zoom, modelMatrix } = {}) {
      const D = window.deck; if (!D || !this.on || !this.d || globe || (zoom || 0) < MINZ) return [];
      const z = zoom || 0, fade = z <= FADEZ - 1.5 ? 1 : Math.max(0, (FADEZ - z) / 1.5), mm = modelMatrix ? { modelMatrix } : {};
      if (fade <= 0 && !this.sel) return [];
      const polys = []; for (const t of this.d.tracts) for (const p of t.geom) polys.push({ t, p });
      return [new D.PolygonLayer({ ...mm, id: "pv:tracts", data: polys, pickable: fade > 0, stroked: true, filled: true, parameters: ON_TOP,
        getPolygon: (d) => d.p.map((r) => r.map(([x, y]) => [x, y, 0.5])), lineWidthUnits: "pixels",
        getFillColor: (d) => [...RAMP[this._q(d.t)], Math.round((d.t === this.sel ? 150 : 40 + this._q(d.t) * 22) * Math.max(fade, d.t === this.sel ? 0.4 : 0))],
        getLineColor: (d) => d.t === this.sel ? [255, 255, 255, 230] : [...RAMP[this._q(d.t)], Math.round(150 * fade)],
        getLineWidth: (d) => (d.t === this.sel ? 2.5 : 1), autoHighlight: true, highlightColor: [255, 255, 255, 50],
        updateTriggers: { getFillColor: [this.metric, this.sel && this.sel.g, Math.round(fade * 20)], getLineColor: [this.metric, this.sel && this.sel.g, Math.round(fade * 20)], getLineWidth: this.sel && this.sel.g } })];
    }
    pick(info) {
      if (!info || !info.layer || info.layer.id !== "pv:tracts" || !info.object) return false;
      this.sel = this.sel === info.object.t ? null : info.object.t; this._render(); this.onUpdate(); return true;
    }
    _desc(t) {
      return `<b>${usd(t.value_yr)}/yr</b> if every pool were a weekly customer · rank ${t._rank} of ${this.d.tracts.length}` +
        `<br>${t.pools.toLocaleString()} pools · ${t.pools_km2} per km² · <span style="color:rgb(18,170,60)">${t.green} green</span>` +
        `<br>median home value ${usd(t.home_value)} · household income ${usd(t.income)}`;
    }
    tooltip(info) {
      const d = info && info.object; if (!d || !info.layer || info.layer.id !== "pv:tracts") return null; const t = d.t;
      return { html: `<div class="pt-tip"><b>Neighbourhood value</b> · tract ${esc(t.g)}<br>${this._desc(t)}<br>${usd(t.value_km2)}/yr per km² (route value)` +
        `<br><span class="s">$170/month weekly service, +15% / +30% for home values over $450k / $800k (assumed premium) · click to pin</span></div>` };
    }
    bindPanel(el) {
      this.panel = el; el.classList.add("ptp");
      el.addEventListener("change", (e) => {
        const ds = (e.target && e.target.dataset) || {};
        if (ds.pvon != null) { this.on = e.target.checked; if (this.on) this._load(); this._render(); this.onUpdate(); return; }
        if (ds.pvm != null) { this.metric = e.target.value; if (this.d) this._rank(); this._render(); this.onUpdate(); }
      });
      this._render();
    }
    _render() {
      const el = this.panel; if (!el) return;
      const T = this.d && this.d.totals, s = this.sel;
      const opts = [["value_km2", "Value per km² (best routes)"], ["value_yr", "Total yearly value"], ["pools_km2", "Pools per km²"], ["green", "Green pools"], ["home_value", "Home value"]];
      const top = this.d ? [...this.d.tracts].sort((a, b) => (b[this.metric] ?? 0) - (a[this.metric] ?? 0)).slice(0, 5) : [];
      el.innerHTML = `<div class="tg"><label><input type="checkbox" data-pvon ${this.on ? "checked" : ""}> High-value areas (Phoenix metro)</label></div>` +
        (this.on ? `<label class="ctl" style="margin-left:14px"><span class="lbl">Colour by</span><select data-pvm>` +
          opts.map(([k, t]) => `<option value="${k}" ${this.metric === k ? "selected" : ""}>${esc(t)}</option>`).join("") + `</select></label>` +
          `<div class="sub small" style="margin-left:14px">` + RAMP.map((c, i) => `<span style="color:rgb(${c})">■</span>`).join("") + ` low → high (fifths of all tracts)</div>` : "") +
        `<div class="note">${this.on ? (this.state === "ok" ? `${T.tracts} neighbourhoods · ${T.pools.toLocaleString()} pools · ${usd(T.value_yr)}/yr total if every pool were serviced. Fades at street zoom so pools show.` : esc(this.state))
          : "Neighbourhoods ranked by pools × home value: where weekly pool service earns the most per mile driven."}</div>` +
        (this.on && top.length ? `<div class="sub small" style="margin-left:14px">Top 5: ` + top.map((t) => `${esc(t.g.slice(-6))} (${t.pools} pools, ${usd(t.home_value)})`).join(" · ") + `</div>` : "") +
        (s ? `<div class="pt-st" style="white-space:normal"><b>Tract ${esc(s.g)}</b><br>${this._desc(s)}<br>${usd(s.value_km2)}/yr per km²</div>` : "");
    }
  }
  window.PoolValue = PoolValue;
})();
