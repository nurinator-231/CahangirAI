#!/usr/bin/env node
/* Generates expected.json from planner.js (Node is the reference engine).
 *   node shared/planner/fixtures/generate.js          write expected.json
 *   node shared/planner/fixtures/generate.js --check  fail if expected.json is stale
 * Each time zone runs in its own Node process because TZ is read at process start. */
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const { execFileSync } = require('node:child_process');

const DIR = __dirname;
const PLANNER = path.join(DIR, '..', 'planner.js');
const sha256 = (p) => crypto.createHash('sha256').update(fs.readFileSync(p)).digest('hex');

if (process.argv[2] === '--worker') {
  require(PLANNER);
  const H = require('./harness.js');
  const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
  const out = {};
  for (const c of cases) out[c.name] = H.run(JSON.stringify(c));
  process.stdout.write(JSON.stringify(out));
  process.exit(0);
}

const spec = JSON.parse(fs.readFileSync(path.join(DIR, 'cases.json'), 'utf8'));
const byTz = {};
for (const c of spec.cases) (byTz[c.tz] = byTz[c.tz] || []).push(c);
const results = {};
for (const tz of Object.keys(byTz).sort()) {
  const stdout = execFileSync(process.execPath, [__filename, '--worker'], { input: JSON.stringify(byTz[tz]), env: { ...process.env, TZ: tz } });
  Object.assign(results, JSON.parse(stdout));
}
const expected = {
  version: spec.version,
  planner_sha256: sha256(PLANNER),
  harness_sha256: sha256(path.join(DIR, 'harness.js')),
  cases_sha256: sha256(path.join(DIR, 'cases.json')),
  results: Object.fromEntries(spec.cases.map((c) => [c.name, results[c.name]])),
};
const text = JSON.stringify(expected, null, 1) + '\n';
const target = path.join(DIR, 'expected.json');
if (process.argv[2] === '--check') {
  const cur = fs.existsSync(target) ? fs.readFileSync(target, 'utf8') : '';
  if (cur !== text) { console.error('expected.json is stale: run node shared/planner/fixtures/generate.js'); process.exit(1); }
  console.log('expected.json is up to date (' + spec.cases.length + ' cases)');
} else {
  fs.writeFileSync(target, text);
  console.log('wrote expected.json (' + spec.cases.length + ' cases)');
}
