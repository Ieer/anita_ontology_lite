const assert = require("node:assert/strict");
const {chooseLabels} = require("../assets/graph2d.js");

const box = (id, left, top, right, bottom) => ({id, left, top, right, bottom});
const candidates = [
    box("selected", 20, 20, 100, 44),
    box("overlapping", 90, 30, 170, 54),
    box("offscreen", -10, 70, 50, 94),
    box("over-node", 130, 80, 190, 104),
    box("clear", 20, 110, 110, 134),
    box("bottom-clipped", 20, 180, 110, 204)
];
const obstacles = [box("node", 140, 75, 160, 95)];
assert.deepEqual([...chooseLabels(candidates, obstacles, 240, 200, 10)], ["selected", "clear"]);
assert.deepEqual([...chooseLabels(candidates, obstacles, 240, 200, 1)], ["selected"]);
assert.deepEqual([...chooseLabels([], obstacles, 240, 200, 10)], []);
assert.deepEqual([...chooseLabels(candidates, [], 0, 0, 10)], []);
