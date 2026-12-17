/** Render the README's light/dark SVG banners from the existing wordmarks. Node.js; no dependencies. */
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const assets = path.join(root, 'docs/assets');
const tagline = 'A generalist AI agent for trustworthy auto research.';
const themes = {
  light: { logo: 'black', bg: '#f8fafc', edge: '#e2e8f0', tint: '#e6f4f0', ink: '#526575', accent: '#0d9276', ornament: '#c4e6dc' },
  dark: { logo: 'white', bg: '#101820', edge: '#253b46', tint: '#102d2b', ink: '#acbec8', accent: '#5bd4b2', ornament: '#21534d' },
};

for (const [mode, p] of Object.entries(themes)) {
  const logo = fs.readFileSync(path.join(assets, `logo-${p.logo}-with-text.png`)).toString('base64');
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="1200" height="280" viewBox="0 0 1200 280" role="img" aria-labelledby="title desc">
<title id="title">Copanion</title>
<desc id="desc">${tagline}</desc>
<defs>
  <linearGradient id="background" x1="0" y1="0" x2="1" y2="1"><stop stop-color="${p.bg}"/><stop offset="1" stop-color="${p.tint}"/></linearGradient>
  <clipPath id="panel"><rect x="1" y="1" width="1198" height="278" rx="20"/></clipPath>
  <clipPath id="mark"><rect x="290" y="63" width="124" height="122"/></clipPath>
  <filter id="accent" color-interpolation-filters="sRGB"><feFlood flood-color="${p.accent}"/><feComposite in2="SourceAlpha" operator="in"/></filter>
  <image id="wordmark" x="290" y="63" width="620" height="121" xlink:href="data:image/png;base64,${logo}"/>
</defs>
<rect x="1" y="1" width="1198" height="278" rx="20" fill="url(#background)" stroke="${p.edge}"/>
<g clip-path="url(#panel)" fill="none" stroke="${p.ornament}" stroke-width="1">
  <circle cx="52" cy="265" r="105"/><circle cx="52" cy="265" r="155"/><circle cx="52" cy="265" r="205"/>
  <circle cx="1155" cy="18" r="105"/><circle cx="1155" cy="18" r="155"/><circle cx="1155" cy="18" r="205"/>
</g>
<use xlink:href="#wordmark"/>
<g clip-path="url(#mark)"><use xlink:href="#wordmark" filter="url(#accent)"/></g>
<text x="600" y="226" text-anchor="middle" fill="${p.ink}" font-family="-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif" font-size="23" letter-spacing="0.25">${tagline}</text>
</svg>
`;
  fs.writeFileSync(path.join(assets, `readme-header-${mode}.svg`), svg);
}
console.log('Rendered light and dark README headers.');
