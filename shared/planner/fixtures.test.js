// Fails when expected.json no longer matches planner.js (regenerate with fixtures/generate.js).
'use strict';
const test = require('node:test');
const { execFileSync } = require('node:child_process');
const path = require('node:path');

test('cross-engine fixtures are up to date with planner.js', () => {
  execFileSync(process.execPath, [path.join(__dirname, 'fixtures', 'generate.js'), '--check'], { stdio: 'pipe' });
});
