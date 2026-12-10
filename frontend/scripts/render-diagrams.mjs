/**
 * Render every docs/diagrams/*.dot to a sibling .svg.
 *
 * Uses @viz-js/viz (Graphviz compiled to WebAssembly), so no system Graphviz
 * install is required — only Node. The .dot file is the source of truth; the
 * .svg is committed so GitHub and Confluence render it without a build step.
 *
 *   cd frontend && npm run diagrams
 *
 * Adding a diagram: drop `docs/diagrams/<name>.dot` in place, run the command
 * above, and reference `diagrams/<name>.svg` from the markdown.
 */
import { promises as fs } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { instance } from '@viz-js/viz';

const here = path.dirname(fileURLToPath(import.meta.url));
const diagramsDir = path.resolve(here, '../../docs/diagrams');

const viz = await instance();

const entries = await fs.readdir(diagramsDir);
const dotFiles = entries.filter((f) => f.endsWith('.dot')).sort();

if (dotFiles.length === 0) {
  console.error(`No .dot files in ${diagramsDir}`);
  process.exit(1);
}

let failed = 0;
for (const file of dotFiles) {
  const src = path.join(diagramsDir, file);
  const out = src.replace(/\.dot$/, '.svg');
  const dot = await fs.readFile(src, 'utf8');
  try {
    const svg = viz.renderString(dot, {
      format: 'svg',
      // A fixed 96 DPI keeps the committed SVG the same across machines.
      engine: 'dot',
      graphAttributes: { bgcolor: 'white' },
    });
    await fs.writeFile(out, svg);
    console.log(`ok   ${file} -> ${path.basename(out)} (${svg.length} bytes)`);
  } catch (err) {
    failed += 1;
    console.error(`FAIL ${file}: ${err.message}`);
  }
}

if (failed) {
  console.error(`\n${failed} diagram(s) failed to render`);
  process.exit(1);
}
console.log(`\nRendered ${dotFiles.length} diagram(s) into ${diagramsDir}`);
