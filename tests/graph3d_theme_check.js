const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const mutations = [];
const observers = new Set();

class MutationObserver {
    constructor(callback) {
        this.callback = callback;
    }

    observe() {
        observers.add(this);
    }

    disconnect() {
        observers.delete(this);
    }
}

function flushMutations() {
    let passes = 0;
    while (mutations.length) {
        assert.ok(++passes <= 25, "Theme synchronization repeatedly generated DOM mutations");
        const batch = mutations.splice(0);
        for (const observer of observers) observer.callback(batch, observer);
    }
}

function collection() {
    return {
        styles: {},
        writes: 0,
        style(key, value) {
            this.styles[key] = value;
            this.writes++;
            return this;
        }
    };
}

function cytoscape() {
    const nodes = collection();
    const edges = collection();
    const handlers = {};
    return {
        nodes: () => nodes,
        edges: () => edges,
        destroyed: () => false,
        on(event, selector, handler) {
            handlers[`${event}:${selector}`] = handler;
        },
        nodeStyles: nodes,
        edgeStyles: edges,
        handlers
    };
}

const nodes = [
    {id: "a", name: "Alice", type: "Person", degree: 1},
    {id: "b", name: "Bob", type: "Person", degree: 1},
    {id: "c", name: "Carol", type: "Person", degree: 0}
];
const links = [{id: "e1", source: "a", target: "b", label: "knows"}];
const graph = {
    refreshes: 0,
    graphData: () => ({nodes, links}),
    nodeVal(value) { this.nodeValue = value; return this; },
    nodeColor(value) { this.nodeColorValue = value; return this; },
    linkColor(value) { this.linkColorValue = value; return this; },
    linkWidth() { return this; },
    linkDirectionalArrowLength() { return this; },
    refresh() { this.refreshes++; return this; }
};

let text = "";
let textWrites = 0;
const context = {};
Object.defineProperty(context, "textContent", {
    get: () => text,
    set(value) {
        text = value;
        textWrites++;
        mutations.push({target: context});
    }
});

const buttons = {
    '[data-action="neighbors"]': {setAttribute() {}},
    '[data-action="labels"]': {setAttribute() {}}
};
const state = {
    graph,
    selection: {kind: "node", id: "a"},
    neighborhood: true,
    showLabels: true,
    mode: "force",
    overlay: {querySelector: selector => buttons[selector]},
    context
};
const host = {__utopiaGraph3d: state};
const container = {_cyreg: {cy: cytoscape()}};
const document = {
    documentElement: {},
    addEventListener() {},
    getElementById(id) {
        return id === "graph" ? container : id === "graph-3d-view" ? host : null;
    }
};
const window = {dash_clientside: {}};
const sandbox = {document, window, dash_clientside: window.dash_clientside, MutationObserver};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(path.join(__dirname, "../assets/graph3d.js"), "utf8"), sandbox);
vm.runInContext(fs.readFileSync(0, "utf8"), sandbox);
const theme = Object.values(window.dash_clientside._dashprivate_clientside_funcs)[0];

theme("light");
flushMutations();
assert.equal(text, "Alice · Person · 1 条直接关系");
assert.equal(graph.refreshes, 1);
assert.equal(container._cyreg.cy.nodeStyles.styles.color, "#262a30");

const firstCy = container._cyreg.cy;
const firstNodeWrites = firstCy.nodeStyles.writes;
mutations.push({target: {}});
flushMutations();
window.utopiaGraph3d.setTheme("light");
window.utopiaGraph3d.setSelection({kind: "node", id: "a"});
assert.equal(graph.refreshes, 1, "Unchanged theme or selection must not refresh the graph");
assert.equal(firstCy.nodeStyles.writes, firstNodeWrites, "Unrelated DOM mutations must not restyle the 2D graph");

const initialTextWrites = textWrites;
theme("dark");
flushMutations();
assert.equal(state.dark, true);
assert.equal(graph.refreshes, 2);
assert.equal(graph.nodeColorValue(nodes[2]), "#26384a");
assert.equal(textWrites, initialTextWrites, "Theme changes must not rewrite unchanged status text");
window.utopiaGraph3d.setTheme("dark");
assert.equal(graph.refreshes, 2);

window.utopiaGraph3d.setSelection({kind: "node", id: "b"});
flushMutations();
assert.equal(graph.refreshes, 3);
assert.equal(text, "Bob · Person · 1 条直接关系");
assert.equal(firstCy.nodeStyles.styles.color, "#f1f3f5");

const addedNode = collection();
const addedEdge = collection();
firstCy.handlers["add:node"]({target: addedNode});
firstCy.handlers["add:edge"]({target: addedEdge});
assert.equal(addedNode.styles.color, "#f1f3f5");
assert.equal(addedEdge.styles["text-background-color"], "#20262d");

const replacementCy = cytoscape();
container._cyreg.cy = replacementCy;
mutations.push({target: {}});
flushMutations();
assert.equal(replacementCy.nodeStyles.styles.color, "#f1f3f5");
assert.equal(typeof replacementCy.handlers["add:node"], "function");
