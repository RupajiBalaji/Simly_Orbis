import { test } from 'node:test';
import assert from 'node:assert';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const cssPath = path.resolve(__dirname, '../lab.css');

test('.hud-coachmarks-overlay enables pointer-events: auto inside #lab-hud', () => {
  const css = fs.readFileSync(cssPath, 'utf8');
  const match = css.match(/\.hud-coachmarks-overlay\s*\{([^}]*)\}/);
  assert(match, 'Expected .hud-coachmarks-overlay rule in frontend/lab.css');
  const body = match[1];
  assert(
    /pointer-events\s*:\s*auto\s*;/.test(body),
    '.hud-coachmarks-overlay must declare pointer-events: auto; so tour buttons receive clicks inside #lab-hud'
  );
});
