(function () {
    function overlaps(a, b) {
        return a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;
    }

    function chooseLabels(candidates, obstacles, width, height, limit) {
        const accepted = [];
        for (const candidate of candidates) {
            if (accepted.length >= limit) break;
            if (candidate.left < 8 || candidate.top < 8 || candidate.right > width - 8 || candidate.bottom > height - 8) continue;
            if (obstacles.some(box => overlaps(candidate, box)) || accepted.some(box => overlaps(candidate, box))) continue;
            accepted.push(candidate);
        }
        return new Set(accepted.map(candidate => candidate.id));
    }

    if (typeof module !== "undefined" && module.exports) {
        module.exports = {chooseLabels};
        return;
    }

    const mounted = new Set();
    const managedClasses = "graph2d-muted graph2d-focus graph2d-label-hidden";

    function setText(element, text) {
        if (element.textContent !== text) element.textContent = text;
    }

    function dispatchSelection(element) {
        window.dash_clientside.set_props("graph-2d-event", {
            data: element ? {kind: element.isNode() ? "node" : "edge", id: element.id(), nonce: Date.now()} : {kind: "clear", nonce: Date.now()}
        });
    }

    function focusNode(state, node) {
        const cy = state.cy;
        const zoom = Math.min(cy.maxZoom(), Math.max(cy.zoom(), 1.15));
        const position = node.position();
        const viewport = {zoom, pan: {x: cy.width() / 2 - position.x * zoom, y: cy.height() / 2 - position.y * zoom}};
        cy.stop();
        if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) cy.viewport(viewport);
        else cy.animate(viewport, {duration: 350});
    }

    function fit() {
        const cy = document.getElementById("graph")?._cyreg?.cy;
        if (cy && !cy.destroyed() && cy.nodes().length) {
            cy.stop().fit(cy.nodes().boundingBox({includeLabels: false, includeOverlays: false}), 48);
        }
    }

    function select(state, selection) {
        state.selection = selection;
        const element = selection ? state.cy.getElementById(String(selection.id)) : state.cy.collection();
        state.cy.batch(() => {
            state.cy.$(":selected").not(element).unselect();
            if (element.length && !element.selected()) element.select();
        });
        applyFocus(state);
    }

    function search(state) {
        const query = state.search.value.trim().toLocaleLowerCase();
        state.results.replaceChildren();
        state.results.hidden = !query;
        if (!query) return;
        const matches = state.cy.nodes().toArray().filter(node =>
            `${node.data("name")} ${node.data("type")} ${node.id()}`.toLocaleLowerCase().includes(query)
        ).sort((a, b) => b.degree() - a.degree()).slice(0, 8);
        for (const node of matches) {
            const button = document.createElement("button");
            button.type = "button";
            const name = document.createElement("strong");
            name.textContent = node.data("name");
            const detail = document.createElement("span");
            detail.textContent = `${node.data("type")} · ${node.connectedEdges().length} 条直接关系`;
            button.append(name, detail);
            button.addEventListener("click", () => {
                state.hover = null;
                select(state, {kind: "node", id: node.id()});
                dispatchSelection(node);
                focusNode(state, node);
                state.search.value = "";
                window.dash_clientside.set_props("graph-2d-search", {value: ""});
                state.results.hidden = true;
                state.results.replaceChildren();
                state.search.focus();
            });
            state.results.appendChild(button);
        }
        if (!matches.length) setText(state.results, "当前筛选范围内没有匹配实体");
    }

    function scheduleLabels(state) {
        if (state.frame || !state.active) return;
        state.frame = requestAnimationFrame(() => {
            state.frame = null;
            updateLabels(state);
        });
    }

    function updateLabels(state) {
        const cy = state.cy;
        if (!state.active || cy.destroyed() || !state.host.clientWidth) return;
        const zoom = cy.zoom();
        cy.batch(() => {
            cy.nodes().style({"font-size": 12 / zoom, "text-margin-y": 8 / zoom, "text-background-padding": 4 / zoom});
            cy.edges().style({"font-size": 10 / zoom, "text-background-padding": 3 / zoom});
        });
        if (!state.smartLabels) {
            cy.elements().removeClass("graph2d-label-hidden");
            return;
        }
        const nodes = cy.nodes().toArray();
        const obstacles = nodes.map(node => {
            const p = node.renderedPosition();
            const rx = node.renderedOuterWidth() / 2 + 3;
            const ry = node.renderedOuterHeight() / 2 + 3;
            return {left: p.x - rx, right: p.x + rx, top: p.y - ry, bottom: p.y + ry};
        });
        const ordered = nodes.sort((a, b) =>
            Number(b.id() === state.primaryId) - Number(a.id() === state.primaryId) ||
            Number(state.focus.has(b.id())) - Number(state.focus.has(a.id())) ||
            b.degree() - a.degree()
        );
        state.measure.font = "12px sans-serif";
        const candidates = ordered.filter(node => !node.hasClass("graph2d-muted")).map(node => {
            const p = node.renderedPosition();
            const width = state.measure.measureText(node.data("display_name") || node.data("name") || node.id()).width + 12;
            const top = p.y + node.renderedOuterHeight() / 2 + 4;
            return {id: node.id(), left: p.x - width / 2, right: p.x + width / 2, top, bottom: top + 24};
        });
        const pan = cy.pan();
        state.measure.font = "10px sans-serif";
        for (const edge of cy.edges()) {
            if (edge.hasClass("graph2d-muted") || (!state.focus.has(edge.id()) && zoom < 0.95)) continue;
            const p = edge.midpoint();
            if (!p || !Number.isFinite(p.x) || !Number.isFinite(p.y)) continue;
            const x = p.x * zoom + pan.x;
            const y = p.y * zoom + pan.y;
            const width = state.measure.measureText(edge.data("label") || "").width + 12;
            candidates.push({id: edge.id(), left: x - width / 2, right: x + width / 2, top: y - 11, bottom: y + 11});
        }
        const visible = chooseLabels(candidates, obstacles, cy.width(), cy.height(), Math.max(8, Math.min(60, Math.floor(cy.width() * cy.height() / 6500))));
        cy.batch(() => {
            for (const element of cy.elements()) {
                const hidden = !visible.has(element.id());
                if (element.hasClass("graph2d-label-hidden") !== hidden) element.toggleClass("graph2d-label-hidden", hidden);
            }
        });
    }

    function applyFocus(state) {
        const cy = state.cy;
        if (cy.destroyed()) return;
        const selection = state.hover || state.selection;
        const primary = selection ? cy.getElementById(String(selection.id)) : cy.collection();
        const focus = primary.length ? (primary.isNode() ? primary.closedNeighborhood() : primary.union(primary.connectedNodes())) : cy.collection();
        state.focus = new Set(focus.map(element => element.id()));
        state.primaryId = primary.id();
        cy.batch(() => {
            cy.elements().removeClass("graph2d-muted graph2d-focus");
            if (focus.length) {
                focus.addClass("graph2d-focus");
                if (state.neighborhood) cy.elements().not(focus).addClass("graph2d-muted");
            }
        });
        const text = primary.length ?
            primary.isNode() ? `${primary.data("name")} · ${primary.data("type")} · ${primary.connectedEdges().length} 条直接关系` :
                `${primary.data("label")} · ${primary.source().data("name")} → ${primary.target().data("name")}` :
            cy.nodes().length ? `${cy.nodes().length} 个实体 / ${cy.edges().length} 条关系 · 节点大小表示关联数量` : "当前筛选范围内暂无实体";
        setText(state.context, text);
        scheduleLabels(state);
    }

    function release(state) {
        cancelAnimationFrame(state.frame);
        cancelAnimationFrame(state.dataFrame);
        state.observer.disconnect();
        state.events.abort();
        for (const [events, handler] of state.handlers) state.cy.off(events, handler);
        mounted.delete(state);
    }

    function mount(host, cy) {
        const state = {
            host, cy, active: true, neighborhood: true, smartLabels: true, selection: null, hover: null,
            focus: new Set(), frame: null, dataFrame: null, handlers: [], events: new AbortController(),
            search: host.querySelector("#graph-2d-search"), results: host.querySelector("#graph-2d-results"),
            context: host.querySelector("#graph-2d-context"),
            measure: document.createElement("canvas").getContext("2d")
        };
        const on = (events, handler) => {
            cy.on(events, handler);
            state.handlers.push([events, handler]);
        };
        const listen = (element, event, handler) => element.addEventListener(event, handler, {signal: state.events.signal});
        listen(state.search, "input", () => search(state));
        listen(host.querySelector(".graph-2d-controls"), "keydown", event => {
            const buttons = [...state.results.querySelectorAll("button")];
            const index = buttons.indexOf(document.activeElement);
            if (event.key === "Escape" && !state.results.hidden) {
                event.stopPropagation();
                state.results.hidden = true;
                state.search.focus();
            } else if (buttons.length && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
                event.preventDefault();
                const next = index < 0 ? (event.key === "ArrowDown" ? 0 : buttons.length - 1) :
                    (index + (event.key === "ArrowDown" ? 1 : buttons.length - 1)) % buttons.length;
                buttons[next].focus();
            } else if (event.key === "Enter" && event.target === state.search && buttons.length) {
                event.preventDefault();
                buttons[0].click();
            }
        });
        listen(host.querySelector("#graph-2d-neighbors"), "click", event => {
            state.neighborhood = !state.neighborhood;
            event.currentTarget.setAttribute("aria-pressed", String(state.neighborhood));
            applyFocus(state);
        });
        listen(host.querySelector("#graph-2d-labels"), "click", event => {
            state.smartLabels = !state.smartLabels;
            event.currentTarget.setAttribute("aria-pressed", String(state.smartLabels));
            setText(event.currentTarget, state.smartLabels ? "智能标签" : "全部标签");
            scheduleLabels(state);
        });
        listen(host.querySelector("#graph-2d-reset"), "click", () => {
            state.hover = null;
            state.search.value = "";
            window.dash_clientside.set_props("graph-2d-search", {value: ""});
            state.results.hidden = true;
            select(state, null);
            dispatchSelection(null);
            fit();
        });
        on("tap", event => {
            if (event.target === cy) {
                state.hover = null;
                select(state, null);
                dispatchSelection(null);
            } else {
                select(state, {kind: event.target.isNode() ? "node" : "edge", id: event.target.id()});
            }
        });
        on("dbltap", event => {
            if (event.target !== cy && event.target.isNode()) focusNode(state, event.target);
        });
        on("mouseover mouseout", event => {
            if (event.target === cy) return;
            state.hover = event.type === "mouseover" ? {kind: event.target.isNode() ? "node" : "edge", id: event.target.id()} : null;
            applyFocus(state);
        });
        on("pan zoom position", () => scheduleLabels(state));
        on("layoutstop", () => {
            if (state.active && host.clientWidth) fit();
            scheduleLabels(state);
        });
        on("add remove data", () => {
            if (state.dataFrame) return;
            state.dataFrame = requestAnimationFrame(() => {
                state.dataFrame = null;
                applyFocus(state);
                if (state.search.value) search(state);
            });
        });
        state.observer = new ResizeObserver(() => {
            if (host.clientWidth && host.clientHeight && !cy.destroyed()) {
                cy.resize();
                scheduleLabels(state);
            }
        });
        state.observer.observe(cy.container());
        host.__utopiaGraph2d = state;
        mounted.add(state);
        if (host.clientWidth) fit();
        return state;
    }

    async function update(selection, active) {
        const host = document.getElementById("graph-2d-view");
        if (!host) return "";
        const revision = host.__utopiaGraph2dUpdate = (host.__utopiaGraph2dUpdate || 0) + 1;
        let cy;
        for (let attempt = 0; attempt < 75; attempt++) {
            if (!host.isConnected || revision !== host.__utopiaGraph2dUpdate) return "";
            cy = document.getElementById("graph")?._cyreg?.cy;
            if (cy && !cy.destroyed()) break;
            await new Promise(resolve => setTimeout(resolve, 40));
        }
        if (!cy || cy.destroyed()) return "二维图谱未能就绪，请刷新页面重试。";
        if (revision !== host.__utopiaGraph2dUpdate) return "";
        let state = host.__utopiaGraph2d;
        if (state && state.cy !== cy) {
            release(state);
            state = null;
        }
        if (!state) state = mount(host, cy);
        state.active = active;
        if (!active) state.hover = null;
        select(state, selection);
        return "";
    }

    function exportPng() {
        const host = document.getElementById("graph-2d-view");
        const state = host?.__utopiaGraph2d;
        const status = host?.querySelector("#graph-2d-status");
        if (!state || state.cy.destroyed()) {
            if (status) setText(status, "二维图谱尚未就绪，无法导出。");
            return false;
        }
        const cy = state.cy;
        if (!cy.nodes().length) {
            setText(status, "当前图谱为空，无法导出。");
            return false;
        }
        try {
            cy.batch(() => {
                cy.elements().removeClass(managedClasses);
                cy.nodes().style({"text-wrap": "wrap", "text-max-width": 160, "font-size": 12, "text-margin-y": 8, "text-background-padding": 4});
                for (const node of cy.nodes()) node.style("label", node.data("label"));
                cy.edges().style({"font-size": 10, "text-background-padding": 3});
            });
            const link = document.createElement("a");
            link.href = cy.png({full: true, scale: 2, bg: document.documentElement.dataset.theme === "dark" ? "#101e30" : "#f0f5fa"});
            link.download = "utopia-graph.png";
            document.body.appendChild(link);
            link.click();
            link.remove();
            setText(status, "");
            return true;
        } catch (error) {
            console.error("2D graph export failed:", error);
            setText(status, "二维图谱导出失败，请重试或缩小图谱范围。");
            return false;
        } finally {
            cy.nodes().removeStyle("label text-wrap text-max-width");
            applyFocus(state);
            updateLabels(state);
        }
    }

    new MutationObserver(() => {
        for (const state of mounted) {
            if (!state.host.isConnected || state.cy.destroyed()) release(state);
        }
    }).observe(document.documentElement, {childList: true, subtree: true});
    window.utopiaGraph2d = {update, exportPng, fit};
})();
