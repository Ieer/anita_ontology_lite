(function () {
    const goldenAngle = Math.PI * (3 - Math.sqrt(5));
    const mountedHosts = new Set();

    function releaseGraph(host) {
        const state = host.__utopiaGraph3d;
        if (!state || !state.graph) return;
        state.releasing = true;
        cancelAnimationFrame(state.labelFrame);
        state.observer?.disconnect();
        const canvas = state.graph.renderer()?.domElement;
        if (canvas && state.contextLostHandler) {
            canvas.removeEventListener("webglcontextlost", state.contextLostHandler);
            state.contextLostHandler = null;
        }
        state.graph.pauseAnimation();
        state.graph.controls()?.dispose?.();
        state.graph.scene()?.traverse(object => {
            object.geometry?.dispose?.();
            const materials = Array.isArray(object.material) ? object.material : [object.material];
            materials.filter(Boolean).forEach(material => material.dispose?.());
        });
        state.graph.renderer()?.dispose?.();
        state.graph.renderer()?.forceContextLoss?.();
        state.graph = null;
        mountedHosts.delete(host);
    }

    const lifecycleObserver = new MutationObserver(() => {
        for (const host of mountedHosts) {
            if (!host.isConnected) releaseGraph(host);
        }
    });
    lifecycleObserver.observe(document.documentElement, {childList: true, subtree: true});

    function spherePositions(nodes) {
        const ordered = [...nodes].sort((left, right) => left.id < right.id ? -1 : left.id > right.id ? 1 : 0);
        const radius = Math.max(65, Math.sqrt(ordered.length) * 22);
        return new Map(ordered.map((node, index) => {
            const y = 1 - 2 * (index + 0.5) / ordered.length;
            const ring = Math.sqrt(Math.max(0, 1 - y * y));
            const angle = goldenAngle * index;
            return [node.id, {
                x: Math.cos(angle) * ring * radius,
                y: y * radius,
                z: Math.sin(angle) * ring * radius
            }];
        }));
    }

    function dispatchSelection(kind, data) {
        if (!window.dash_clientside || !window.dash_clientside.set_props) return;
        window.dash_clientside.set_props("graph-3d-event", {
            data: {kind: kind, id: data.id, nonce: Date.now()}
        });
    }

    function colorForNode(node) {
        return ({Person: "#2eb6a0", Company: "#dc718f", Project: "#8293ee"})[node.type] || "#7594b4";
    }

    function textLabel(value) {
        const label = document.createElement("span");
        label.textContent = String(value || "");
        return label;
    }

    function dataForGraph(elements, mode, positionCache) {
        const nodes = (elements || [])
            .filter(element => element.data && !("source" in element.data))
            .map(element => ({...element.data, id: String(element.data.id)}));
        const nodeIds = new Set(nodes.map(node => node.id));
        const positions = mode === "sphere" ? spherePositions(nodes) : null;
        for (const node of nodes) {
            const position = positions && positions.get(node.id);
            const cached = positionCache.get(node.id);
            if (position) Object.assign(node, position, {fx: position.x, fy: position.y, fz: position.z});
            else if (cached) Object.assign(node, cached, {fx: undefined, fy: undefined, fz: undefined});
        }
        const links = (elements || [])
            .filter(element => element.data && "source" in element.data)
            .filter(element => nodeIds.has(String(element.data.source)) && nodeIds.has(String(element.data.target)))
            .map(element => ({...element.data, id: String(element.data.id), source: String(element.data.source), target: String(element.data.target)}));
        const neighbors = new Map(nodes.map(node => [node.id, new Set()]));
        for (const link of links) {
            neighbors.get(link.source).add(link.target);
            neighbors.get(link.target).add(link.source);
        }
        const seeds = spherePositions(nodes);
        for (const node of nodes) {
            node.degree = neighbors.get(node.id).size;
            if (![node.x, node.y, node.z].every(Number.isFinite)) Object.assign(node, seeds.get(node.id));
        }
        return {nodes, links};
    }

    const endpointId = endpoint => String(typeof endpoint === "object" ? endpoint.id : endpoint);

    function duration() {
        return window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 650;
    }

    function focusNode(state, node) {
        if (![node.x, node.y, node.z].every(Number.isFinite)) return;
        state.fitOnStop = false;
        const target = {x: node.x, y: node.y, z: node.z};
        const direction = state.graph.camera().position.clone().sub(state.graph.controls().target);
        if (!direction.length()) direction.set(0, 0, 1);
        direction.normalize().multiplyScalar(160 + Math.sqrt(node.degree) * 24);
        state.graph.cameraPosition({x: node.x + direction.x, y: node.y + direction.y, z: node.z + direction.z}, target, duration());
    }

    function chooseNode(state, node) {
        state.selection = {kind: "node", id: node.id};
        applySelection(state);
        dispatchSelection("node", node);
        focusNode(state, node);
        state.search.value = "";
        state.results.replaceChildren();
        state.results.hidden = true;
    }

    function createOverlay(host, state) {
        const overlay = document.createElement("div");
        overlay.className = "graph-3d-overlay";
        overlay.innerHTML = `
            <div class="graph-3d-heading"><span>SPATIAL EXPLORER</span><strong>三维关系空间</strong></div>
            <div class="graph-3d-tools">
                <div class="graph-3d-search-wrap">
                    <input type="search" class="graph-3d-search" aria-label="搜索并定位三维实体" placeholder="搜索实体，跳转到关系中心…" autocomplete="off">
                    <div class="graph-3d-results" aria-label="实体搜索结果" hidden></div>
                </div>
                <div class="graph-3d-toggles">
                    <button type="button" data-action="neighbors" aria-pressed="true" title="选择实体后淡化非直接关联的节点与关系">邻域聚焦</button>
                    <button type="button" data-action="labels" aria-pressed="true">智能标签</button>
                    <button type="button" data-action="reset">全图视角</button>
                </div>
                <div class="graph-3d-context" role="status"></div>
            </div>
            <div class="graph-3d-labels" aria-hidden="true"></div>
            <div class="graph-3d-help">拖动旋转 · 滚轮缩放 · 右键平移<span>单击查看关系 · 双击实体定位</span></div>`;
        host.appendChild(overlay);
        state.overlay = overlay;
        state.search = overlay.querySelector("input");
        state.results = overlay.querySelector(".graph-3d-results");
        state.context = overlay.querySelector(".graph-3d-context");
        state.labelLayer = overlay.querySelector(".graph-3d-labels");
        state.search.addEventListener("input", () => {
            const query = state.search.value.trim().toLocaleLowerCase();
            state.results.replaceChildren();
            state.results.hidden = !query;
            if (!query) return;
            const matches = state.graph.graphData().nodes.filter(node =>
                `${node.name} ${node.type} ${node.id}`.toLocaleLowerCase().includes(query)
            ).sort((a, b) => b.degree - a.degree).slice(0, 8);
            for (const node of matches) {
                const button = document.createElement("button");
                button.type = "button";
                const name = document.createElement("strong");
                name.textContent = node.name || node.id;
                const detail = document.createElement("span");
                detail.textContent = `${node.type || "Thing"} · ${node.degree} 个关联实体`;
                button.append(name, detail);
                button.addEventListener("click", () => chooseNode(state, node));
                state.results.appendChild(button);
            }
            if (!matches.length) state.results.textContent = "当前筛选范围内没有匹配实体";
        });
        state.search.addEventListener("keydown", event => {
            if (event.key === "ArrowDown") {
                event.preventDefault();
                state.results.querySelector("button")?.focus();
            }
            if (event.key === "Enter") {
                event.preventDefault();
                state.results.querySelector("button")?.click();
            }
        });
        overlay.addEventListener("keydown", event => {
            if (event.key === "Escape") {
                state.results.hidden = true;
                state.search.focus();
            }
        });
        overlay.addEventListener("click", event => {
            const action = event.target.closest("[data-action]")?.dataset.action;
            if (action === "neighbors") state.neighborhood = !state.neighborhood;
            if (action === "labels") state.showLabels = !state.showLabels;
            if (action === "reset") {
                state.selection = null;
                state.hover = null;
                state.fitOnStop = false;
                dispatchSelection("clear", {});
                state.graph.zoomToFit(duration(), 70);
            }
            if (action) applySelection(state);
        });
    }

    function updateLabels(state, timestamp = 0) {
        const graph = state.graph;
        if (!state.active || !graph || !state.overlay.isConnected) return;
        if (timestamp && timestamp - state.lastLabelUpdate < 40) {
            state.labelFrame = requestAnimationFrame(nextTimestamp => updateLabels(state, nextTimestamp));
            return;
        }
        state.lastLabelUpdate = timestamp;
        const width = state.host.clientWidth;
        const height = state.host.clientHeight;
        const hostBounds = state.host.getBoundingClientRect();
        const occupied = [];
        const reserved = [...state.overlay.querySelectorAll(".graph-3d-heading, .graph-3d-tools, .graph-3d-help, .graph-3d-status")]
            .map(element => element.getBoundingClientRect())
            .filter(bounds => bounds.width && bounds.height)
            .map(bounds => ({
                left: bounds.left - hostBounds.left - 6,
                top: bounds.top - hostBounds.top - 6,
                right: bounds.right - hostBounds.left + 6,
                bottom: bounds.bottom - hostBounds.top + 6
            }));
        state.drawnLabels = [];
        const project = graph.camera().position.clone();
        const candidates = state.labelNodes.slice().sort((a, b) =>
            Number(state.focusNodes.has(b.id)) - Number(state.focusNodes.has(a.id)) || b.degree - a.degree
        );
        const maxLabels = Math.max(4, Math.min(24, Math.floor(width * height / 21000)));
        for (const node of candidates) {
            const label = state.labels.get(node.id);
            if (!state.showLabels || state.drawnLabels.length >= maxLabels ||
                (state.focusNodes.size && state.neighborhood && !state.focusNodes.has(node.id))) {
                if (!label.hidden) label.hidden = true;
                continue;
            }
            project.set(node.x, node.y, node.z).project(graph.camera());
            if (project.z < -1 || project.z > 1) {
                if (!label.hidden) label.hidden = true;
                continue;
            }
            const x = (project.x + 1) * width / 2 + 10;
            const y = (1 - project.y) * height / 2 - 10;
            const labelWidth = label.dataset.width * 1;
            const box = {x, y, right: x + labelWidth, bottom: y + 24};
            if (x < 8 || box.right > width - 12 || y < 8 || box.bottom > height - 8 ||
                reserved.some(other => box.x < other.right && box.right > other.left && box.y < other.bottom && box.bottom > other.top) ||
                occupied.some(other => box.x < other.right + 6 && box.right + 6 > other.x && box.y < other.bottom + 4 && box.bottom + 4 > other.y)) {
                if (!label.hidden) label.hidden = true;
                continue;
            }
            occupied.push(box);
            if (label.hidden) label.hidden = false;
            const transform = `translate(${x}px, ${y}px)`;
            if (label.style.transform !== transform) label.style.transform = transform;
            const focused = state.focusNodes.has(node.id);
            if (label.classList.contains("is-focused") !== focused) label.classList.toggle("is-focused", focused);
            state.drawnLabels.push({text: label.textContent, x, y, width: labelWidth, color: colorForNode(node)});
        }
        state.labelFrame = requestAnimationFrame(nextTimestamp => updateLabels(state, nextTimestamp));
    }

    function rebuildLabels(state) {
        state.labels = new Map();
        state.labelNodes = state.graph.graphData().nodes.slice().sort((a, b) => b.degree - a.degree).slice(0, 120);
        const fragment = document.createDocumentFragment();
        for (const node of state.labelNodes) {
            const label = document.createElement("span");
            label.className = "graph-3d-node-label";
            const name = String(node.name || node.id);
            label.textContent = name.length > 24 ? `${name.slice(0, 23)}…` : name;
            label.style.setProperty("--node-color", colorForNode(node));
            fragment.appendChild(label);
            state.labels.set(node.id, label);
        }
        state.labelLayer.replaceChildren(fragment);
        state.needsLabelMeasure = true;
        measureLabels(state);
    }

    function measureLabels(state) {
        if (!state.needsLabelMeasure || !state.host.clientWidth || !state.host.clientHeight) return;
        const hidden = [];
        for (const label of state.labels.values()) {
            if (label.hidden) {
                hidden.push(label);
                label.hidden = false;
            }
        }
        for (const label of state.labels.values()) label.dataset.width = label.offsetWidth;
        for (const label of hidden) label.hidden = true;
        state.needsLabelMeasure = false;
    }

    function rememberPositions(graph, cache) {
        if (!graph) return;
        const data = graph.graphData();
        for (const node of data.nodes || []) {
            if ([node.x, node.y, node.z].every(Number.isFinite)) {
                cache.set(String(node.id), {x: node.x, y: node.y, z: node.z});
            }
        }
    }

    function updateGraph(elements, active, mode) {
        const host = document.getElementById("graph-3d-view");
        if (!host) return "";
        const state = host.__utopiaGraph3d || (host.__utopiaGraph3d = {
            host, graph: null, positions: new Map(), observer: null, fitOnStop: false,
            releasing: false, neighborhood: true, showLabels: true, focusNodes: new Set()
        });
        state.active = active;
        cancelAnimationFrame(state.labelFrame);
        if (!active) {
            if (state.graph) state.graph.pauseAnimation();
            return "";
        }
        if (!window.ForceGraph3D) {
            window.dash_clientside.set_props("graph-render-error", {data: "三维资源未加载，已切回二维。"});
            window.dash_clientside.set_props("graph-render-mode", {value: "2d"});
            return "";
        }
        try {
            if (!state.graph) {
                const surface = document.createElement("div");
                surface.className = "graph-3d-surface";
                host.appendChild(surface);
                state.graph = window.ForceGraph3D({controlType: "orbit", rendererConfig: {antialias: true, alpha: true}})(surface)
                    .backgroundColor("#00000000")
                    .showNavInfo(false)
                    .nodeLabel(node => textLabel(`${node.name} (${node.type})`))
                    .nodeColor(colorForNode)
                    .nodeRelSize(4.2)
                    .nodeResolution(16)
                    .linkLabel(link => textLabel(link.label))
                    .linkColor(link => link.derived ? "#ab702b" : "#89959e")
                    .linkOpacity(0.55)
                    .linkDirectionalArrowLength(3)
                    .linkDirectionalArrowRelPos(0.96)
                    .linkCurvature(link => endpointId(link.source) === endpointId(link.target) ? 0.5 : 0.08)
                    .cooldownTicks(100)
                    .onNodeHover(node => { state.hover = node ? {kind: "node", id: node.id} : null; applySelection(state); })
                    .onLinkHover(link => { state.hover = link ? {kind: "edge", id: link.id} : null; applySelection(state); })
                    .onNodeClick(node => {
                        if (state.lastClick?.id === node.id && Date.now() - state.lastClick.time < 400) focusNode(state, node);
                        state.lastClick = {id: node.id, time: Date.now()};
                        state.fitOnStop = false;
                        state.selection = {kind: "node", id: node.id};
                        applySelection(state);
                        dispatchSelection("node", node);
                    })
                    .onLinkClick(link => { state.selection = {kind: "edge", id: link.id}; applySelection(state); dispatchSelection("edge", link); })
                    .onBackgroundClick(() => { state.selection = null; state.hover = null; applySelection(state); dispatchSelection("clear", {}); })
                    .onEngineStop(() => {
                        if (state.fitOnStop) {
                            state.fitOnStop = false;
                            state.graph.zoomToFit(duration(), 70);
                        }
                    });
                state.graph.renderer().setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
                const controls = state.graph.controls();
                controls.enableDamping = true;
                controls.dampingFactor = 0.12;
                controls.minDistance = 25;
                controls.maxDistance = 12000;
                controls.addEventListener("start", () => { state.fitOnStop = false; });
                state.graph.d3Force("charge").strength(-85).distanceMax(500);
                state.graph.d3Force("link").distance(link => 48 + Math.sqrt((link.source.degree || 0) + (link.target.degree || 0)) * 9);
                createOverlay(host, state);
                mountedHosts.add(host);
                const canvas = host.querySelector("canvas");
                if (canvas) {
                    canvas.setAttribute("aria-label", "可旋转的三维知识图谱");
                    state.contextLostHandler = event => {
                        if (state.releasing || !host.isConnected) return;
                        event.preventDefault();
                        window.dash_clientside.set_props("graph-render-error", {data: "WebGL 已中断，已切回二维图谱。"});
                        window.dash_clientside.set_props("graph-render-mode", {value: "2d"});
                    };
                    canvas.addEventListener("webglcontextlost", state.contextLostHandler);
                }
                state.observer = new ResizeObserver(() => {
                    const width = host.clientWidth;
                    const height = host.clientHeight;
                    if (width && height) {
                        state.graph.width(width).height(height);
                        measureLabels(state);
                    }
                });
                state.observer.observe(host);
            }
            state.graph.resumeAnimation();
            if (state.mode === "force") rememberPositions(state.graph, state.positions);
            const data = dataForGraph(elements, mode, state.positions);
            state.mode = mode;
            state.fitOnStop = mode === "force";
            state.graph.graphData(data).width(host.clientWidth).height(host.clientHeight);
            rebuildLabels(state);
            state.dark = document.documentElement.dataset.theme === "dark";
            applySelection(state);
            state.graph.zoomToFit(duration(), 70);
            updateLabels(state);
            return `${data.nodes.length} 个实体 · ${data.links.length} 条关系`;
        } catch (error) {
            window.dash_clientside.set_props("graph-render-error", {data: "当前设备无法启动 WebGL，已切回二维图谱。"});
            window.dash_clientside.set_props("graph-render-mode", {value: "2d"});
            return `三维图谱不可用：${error.message}`;
        }
    }

    function applySelection(state) {
        if (!state || !state.graph) return;
        const data = state.graph.graphData();
        const focus = state.hover || state.selection;
        const nodes = new Set();
        const edges = new Set();
        if (focus?.kind === "node" && data.nodes.some(node => node.id === String(focus.id))) {
            nodes.add(String(focus.id));
            for (const link of data.links) {
                if (endpointId(link.source) === String(focus.id) || endpointId(link.target) === String(focus.id)) {
                    edges.add(link.id);
                    nodes.add(endpointId(link.source));
                    nodes.add(endpointId(link.target));
                }
            }
        } else if (focus?.kind === "edge") {
            const link = data.links.find(link => link.id === String(focus.id));
            if (link) { edges.add(link.id); nodes.add(endpointId(link.source)); nodes.add(endpointId(link.target)); }
        }
        state.focusNodes = nodes;
        const dim = state.neighborhood && nodes.size > 0;
        state.graph
            .nodeVal(node => (1 + Math.min(3, Math.sqrt(node.degree || 0) * 0.5)) * (focus?.id === node.id ? 1.5 : 1))
            .nodeColor(node => dim && !nodes.has(node.id) ? (state.dark ? "#26384a" : "#d5dfe9") : colorForNode(node))
            .linkColor(link => dim && !edges.has(link.id) ? (state.dark ? "#192b3f" : "#e0e7ef") : edges.has(link.id) ? "#2eb6a0" : link.derived ? "#d5a34e" : (state.dark ? "#567493" : "#9cafc2"))
            .linkWidth(link => edges.has(link.id) ? 1.2 : 0.35)
            .linkDirectionalArrowLength(link => dim && !edges.has(link.id) ? 0 : 3)
            .refresh();
        if (state.overlay) {
            state.overlay.querySelector('[data-action="neighbors"]').setAttribute("aria-pressed", String(state.neighborhood));
            state.overlay.querySelector('[data-action="labels"]').setAttribute("aria-pressed", String(state.showLabels));
            const selected = data.nodes.find(node => node.id === String(focus?.id) && focus?.kind === "node");
            const text = selected ? `${selected.name} · ${selected.type} · ${edges.size} 条直接关系` :
                focus?.kind === "edge" && edges.size ? `${data.links.find(link => link.id === String(focus.id)).label} · 已高亮两端实体` :
                data.nodes.length ? `${data.nodes.length} 个实体 / ${data.links.length} 条关系 · ${state.mode === "sphere" ? "球面总览" : "关联力场"}` : "当前筛选范围内暂无实体";
            if (state.context.textContent !== text) state.context.textContent = text;
        }
    }

    function setSelection(selection) {
        const host = document.getElementById("graph-3d-view");
        const state = host && host.__utopiaGraph3d;
        if (!state) return;
        const next = selection || null;
        if (state.selection?.kind === next?.kind && state.selection?.id === next?.id) return;
        state.selection = next;
        applySelection(state);
    }

    function setTheme(theme) {
        const host = document.getElementById("graph-3d-view");
        const state = host && host.__utopiaGraph3d;
        if (!state || !state.graph) return;
        const dark = theme === "dark";
        if (state.dark === dark) return;
        state.dark = dark;
        applySelection(state);
    }

    function exportPng() {
        const host = document.getElementById("graph-3d-view");
        const state = host && host.__utopiaGraph3d;
        if (!state || !state.graph) return false;
        try {
            const graph = state.graph;
            const renderer = graph.renderer();
            renderer.render(graph.scene(), graph.camera());
            const link = document.createElement("a");
            const image = document.createElement("canvas");
            image.width = renderer.domElement.width;
            image.height = renderer.domElement.height;
            const context = image.getContext("2d");
            context.fillStyle = state.dark ? "#101e30" : "#f0f5fa";
            context.fillRect(0, 0, image.width, image.height);
            context.drawImage(renderer.domElement, 0, 0);
            context.scale(image.width / state.host.clientWidth, image.height / state.host.clientHeight);
            context.font = "11px sans-serif";
            for (const label of state.drawnLabels || []) {
                context.fillStyle = state.dark ? "#152c42" : "#ffffff";
                context.fillRect(label.x, label.y, label.width, 24);
                context.fillStyle = state.dark ? "#e0edf7" : "#29465c";
                context.fillText(label.text, label.x + 8, label.y + 16);
            }
            link.href = image.toDataURL("image/png");
            link.download = "utopia-graph-3d-current-view.png";
            document.body.appendChild(link);
            link.click();
            setTimeout(() => link.remove(), 1000);
            return true;
        } catch (error) {
            const status = document.getElementById("graph-3d-status");
            if (status) status.textContent = "无法导出当前三维视角，请切回二维后重试。";
            return false;
        }
    }

    document.addEventListener("click", event => {
        const target = event.target instanceof Element ? event.target.closest("#graph-download") : null;
        const mode = document.querySelector('#graph-render-mode input:checked')?.value;
        if (target && mode === "3d") exportPng();
    }, true);

    window.utopiaGraph3d = {updateGraph: updateGraph, setSelection: setSelection, setTheme: setTheme, exportPng: exportPng};
})();
